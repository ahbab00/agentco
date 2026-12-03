"""Compose: write a new email from a topic + description. Approval-only; nothing here can send."""
from __future__ import annotations

import json
import threading

from fastapi import Form, HTTPException, Request
from fastapi.responses import Response

from agentco import approvals, net, versions
from agentco.ui import compose_ops, views
from agentco.ui.context import Ctx, redirect

MAX_FIELD_ECHO = 6000


def register(app, ctx: Ctx) -> None:
    ctx.compose_lock = threading.Lock()         # one generation at a time (no double clicks, no bulk)

    def form_page(request: Request, *, to="", topic="", description="", error=None, picked=()):
        with ctx.store() as s:
            recent = compose_ops.recent_composes(s)
        return ctx.render(request, "compose.html", to=to[:MAX_FIELD_ECHO], topic=topic[:MAX_FIELD_ECHO],
                          description=description[:MAX_FIELD_ECHO], error=error, recent=recent, tab="compose",
                          picked=[str(p) for p in picked])

    @app.get("/compose")
    def compose_form(request: Request):
        return form_page(request)

    @app.post("/compose")
    def compose_generate(request: Request, to: str = Form(""), topic: str = Form(""),
                         description: str = Form(""), attach: list[str] = Form(default=[])):
        """Generate subject + body, then create ONE Gmail draft addressed only to `to`."""
        try:
            recipients, topic_c, desc_c = compose_ops.check_inputs(to, topic, description)
            with ctx.store() as s0:
                files = compose_ops.load_attachments(s0, attach)
        except compose_ops.ComposeError as e:
            return form_page(request, to=to, topic=topic, description=description, error=str(e), picked=attach)
        if not ctx.compose_lock.acquire(blocking=False):
            return form_page(request, to=to, topic=topic, description=description,
                             error="Another email is already being generated. Wait for it to finish.")
        try:
            with ctx.store() as s:
                tid = compose_ops.generate(ctx, s, recipients, topic_c, desc_c, files)
        except compose_ops.ComposeError as e:
            return form_page(request, to=to, topic=topic, description=description, error=str(e))
        except Exception as e:     # Gmail trouble etc.: nothing was sent; say so
            return form_page(request, to=to, topic=topic, description=description,
                             error=f"Could not create the draft: {net.describe(e)} Nothing was sent.")
        finally:
            ctx.compose_lock.release()
        if ctx.is_htmx(request):
            return Response(status_code=200, headers={"HX-Redirect": f"/compose/{tid}"})
        return redirect(f"/compose/{tid}")

    @app.get("/compose/{tid}")
    def compose_preview(request: Request, tid: str):
        if not views.THREAD_ID_RE.match(tid):
            raise HTTPException(404)
        with ctx.store() as s:
            if not compose_ops.active_meta(s, tid):
                raise HTTPException(404)
            c = compose_ops.panel_card(ctx, s, tid)
            hist = versions.history(s, tid)
        return ctx.render(request, "compose_preview.html", c=c, tid=tid, versions=hist, tab="compose")

    @app.post("/compose/{tid}/discard")
    def compose_discard(request: Request, tid: str, next: str = Form("/compose")):
        """Delete the Gmail draft we created and hide the compose. Never touches anything sent."""
        if not views.THREAD_ID_RE.match(tid):
            raise HTTPException(404)
        with ctx.store() as s:
            meta = compose_ops.active_meta(s, tid)
            if not meta:
                raise HTTPException(404)
            last = approvals.latest_for_thread(s, tid)
            if last and last["status"] in approvals.IN_FLIGHT:
                return redirect(next, "pending_exists")
            f = s.get_fact(f"email:thread:{tid}:draft")
            draft_id = json.loads(f["value"])["draft_id"] if f else None
            try:
                if draft_id:
                    ctx.gmail.delete_draft(draft_id)
            except Exception as e:
                s.audit("user", "ui.compose.discard", {"thread_id": tid}, f"failed: {e}", ok=False)
                return redirect(f"/compose/{tid}", "save_failed")
            s.set_fact("user", compose_ops.meta_key(tid), {**meta, "status": "discarded"}, source="compose")
            s.audit("user", "ui.compose.discard", {"thread_id": tid, "draft_id": draft_id}, "draft discarded")
        return redirect(next, "compose_discarded")
