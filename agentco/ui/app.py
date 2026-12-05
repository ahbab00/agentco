"""FastAPI app for the local UI. Pages are server-rendered Jinja2 with autoescape ON."""
from __future__ import annotations

import logging
import re
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from agentco import approvals, config
from agentco.memory.store import Memory
from agentco.sender import PendingSends, Sender
from agentco.sendcontrol import SendSwitch
from agentco.ui import routes_attach, routes_sending, routes_jobs, routes_outreach, routes_compose, routes_draft, routes_pages, routes_replies, routes_tasks
from agentco.ui import security as sec
from agentco.ui.context import Ctx, LockedGmail

HERE = Path(__file__).parent


def _default_drafter():
    from agentco.agents.email.agent import draft_reply
    return draft_reply


def _default_regenerator():
    from agentco.agents.email.agent import regenerate_draft
    return regenerate_draft


def _default_composer():
    from agentco.agents.email.compose import compose_email
    return compose_email


def _default_rewriter():
    from agentco.agents.email.compose import rewrite_email
    return rewrite_email


def _default_checker():
    from agentco.agents.email.agent import run_triage

    async def check(store, gmail, limit, progress=None):
        return await run_triage(store, gmail, limit=limit, query=config.CHECK_MAIL_QUERY, progress=progress)
    return check


def _default_job_scorer():
    from agentco.agents.jobs.scorer import score_listing
    return score_listing


_reqlog = logging.getLogger("agentco.ui.requests")
# self-polling endpoints (every 1-2 s while something runs) and static files would flood the log
_QUIET = re.compile(r"^/static/|/status$|/panel$|/card$|/draft-job$|^/jobs/\d+/package$|^/jobs/\d+/outreach$")


def install_request_log(app) -> None:
    """One log line per request: 'POST /jobs/stale-close -> 303 (12 ms)'. The query string is never logged (the
    one-time login token travels in it). GETs of polling endpoints and static files are skipped."""
    import time as _time

    @app.middleware("http")
    async def request_log(request, call_next):
        t0 = _time.monotonic()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            path = request.url.path
            if not (request.method == "GET" and _QUIET.search(path)):
                _reqlog.info("%s %s -> %s (%d ms)", request.method, path, status, (_time.monotonic() - t0) * 1000)


def _default_job_packager():
    from agentco.agents.jobs.packager import write_package
    return write_package


def _default_outreach_writer():
    from agentco.agents.outreach.writer import write_outreach
    return write_outreach


