"""Draft editing, on-demand drafting, and the approve / undo / reject flow (dry run in Stage B)."""
from __future__ import annotations

import asyncio
import json
import threading
import time

from fastapi import Form, HTTPException, Request

from agentco import approvals, attachments, config, contacts, net, recipients, versions
from agentco.drafts import (DraftSnapshot, attachment_problems, clean_instruction, find_placeholders, parse_addresses, required_confirmations, review_recipients,
                            thread_participants)
from agentco.memory.store import Memory
from agentco.ui import compose_ops, views
from agentco.ui.context import NOTICES, Ctx, redirect

MAX_BODY = 50_000


def panel_context(ctx: Ctx, store: Memory, tid: str) -> dict:
    with ctx.jobs_lock:
        job = dict(ctx.jobs.get(tid) or {}) or None
    return views.draft_panel(store, ctx.gmail, tid, job, sending_on=ctx.switch.enabled(),
                             send_delay=ctx.send_delay)


def _valid_addresses(raw: str) -> bool:
    if any(ch in raw for ch in "\r\n\0;"):         # one line only: a line break is a header-injection attempt
        return False
    parsed = parse_addresses(raw)
    if raw.strip() and not parsed:
        return False
    return all("@" in a and " " not in a for a in parsed)


def _check_tid(tid: str) -> None:
    if not views.THREAD_ID_RE.match(tid):
        raise HTTPException(404)


