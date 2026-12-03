"""Read-only pages: the tabs (Needs you, Drafts, Job alerts, Noise, Closed, Audit) and threads."""
from __future__ import annotations

from fastapi import HTTPException, Query, Request

from agentco.ui import views
from agentco.ui.context import Ctx
from agentco.ui.routes_draft import panel_context


def register(app, ctx: Ctx) -> None:
    @app.get("/")
    def needs_you(request: Request, hide_overdue: int = 0, expand: int = 0,
                  open_groups: list[str] = Query(default=[], alias="open")):
        with ctx.store() as s:
            d = views.digest_page(s, hide_overdue=bool(hide_overdue))
        return ctx.render(request, "digest.html", d=d, expand=bool(expand),
                          hide_overdue=bool(hide_overdue), tab="needs", open_gids=set(open_groups[:50]))

    @app.get("/drafts")
    def drafts(request: Request):
        with ctx.store() as s:
            rows = views.drafts_page(s)
        return ctx.render(request, "drafts.html", rows=rows, tab="drafts")

    @app.get("/sent")
    def sent(request: Request):
        with ctx.store() as s:
            rows = views.sent_page(s)
        return ctx.render(request, "sent.html", rows=rows, tab="sent")

    @app.get("/job-alerts")
    def job_alerts(request: Request):
        with ctx.store() as s:
            data = views.thread_list(s, "job_alert")
        return ctx.render(request, "list.html", tab="jobs", heading="Job alerts",
                          blurb="Automated job and internship digests.", **data)

    @app.get("/noise")
    def noise(request: Request, cat: str = ""):
        with ctx.store() as s:
            data = views.thread_list(s, "noise", noise_filter=cat)
        return ctx.render(request, "list.html", tab="noise", heading="Noise",
                          blurb="Check here that nothing real was filed away. Use 'Wrong category' on a thread to fix it.",
                          chips=views.NOISE_FILTERS, **data)

    @app.get("/closed")
    def closed(request: Request):
        with ctx.store() as s:
            data = views.closed_page(s)
        return ctx.render(request, "closed.html", tab="closed", **data)

    @app.get("/audit")
    def audit(request: Request, limit: int = 100):
        with ctx.store() as s:
            rows = views.audit_page(s, max(1, min(limit, 500)))
            sending = [dict(r) for r in s.conn.execute(
                "SELECT * FROM audit_log WHERE tool LIKE 'sending.%' ORDER BY id DESC LIMIT 20")]
        return ctx.render(request, "audit.html", rows=rows, tab="audit", sending_events=sending)

    @app.get("/thread/{thread_id}")
    def thread(request: Request, thread_id: str):
        if not views.THREAD_ID_RE.match(thread_id):
            raise HTTPException(404)
        with ctx.store() as s:
            v = views.thread_page(s, ctx.gmail, thread_id)
            p = panel_context(ctx, s, thread_id)
        return ctx.render(request, "thread.html", t=v, p=p, tab="")
