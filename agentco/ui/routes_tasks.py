"""Task actions (done / snooze / not relevant / reopen), group "mark all done", and corrections."""
from __future__ import annotations

import json
from datetime import datetime, time, timedelta, timezone

from fastapi import Form, HTTPException, Request

from agentco.agents.email.triage_model import ACTION_LABELS, CATEGORIES, normalize_triage
from agentco.digest import parse_deadline
from agentco.eval import upsert_correction
from agentco.memory.store import Memory
from agentco.ui import views
from agentco.ui.context import Ctx, redirect, redirect_flash

PRESETS = ("1h", "4h", "tomorrow", "3d", "1w")
MAX_SNOOZE = timedelta(days=366)


def snooze_until(preset: str, custom: str, now_local: datetime) -> datetime | None:
    """Return the wake-up time in UTC, or None if the choice is invalid / not in the future."""
    if custom.strip():
        try:
            when = datetime.fromisoformat(custom.strip())  # 'YYYY-MM-DDTHH:MM' from datetime-local
        except ValueError:
            return None
        when = when.astimezone() if when.tzinfo is None else when
    elif preset == "1h":
        when = now_local + timedelta(hours=1)
    elif preset == "4h":
        when = now_local + timedelta(hours=4)
    elif preset == "tomorrow":
        when = datetime.combine((now_local + timedelta(days=1)).date(), time(9, 0), tzinfo=now_local.tzinfo)
    elif preset == "3d":
        when = now_local + timedelta(days=3)
    elif preset == "1w":
        when = now_local + timedelta(days=7)
    else:
        return None
    if when <= now_local or when - now_local > MAX_SNOOZE:
        return None
    return when.astimezone(timezone.utc)


def describe_when(when_utc: datetime) -> str:
    """'Mon 9:00' for the coming week, 'Mon 30 Nov 9:00' beyond that (server-local time)."""
    local = when_utc.astimezone()
    hm = f"{local.hour}:{local:%M}"
    if (local - datetime.now().astimezone()) > timedelta(days=6):
        return f"{local:%a} {local.day} {local:%b} {hm}"
    return f"{local:%a} {hm}"


def _owned_open_task(store: Memory, task_id: int) -> dict:
    t = store.get_task(task_id)
    if not t or t["owner_agent"] != "email":
        raise HTTPException(404)
    return t