def register(app, ctx: Ctx) -> None:
    def respond(request: Request, tid: str, notice: str | None = None, next_url: str = ""):
        """htmx requests get the refreshed card or panel (whichever it targeted); plain form posts
        get a redirect (back to `next` if given)."""
        if ctx.is_htmx(request):
            if request.headers.get("hx-target", "").startswith("card-"):
                return ctx.render_card(request, tid, notice)
            with ctx.store() as s:
                p = panel_context(ctx, s, tid)
            return ctx.render(request, "_draft_panel.html", p=p, t={"thread_id": tid},
                              panel_notice=NOTICES.get(notice or ""))
        return redirect(next_url or f"/thread/{tid}", notice)

    def draft_id_for(store: Memory, tid: str) -> str | None:
        f = store.get_fact(f"email:thread:{tid}:draft")
        if not f:
            return None
        meta = compose_ops.compose_meta(store, tid)
        if meta and meta.get("status") == "discarded":      # a discarded compose has no draft any more
            return None
        return json.loads(f["value"]).get("draft_id")

    # ---- on-demand drafting (background job) ------------------------------------------
    def run_job(tid: str, kind: str, instruction: str) -> None:
        err = None
        store = Memory(ctx.db_path)
        try:
            if kind == "regenerate" and compose_ops.active_meta(store, tid):
                asyncio.run(compose_ops.rewrite(ctx, store, tid, instruction))     # new subject + body, validated
            elif kind == "regenerate":
                asyncio.run(ctx.regenerator(store, ctx.gmail, tid, instruction))
            else:
                asyncio.run(ctx.drafter(store, ctx.gmail, tid))
            did = draft_id_for(store, tid)
            if did is None:
                err = "The agent did not create a draft (it may have decided no written reply is needed)."
            else:
                snap = DraftSnapshot.from_gmail(ctx.gmail.get_draft(did))
                before = versions.latest(store, tid)
                versions.record(store, snap, "regenerate" if kind == "regenerate" else "agent", instruction or None)
                ctx.draft_sync[tid] = time.monotonic()
                if kind == "regenerate" and before and before["content_hash"] == snap.content_hash:
                    err = "The agent made no changes to the draft. Try a more specific instruction."
        except Exception as e:  # shown escaped
            err = net.describe(e)
        finally:
            store.close()
        with ctx.jobs_lock:
            ctx.jobs[tid] = {"status": "error" if err else "done", "error": err, "kind": kind}

    def start_job(tid: str, kind: str, instruction: str = "") -> None:
        with ctx.jobs_lock:
            running = (ctx.jobs.get(tid) or {}).get("status") == "running"
            if not running:
                ctx.jobs[tid] = {"status": "running", "error": None, "kind": kind}
        if not running:
            threading.Thread(target=run_job, args=(tid, kind, instruction), daemon=True).start()

    @app.post("/thread/{tid}/draft")
    def start_draft(request: Request, tid: str, next_url: str = Form("", alias="next")):
        _check_tid(tid)
        with ctx.store() as s:
            if draft_id_for(s, tid):
                return respond(request, tid, None, next_url)
            s.audit("user", "ui.draft_job.start", {"thread_id": tid}, "started")
        start_job(tid, "draft")
        return respond(request, tid, None, next_url)

    @app.post("/thread/{tid}/regenerate")
    def regenerate(request: Request, tid: str, instruction: str = Form(""),
                   next_url: str = Form("", alias="next")):
        """Rewrite the draft body per your instruction (agent: read thread + replace body only)."""
        _check_tid(tid)
        instr = clean_instruction(instruction)
        with ctx.store() as s:
            if not draft_id_for(s, tid):
                raise HTTPException(404, "no draft for this thread")
            if approvals.any_inflight(s):
                return respond(request, tid, "save_locked", next_url)
            s.audit("user", "ui.regenerate", {"thread_id": tid, "instruction": instr}, "started")
        start_job(tid, "regenerate", instr)
        return respond(request, tid, "regenerating", next_url)

    @app.get("/thread/{tid}/panel")
    @app.get("/thread/{tid}/draft-job")
    def panel(request: Request, tid: str):
        _check_tid(tid)
        with ctx.store() as s:
            p = panel_context(ctx, s, tid)
        return ctx.render(request, "_draft_panel.html", p=p, t={"thread_id": tid})

    # ---- edit -> drafts.update ---------------------------------------------------------
    @app.post("/thread/{tid}/draft/save")
    def save_draft(request: Request, tid: str, to: str = Form(""), cc: str = Form(""),
                   subject: str = Form(""), body: str = Form(""), base_hash: str = Form(""),
                   bcc: str | None = Form(None), next_url: str = Form("", alias="next")):
        _check_tid(tid)
        with ctx.store() as s:
            draft_id = draft_id_for(s, tid)
            if not draft_id:
                raise HTTPException(404, "no draft for this thread")  # only drafts are editable
            if approvals.latest_for_thread(s, tid) and approvals.latest_for_thread(s, tid)["status"] in approvals.IN_FLIGHT:
                return respond(request, tid, "save_locked", next_url)
            if (len(body) > MAX_BODY or not _valid_addresses(to) or not _valid_addresses(cc)
                    or (bcc is not None and not _valid_addresses(bcc))):
                return respond(request, tid, "save_failed", next_url)
            try:
                cur = DraftSnapshot.from_gmail(ctx.gmail.get_draft(draft_id))
                if cur.thread_id != tid:
                    return respond(request, tid, "wrong_thread", next_url)
                if base_hash and cur.content_hash != base_hash:      # edited elsewhere since this page loaded
                    return respond(request, tid, "draft_stale", next_url)
                extra = {} if bcc is None else {"bcc": bcc.strip()}        # no bcc field posted: keep the draft's Bcc
                updated = ctx.gmail.update_draft(draft_id, to=to.strip(), cc=cc.strip(), subject=subject.strip(),
                                                 body=body.replace("\r\n", "\n"), **extra)
                # Record what the owner ENTERED: addresses typed into a field (not already there) plus ones
                # that were already app-entered. Recipients that just came along with the draft are not.
                cur_f = recipients.by_field(cur)
                sub_f = {"to": parse_addresses(to), "cc": parse_addresses(cc),
                         "bcc": parse_addresses(bcc) if bcc is not None else cur_f["bcc"]}
                prev = recipients.get(s, draft_id)
                merged = recipients.merge_entered(prev, cur_f, sub_f)
                if prev is not None or any(merged.values()):
                    recipients.set_entered(s, draft_id, tid, merged, "save")
                versions.record(s, DraftSnapshot.from_gmail(updated), "edit")
                ctx.draft_sync[tid] = time.monotonic()
            except Exception as e:
                s.audit("user", "ui.draft.save", {"thread_id": tid}, f"failed: {e}", ok=False)
                return respond(request, tid, "save_failed", next_url)
            s.audit("user", "ui.draft.save", {"thread_id": tid, "draft_id": draft_id}, "saved")
        return respond(request, tid, "saved", next_url)

    @app.post("/thread/{tid}/versions/{vid}/restore")
    def restore_version(request: Request, tid: str, vid: int, next_url: str = Form("", alias="next")):
        """Put an earlier version back into the Gmail draft (threading headers are preserved)."""
        _check_tid(tid)
        with ctx.store() as s:
            v = versions.get(s, vid)
            draft_id = draft_id_for(s, tid)
            if not v or v["thread_id"] != tid or not draft_id:
                return respond(request, tid, "version_missing", next_url)
            if approvals.any_inflight(s):
                return respond(request, tid, "save_locked", next_url)
            try:
                cur = DraftSnapshot.from_gmail(ctx.gmail.get_draft(draft_id))
                if cur.thread_id != tid:
                    return respond(request, tid, "wrong_thread", next_url)
                updated = ctx.gmail.update_draft(draft_id, to=v["to_addr"], cc=v["cc"], subject=v["subject"],
                                                 body=v["body"])
                prev = recipients.get(s, draft_id)
                if prev is not None:      # restoring never ADDS trust: only addresses already app-entered stay
                    restored = recipients.by_field(DraftSnapshot.from_gmail(updated))
                    recipients.set_entered(s, draft_id, tid, recipients.merge_entered(prev, restored, restored), "restore")
                versions.record(s, DraftSnapshot.from_gmail(updated), "restore", f"version {vid}")
                ctx.draft_sync[tid] = time.monotonic()
            except Exception as e:
                s.audit("user", "ui.draft.restore", {"thread_id": tid, "version": vid}, f"failed: {e}", ok=False)
                return respond(request, tid, "save_failed", next_url)
            s.audit("user", "ui.draft.restore", {"thread_id": tid, "version": vid}, "restored")
        return respond(request, tid, "restored", next_url)

    # ---- approve / reject / undo -------------------------------------------------------
    # ---- the approve screen: exactly what will be sent, and who must be confirmed ---------------
    def build_review(s: Memory, tid: str) -> dict:
        draft_id = draft_id_for(s, tid)
        if not draft_id:
            raise HTTPException(404, "no draft for this thread")
        snap = DraftSnapshot.from_gmail(ctx.gmail.get_draft(draft_id))      # the CURRENT draft
        is_compose = compose_ops.active_meta(s, tid) is not None
        if is_compose:      # no conversation to vouch for the recipients: only confirmed contacts count
            participants = contacts.known_addresses(s)
        else:
            participants = thread_participants(ctx.gmail.get_thread(tid))
        review = review_recipients(snap, participants, ctx.gmail.my_address(), config.MAX_RECIPIENTS,
                                   entered=recipients.get(s, draft_id), strict=config.REQUIRE_TYPED_CONFIRM,
                                   sent_before=recipients.previously_sent(s))
        library = {f["sha256"] for f in attachments.list_all(s)}
        rows = [{**row, "in_library": row["sha256"] in library}
                for row in views.attachment_rows(snap.attachment_dicts)]
        return {"snap": snap, "draft_id": draft_id, "review": review, "is_compose": is_compose,
                "need": required_confirmations(review), "max": config.MAX_RECIPIENTS,
                "placeholders": find_placeholders(snap.subject, snap.body),
                "attachments": rows, "attach_problems": attachment_problems(snap.attachments)}

    def render_review(request: Request, tid: str, notice: str | None = None):
        with ctx.store() as s:
            try:
                r = build_review(s, tid)
            except HTTPException:
                raise
            except Exception as e:
                return redirect(f"/thread/{tid}", "bad_request")
            last = approvals.latest_for_thread(s, tid)
        delay = int(ctx.send_delay) if float(ctx.send_delay).is_integer() else ctx.send_delay
        return ctx.render(request, "approve.html", tid=tid, r=r, snap=r["snap"],
                          back=(f"/compose/{tid}" if r["is_compose"] else f"/thread/{tid}"), inflight=bool(
            last and last["status"] in approvals.IN_FLIGHT), delay=delay, tab="",
            wrong_thread=r["snap"].thread_id != tid, review_notice=NOTICES.get(notice or ""))

    @app.get("/thread/{tid}/review")
    def review(request: Request, tid: str):
        _check_tid(tid)
        return render_review(request, tid, request.query_params.get("n"))

    @app.post("/thread/{tid}/approve")
    def approve(request: Request, tid: str, shown_hash: str = Form(""), typed: list[str] = Form(default=[]),
                next_url: str = Form("", alias="next")):
        _check_tid(tid)
        with ctx.store() as s:
            draft_id = draft_id_for(s, tid)
            if not draft_id:
                raise HTTPException(404, "no draft for this thread")
            if approvals.any_inflight(s):
                return respond(request, tid, "pending_exists", next_url)        # a double submit lands here
            try:
                r = build_review(s, tid)
            except HTTPException:
                raise
            except Exception:
                return respond(request, tid, "bad_request", next_url)
            snap = r["snap"]
            if snap.thread_id != tid:
                return respond(request, tid, "wrong_thread", next_url)
            if not parse_addresses(snap.to):
                return respond(request, tid, "no_recipient", next_url)
            if shown_hash != snap.content_hash:
                return respond(request, tid, "draft_changed", next_url)  # you'd be approving text you didn't see
            if r["attach_problems"]:       # a file type that is not allowed, or too big
                return respond(request, tid, "attach_failed", next_url)
            if r["placeholders"]:          # the draft still has [PLACEHOLDERS] only you can fill in
                return redirect(f"/thread/{tid}/review", "placeholders_remain")
            if r["review"]["too_many"]:
                return respond(request, tid, "too_many_recipients", next_url)
            typed_set = {t.strip().lower() for t in typed[:20]}
            confirmed = sorted(a for a in r["need"] if a in typed_set)     # exact address, typed by you
            if set(r["need"]) - set(confirmed):
                return redirect(f"/thread/{tid}/review", "need_confirm")
            try:
                aid = approvals.create_pending(
                    s, thread_id=tid, draft_id=draft_id, content_hash=snap.content_hash,
                    meta={"to": snap.to, "cc": snap.cc, "bcc": snap.bcc, "subject": snap.subject,
                          "body": snap.body, "kind": "compose" if r["is_compose"] else "reply",
                          "attachments": snap.attachment_dicts,     # snapshot at approval time (names, sizes, hashes)
                          "live": ctx.switch.enabled()},            # was sending ON when you approved? (a dry run stays a dry run)
                    delay_seconds=ctx.send_delay, confirmed=confirmed,
                    action="send_compose" if r["is_compose"] else "send_draft")
                if r["is_compose"]:           # an address you typed to confirm becomes a confirmed contact
                    for addr in confirmed:
                        contacts.confirm(s, addr)
                        s.audit("user", "contact.confirmed", {"address": addr}, "typed on the approve screen")
            except approvals.PendingExists:
                return respond(request, tid, "pending_exists", next_url)
        ctx.pending.start(aid, ctx.send_delay)
        return respond(request, tid, "approved", next_url)

    @app.post("/thread/{tid}/draft/discard")
    def discard_reply_draft(request: Request, tid: str, next_url: str = Form("/drafts", alias="next")):
        """Delete a reply draft from Gmail (so a fresh one can be drafted). Never touches sent mail."""
        _check_tid(tid)
        with ctx.store() as s:
            if compose_ops.active_meta(s, tid):
                return redirect(f"/compose/{tid}", "bad_request")        # composed drafts are discarded on their page
            draft_id = draft_id_for(s, tid)
            if not draft_id:
                raise HTTPException(404, "no draft for this thread")
            if approvals.any_inflight(s):
                return redirect(next_url, "pending_exists")
            last = versions.latest(s, tid)
            try:
                ctx.gmail.delete_draft(draft_id)
            except Exception as e:
                s.audit("user", "ui.draft.discard", {"thread_id": tid}, f"failed: {e}", ok=False)
                return redirect(next_url, "save_failed")
            s.set_fact("user", f"draft:discarded:{tid}", {"subject": (last or {}).get("subject", ""),
                                                            "to": (last or {}).get("to_addr", "")}, source="discard")
            s.delete_fact(f"email:thread:{tid}:draft")
            s.audit("user", "ui.draft.discard", {"thread_id": tid, "draft_id": draft_id}, "reply draft discarded")
        return redirect(next_url, "compose_discarded")

    @app.post("/send/disable")
    def disable_sending():
        """Turn sending OFF now (also overriding AGENTCO_ENABLE_SEND=1 until restart). The switch's listener cancels
        every pending send and writes the audit entry."""
        ctx.switch.disable("sending disabled by user")
        return redirect("/", "sending_disabled")

    @app.post("/thread/{tid}/reject")
    def reject(request: Request, tid: str, next_url: str = Form("", alias="next")):
        _check_tid(tid)
        with ctx.store() as s:
            draft_id = draft_id_for(s, tid)
            if not draft_id:
                raise HTTPException(404, "no draft for this thread")
            last = approvals.latest_for_thread(s, tid)
            if last and last["status"] in approvals.IN_FLIGHT:
                return respond(request, tid, "pending_exists", next_url)
            approvals.reject(s, thread_id=tid, draft_id=draft_id)
        return respond(request, tid, "rejected", next_url)

    @app.post("/send/{approval_id}/undo")
    def undo(request: Request, approval_id: int, next_url: str = Form("", alias="next")):
        with ctx.store() as s:
            a = approvals.get(s, approval_id)
            if not a:
                raise HTTPException(404)
            ctx.pending.cancel(approval_id)
            approvals.cancel(s, approval_id)
            tid = a["thread_id"]
        return respond(request, tid, "undone", next_url)

    @app.get("/send/{approval_id}/status")
    def status(request: Request, approval_id: int, view: str = "panel"):
        """Current state of a send, rendered from the DATABASE (so it is right after a reload or a
        restart). While the send is in flight the partial polls itself; in every terminal state
        (sent, dryrun, failed, blocked, cancelled, rejected) it carries no polling at all."""
        with ctx.store() as s:
            a = approvals.get(s, approval_id)
            if not a:
                raise HTTPException(404)
            tid = a["thread_id"]
            if view == "card":
                return ctx.render_card(request, tid)       # the reply card or the compose preview
            p = panel_context(ctx, s, tid)
        return ctx.render(request, "_draft_panel.html", p=p, t={"thread_id": tid})