def create_app(*, db_path=None, gmail_factory=None, security: sec.Security | None = None,
               send_delay: float | None = None, drafter=None, eval_csv=None, checker=None,
               regenerator=None, check_limit: int | None = None, composer=None,
               compose_rewriter=None, switch: SendSwitch | None = None,
               check_timeout: float | None = None, job_scorer=None, scheduler=None, job_packager=None,
               outreach_writer=None) -> FastAPI:
    """gmail_factory: () -> Gmail client, built lazily so the UI starts without Gmail.
    drafter: async (store, gmail, thread_id) -> draft id; defaults to the real drafting agent."""
    app = FastAPI(title="agentco", docs_url=None, redoc_url=None, openapi_url=None)  # no /docs
    security = security or sec.Security()
    db_path = db_path or config.DB_PATH

    if gmail_factory is None:
        def gmail_factory():
            from agentco.agents.email.gmail_client import GmailClient
            return GmailClient()

    templates = Jinja2Templates(directory=str(HERE / "templates"))
    assert templates.env.autoescape, "autoescape must stay on: email content is untrusted"

    def attach_library():           # the picker's options; names/labels are escaped by the templates
        from agentco import attachments
        m = Memory(db_path)
        try:
            return attachments.list_all(m)
        finally:
            m.close()
    templates.env.globals["attach_library"] = attach_library

    # Startup recovery: a send that was pending when the previous process died is CANCELLED and
    # never executed; one that was mid-send is FAILED (outcome unknown) and never retried.
    switch = switch or SendSwitch()
    boot = Memory(db_path)
    try:
        approvals.recover_on_startup(boot)
        # The sending state is never stored, so every launch starts with the UI switch OFF. Leave a trace.
        env = switch.env_mode()
        try:
            from agentco.jobs import store as jobs_store
            jobs_store.dedupe_invites(boot)          # one invite per company + kind (idempotent)
        except Exception:
            pass
        boot.audit("system", "sending.reset_at_start", {"env": env},
                   "app started: the UI sending switch is OFF" + {"on": "; AGENTCO_ENABLE_SEND=1 keeps sending ON by configuration",
                                                                   "locked": "; AGENTCO_ENABLE_SEND=0 locks sending OFF",
                                                                   "unset": ""}[env])
    finally:
        boot.close()

    gmail = LockedGmail(gmail_factory)
    sender = Sender(db_path, gmail, switch)
    ctx = Ctx(security=security, db_path=db_path, gmail=gmail, templates=templates, switch=switch,
              send_delay=config.SEND_DELAY_SECONDS if send_delay is None else send_delay,
              drafter=drafter or _default_drafter(), eval_csv=eval_csv or config.EVAL_PRIVATE_CSV,
              sender=sender, pending=PendingSends(sender, scheduler), checker=checker or _default_checker(),
              regenerator=regenerator or _default_regenerator(), composer=composer or _default_composer(),
              compose_rewriter=compose_rewriter or _default_rewriter(),
              check_limit=config.CHECK_MAIL_LIMIT if check_limit is None else check_limit)
    ctx.check_timeout = config.CHECK_MAIL_TIMEOUT if check_timeout is None else check_timeout
    ctx.job_scorer = job_scorer or _default_job_scorer()
    ctx.job_packager = job_packager or _default_job_packager()
    ctx.outreach_writer = outreach_writer or _default_outreach_writer()
    app.state.ctx = ctx

    def on_switch(event: str, info: dict) -> None:
        """Audit every ON / OFF / expiry and, when sending goes OFF, cancel every pending send (never execute it)."""
        m = Memory(db_path)
        try:
            cancelled: list = []
            if event in ("disabled", "expired"):
                reason = info.get("reason") if event == "disabled" else "sending switched off: its time ran out"
                ctx.pending.cancel_all()
                cancelled = approvals.cancel_all_pending(m, reason)
            n = len(cancelled)
            if event == "enabled":
                m.audit("user", "sending.enabled", info, f"sending ON for {info['duration']}")
            elif event == "disabled":
                m.audit("user", "sending.disabled", {"cancelled_approvals": cancelled, **info},
                        f"sending OFF until restart; {n} pending send(s) cancelled")
            elif event == "expired":
                m.audit("system", "sending.expired", {"cancelled_approvals": cancelled, **info},
                        f"sending switched OFF automatically after {info['duration']}; {n} pending send(s) cancelled")
        finally:
            m.close()
    switch.add_listener(on_switch)
    app.state.security = security

    routes_pages.register(app, ctx)
    routes_draft.register(app, ctx)
    routes_tasks.register(app, ctx)
    routes_replies.register(app, ctx)
    routes_compose.register(app, ctx)
    routes_attach.register(app, ctx)
    routes_sending.register(app, ctx)
    routes_jobs.register(app, ctx)
    routes_outreach.register(app, ctx)

    def audit_rejection(request, rej):
        m = Memory(db_path)
        try:
            m.audit("ui", "request_rejected", {"method": request.method, "path": request.url.path,
                                               "check": rej.check}, rej.reason, ok=False)
        finally:
            m.close()

    sec.install(app, security, on_reject=audit_rejection)  # guards everything incl. /static
    install_request_log(app)                                   # outermost: rejected requests are logged too
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    return app