def register(app, ctx: Ctx) -> None:
    def flash_for(s: Memory, snaps: list[dict], kind: str, message: str) -> str:
        """Remember the pre-action state of each task so Undo can restore it exactly."""
        titles = [t["title"] for t in snaps]
        detail = titles[0] if len(titles) == 1 else f"{len(titles)} items"
        return ctx.new_flash(kind, message, detail, snaps, titles[:3])

    @app.post("/task/{task_id}/done")
    def done(task_id: int, next: str = Form("/")):
        with ctx.store() as s:
            snap = _owned_open_task(s, task_id)
            if not s.close_task(task_id, "done"):
                return redirect(next, "bad_request")
            s.audit("user", "task.done", {"task_id": task_id}, "done")
            token = flash_for(s, [snap], "done", "Marked done")
        return redirect_flash(next, token)

    @app.post("/task/{task_id}/not-relevant")
    def not_relevant(task_id: int, next: str = Form("/")):
        with ctx.store() as s:
            snap = _owned_open_task(s, task_id)
            if not s.close_task(task_id, "not_relevant"):
                return redirect(next, "bad_request")
            s.audit("user", "task.not_relevant", {"task_id": task_id}, "dismissed")
            token = flash_for(s, [snap], "not_relevant", "Marked not relevant")
        return redirect_flash(next, token)

    @app.post("/task/{task_id}/snooze")
    def snooze(task_id: int, next: str = Form("/"), preset: str = Form("tomorrow"), until: str = Form("")):
        with ctx.store() as s:
            snap = _owned_open_task(s, task_id)
            when = snooze_until(preset, until, datetime.now().astimezone())
            if when is None:
                return redirect(next, "bad_snooze")
            s.snooze_task(task_id, when.isoformat(timespec="seconds"))
            s.audit("user", "task.snooze", {"task_id": task_id, "until": when.isoformat()}, "snoozed")
            token = flash_for(s, [snap], "snooze", f"Snoozed until {describe_when(when)}")
        return redirect_flash(next, token)

    @app.post("/task/{task_id}/not-needed")
    def not_needed(task_id: int, next: str = Form("/replies")):
        """'Not needed' on a reply card: no reply will be written. Closes the task (the Gmail draft,
        if any, is left alone)."""
        with ctx.store() as s:
            snap = _owned_open_task(s, task_id)
            if not s.close_task(task_id, "not_needed"):
                return redirect(next, "bad_request")
            s.audit("user", "task.not_needed", {"task_id": task_id}, "reply not needed")
            token = flash_for(s, [snap], "not_relevant", "Reply not needed")
        return redirect_flash(next, token)

    @app.post("/undo/{token}")
    def undo(token: str, next: str = Form("/")):
        flash = ctx.take_flash(token)           # single use, and only inside its time window
        if not flash:
            return redirect(next, "undo_expired")
        with ctx.store() as s:
            for snap in flash["snapshots"]:
                s.restore_task(snap)
            s.audit("user", "task.undo", {"kind": flash["kind"], "task_ids": [x["id"] for x in flash["snapshots"]]},
                    "restored previous state")
        return redirect(next, "task_undone")

    @app.post("/task/{task_id}/reopen")
    def reopen(task_id: int, next: str = Form("/closed")):
        with ctx.store() as s:
            _owned_open_task(s, task_id)
            s.reopen_task(task_id)
            s.audit("user", "task.reopen", {"task_id": task_id}, "reopened")
        return redirect(next, "task_reopened")

    # ---- group-level "Mark all done": a confirm step first ------------------------------
    @app.post("/group/confirm")
    def group_confirm(request: Request, task_id: list[int] = Form(...), next: str = Form("/")):
        with ctx.store() as s:
            tasks = [t for t in (s.get_task(i) for i in task_id[:200]) if t and t["owner_agent"] == "email"
                     and t["status"] != "done"]
            by_tid = {r["thread_id"]: r for r in views.all_threads(s)}
        items = []
        for t in tasks:
            r = by_tid.get((t["ref"] or "").rsplit(":", 1)[-1], {})
            items.append({"task_id": t["id"], "subject": r.get("subject", t["title"]),
                          "sender": r.get("sender", "")})
        return ctx.render(request, "confirm_group.html", items=items, next=next, tab="needs")

    @app.post("/group/done")
    def group_done(task_id: list[int] = Form(...), confirmed: str = Form(""), next: str = Form("/")):
        if confirmed != "yes":
            return redirect(next, "bad_request")
        snaps = []
        with ctx.store() as s:
            for i in task_id[:200]:
                t = s.get_task(i)
                if t and t["owner_agent"] == "email" and t["status"] != "done" and s.close_task(i, "done"):
                    snaps.append(t)
            s.audit("user", "task.group_done", {"count": len(snaps), "task_ids": task_id[:200]}, "done")
            token = flash_for(s, snaps, "done", f"Marked {len(snaps)} done")
        return redirect_flash(next, token)

    # ---- wrong category -> private eval file ----------------------------------------------
    @app.post("/thread/{tid}/correct")
    def correct(tid: str, category: str = Form(...), next_url: str = Form("", alias="next")):
        if not views.THREAD_ID_RE.match(tid) or category not in CATEGORIES:
            raise HTTPException(400)
        back = next_url or f"/thread/{tid}"
        with ctx.store() as s:
            fact = s.get_fact(f"email:thread:{tid}:triage")
            if not fact:
                raise HTTPException(404)
            raw = json.loads(fact["value"])
            tri = normalize_triage(raw)
            if category == views.effective_category(s, tid, tri["category"]):
                return redirect(back, "correct_noop")
            try:  # the eval row needs the real email text
                th = ctx.gmail.get_thread(tid)
                last = th["messages"][-1]
                upsert_correction(ctx.eval_csv, thread_id=tid, sender=last["from"], subject=th["subject"],
                                  body=last["body"], label=category, predicted_label=tri["category"],
                                  predicted_action_type=tri["action_type"], last_from_me=th["last_from_me"],
                                  bulk_signals=last.get("bulk_signals", []))
            except Exception as e:
                s.audit("user", "ui.correct", {"thread_id": tid}, f"eval write failed: {e}", ok=False)
                return redirect(back, "eval_failed")
            s.set_fact("user", views.override_key(tid), {"category": category, "original": tri["category"]},
                       source="ui-correction")
            ref = f"email:thread:{tid}"
            task = next((t for t in s.list_tasks(owner="email") if t["ref"] == ref), None)
            if category != "needs_you" and task and task["status"] != "done":
                s.close_task(task["id"], "recategorized")
            elif category == "needs_you":
                if task and task["status"] == "done":
                    s.reopen_task(task["id"])
                elif not task:
                    action = tri["action_type"] if tri["action_type"] != "none" else "review"
                    s.create_task("email", f"{ACTION_LABELS[action]}: {raw.get('subject', '')}", ref=ref,
                                  payload={"thread_id": tid, "summary": tri["summary"], "action_type": action,
                                           "deadline": tri["deadline"], "urgency": tri["urgency"],
                                           "draft_id": None})
            s.audit("user", "ui.correct", {"thread_id": tid, "from": tri["category"], "to": category},
                    "correction saved to private eval file")
        return redirect(back, "corrected")
