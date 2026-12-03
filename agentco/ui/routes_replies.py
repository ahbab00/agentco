"""The Replies tab (landing page), Check mail, and the auto-check setting."""
from __future__ import annotations

import asyncio
import threading
from datetime import datetime

from fastapi import Form, HTTPException, Request
from fastapi.responses import Response

from agentco import net
from agentco.memory.store import Memory
from agentco.ui import replies as replies_mod
from agentco.ui import views
from agentco.ui.context import NOTICES, Ctx, redirect

AUTO_CHOICES = (0, 5, 10, 15, 30, 60)


class CheckTimeout(Exception):
    """Check mail ran past its overall time limit."""


def _timeout_message(seconds: float) -> str:
    span = f"{seconds / 60:g} minute(s)" if seconds >= 60 else f"{seconds:g} seconds"
    return (f"Check mail stopped after {span} (time limit). Threads triaged before that are kept; "
            "run Check mail again to continue.")


def _accepts_progress(fn) -> bool:
    import inspect
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "progress" in params or any(p.kind == p.VAR_KEYWORD for p in params.values())


def register(app, ctx: Ctx) -> None:
    # ---- cards ----------------------------------------------------------------------------------
    def render_card(request: Request, tid: str, notice: str | None = None):
        from agentco.ui import compose_ops
        with ctx.store() as s:
            if compose_ops.active_meta(s, tid):          # a composed email, not a reply thread
                c = compose_ops.panel_card(ctx, s, tid)
                return ctx.render(request, "_compose_panel.html", c=c, tid=tid, card_notice=NOTICES.get(notice or ""))
            item = replies_mod.reply_item_for(s, tid) or replies_mod.item_with_send_history(s, tid)
            card = replies_mod.card_for(ctx, s, item) if item else None
        return ctx.render(request, "_reply_card.html", c=card, tid=tid, card_notice=NOTICES.get(notice or ""))

    ctx.render_card = render_card      # routes_draft answers card-targeted htmx requests with this

    @app.get("/replies")
    def replies(request: Request):
        budget = [replies_mod.SYNC_BUDGET]
        with ctx.store() as s:
            cards = [replies_mod.card_for(ctx, s, it, budget) for it in replies_mod.reply_items(s)]
        return ctx.render(request, "replies.html", cards=cards, tab="replies")

    @app.get("/thread/{tid}/card")
    def card(request: Request, tid: str):
        if not views.THREAD_ID_RE.match(tid):
            raise HTTPException(404)
        return render_card(request, tid)

    # ---- Check mail: background triage of NEW threads (idempotent, limited per run) ---------------
    def set_progress(text: str) -> None:
        with ctx.check_lock:
            ctx.check["progress"] = text

    def triage_progress(done: int, total: int) -> None:
        set_progress(f"Triaging {done} of {total}\u2026")

    async def triage_with_limit(store):
        kw = {"progress": triage_progress} if _accepts_progress(ctx.checker) else {}
        task = asyncio.ensure_future(ctx.checker(store, ctx.gmail, ctx.check_limit, **kw))
        done, _ = await asyncio.wait({task}, timeout=ctx.check_timeout)
        if not done:                     # the overall limit, told apart from a network timeout inside the run
            task.cancel()
            try:
                await task
            except BaseException:
                pass
            raise CheckTimeout(_timeout_message(ctx.check_timeout))
        return task.result()

    def run_check(manual: bool) -> None:
        result, err = None, None
        store = Memory(ctx.db_path)
        set_progress("")
        try:
            rows = asyncio.run(triage_with_limit(store))
            result = {"new": len(rows), "drafts": sum(1 for r in rows if r.get("draft_id")),
                      "limit": ctx.check_limit}
            set_progress("Reading job alerts\u2026")
            try:        # job alerts / invites found by the check are parsed into listings (parse only, no emails)
                from agentco.jobs import store as jobs
                r = jobs.import_pending(store, ctx.gmail, 20)
                result["jobs_new"], result["jobs_merged"] = r["new"], r["merged"]
            except Exception as e:
                store.audit("jobs", "import", {"via": "check_mail"}, f"failed: {type(e).__name__}", ok=False)
            store.audit("user", "ui.check_mail", {"manual": manual, "limit": ctx.check_limit},
                        f"{result['new']} new thread(s), {result['drafts']} draft(s)")
        except CheckTimeout as e:
            err = str(e)
            store.audit("user", "ui.check_mail", {"manual": manual}, f"failed: {err}", ok=False)
        except Exception as e:  # shown escaped; the raw error is in the terminal log
            err = net.describe(e)
            store.audit("user", "ui.check_mail", {"manual": manual}, f"failed: {err}", ok=False)
        finally:
            store.close()
        with ctx.check_lock:
            ctx.check.update(status="idle", finished=datetime.now().strftime("%H:%M"), result=result, error=err, progress="",
                             refresh=bool(manual and not err))   # a manual check reloads the page once

    def check_response(request: Request):
        with ctx.check_lock:
            st = dict(ctx.check)
            reload_now = st["status"] == "idle" and st["refresh"]
            if reload_now:
                ctx.check["refresh"] = False
        resp = ctx.render(request, "_check_mail.html", check=st, auto_minutes=ctx.auto_minutes())
        if reload_now:
            resp.headers["HX-Refresh"] = "true"
        return resp

    @app.post("/check-mail")
    def check_mail(request: Request, auto: int = 0, next: str = Form("/replies")):
        with ctx.check_lock:
            start = ctx.check["status"] != "running"
            if start:
                ctx.check.update(status="running", manual=not auto, result=None, error=None, refresh=False,
                             progress="")
        if start:
            threading.Thread(target=run_check, args=(not auto,), daemon=True).start()
        if ctx.is_htmx(request):
            return check_response(request)
        return redirect(next)

    @app.get("/check-mail/status")
    def check_status(request: Request):
        return check_response(request)

    # ---- auto-check setting -----------------------------------------------------------------------
    @app.post("/settings/auto-check")
    def auto_check(minutes: int = Form(0), next: str = Form("/replies")):
        if minutes not in AUTO_CHOICES:
            return redirect(next, "bad_minutes")
        with ctx.store() as s:
            s.set_fact("user", ctx.AUTO_KEY, str(minutes), source="ui-setting")
            s.audit("user", "ui.setting", {"auto_check_minutes": minutes}, "saved")
        return redirect(next, "auto_saved")
