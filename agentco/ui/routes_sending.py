"""Turning sending ON from the UI. Two steps, nothing changes until the second:

  1. POST /send/enable with no confirmation fields only shows the confirmation page (it never enables anything).
  2. POST /send/enable with the confirmation checkbox, a valid duration and the single-use token that page issued.

Every POST here goes through the same session / Origin / CSRF checks as the rest of the UI. Turning sending OFF is
POST /send/disable (routes_draft.py). The state itself lives in agentco/sendcontrol.py (memory only)."""
from __future__ import annotations

import hmac
import secrets
import threading
import time

from fastapi import Form, Request

from agentco.sendcontrol import DEFAULT_DURATION, DURATIONS, SendLocked
from agentco.ui.context import Ctx, redirect

NONCE_TTL = 300.0       # seconds the confirmation page stays valid


def register(app, ctx: Ctx) -> None:
    lock = threading.Lock()
    nonce = {"value": None, "at": 0.0}           # memory only, single use

    def issue() -> str:
        with lock:
            nonce["value"], nonce["at"] = secrets.token_urlsafe(24), time.monotonic()
            return nonce["value"]

    def consume(supplied: str) -> bool:
        with lock:
            ok = bool(nonce["value"] and supplied and hmac.compare_digest(supplied, nonce["value"])
                      and time.monotonic() - nonce["at"] <= NONCE_TTL)
            nonce["value"] = None                 # one try per page view
            return ok

    def page(request: Request, *, error: str | None = None, status: int = 200):
        resp = ctx.render(request, "send_confirm.html", nonce=issue(), error=error, locked=ctx.switch.locked(),
                          durations=[(k, v[0]) for k, v in DURATIONS.items()], default=DEFAULT_DURATION,
                          delay=int(ctx.send_delay) if float(ctx.send_delay).is_integer() else ctx.send_delay, tab="")
        resp.status_code = status
        return resp

    @app.post("/send/enable")
    def enable_sending(request: Request, duration: str = Form(""), confirm: str = Form(""), nonce_field: str = Form("", alias="nonce")):
        if ctx.switch.locked():
            return page(request, status=409)
        if confirm != "yes" or not consume(nonce_field):      # a direct POST, or a stale page: show the page, change nothing
            return page(request)
        if duration not in DURATIONS:
            return page(request, error="Choose how long sending should stay ON.", status=400)
        try:
            ctx.switch.enable(duration)                       # audited by the switch's listener
        except SendLocked:
            return page(request, status=409)
        return redirect("/replies", "sending_on")
