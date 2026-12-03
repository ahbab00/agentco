"""Local-UI security: Host/Origin checks, per-launch token -> session cookie, CSRF, CSP.

Threat model: a malicious website in your browser trying to talk to this localhost server
(DNS rebinding, CSRF, cross-origin fetch), and malicious email content.

Primary protections: the SameSite=Strict session cookie and the per-session CSRF token.
The Origin check is defence in depth. Browsers send `Origin: null` (or no Origin) on same-origin
form posts in some configurations (e.g. Referrer-Policy: no-referrer), so a null/missing Origin is
accepted ONLY when the request also has a valid CSRF token, a valid session cookie, and a Host that
is localhost/127.0.0.1 on this server's port. Any other explicit Origin is rejected.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import logging
import secrets
from urllib.parse import parse_qs

from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response

log = logging.getLogger("agentco.ui.security")

ALLOWED_HOSTS = {"127.0.0.1", "localhost"}
COOKIE_NAME = "agentco_session"
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
SAME_ORIGIN_FETCH = {"same-origin", "none"}
# Multipart bodies (file uploads) are accepted ONLY here. A plain HTML form cannot set a CSRF header, so
# this route reads the token from the query string (?csrf=...); everything else still applies.
MULTIPART_PATHS = {"/attachments/upload"}
MAX_UPLOAD_REQUEST = 10 * 1024 * 1024 + 256 * 1024      # one 10 MB file plus the small form fields

CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
       "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")

HINTS = {
    "host": "Open the UI at the address printed by `agentco ui` (127.0.0.1 or localhost, same port).",
    "session": "Your session is missing or expired. Run `agentco ui` again and open the new link.",
    "csrf": "The page that sent this form is stale or was not served by this server. Reload and try again.",
    "origin": "The request came from a different site. If this was you, open the UI directly and retry.",
    "fetch-metadata": "The browser reports this request is not same-origin. Open the UI directly and retry.",
    "multipart": "File uploads are only accepted from the attachment upload forms.",
    "size": "That upload is too large. Files may be at most 10 MB.",
}


class Security:
    def __init__(self, port: int | None = None) -> None:
        self.port = port                                            # the port we actually serve on
        self.launch_token: str | None = secrets.token_urlsafe(32)   # single use
        self.session_secret = secrets.token_urlsafe(32)             # new on every launch

    # -- tokens ----------------------------------------------------------------------
    def csrf_token(self) -> str:
        return hmac.new(self.session_secret.encode(), b"csrf-v1", hashlib.sha256).hexdigest()

    def check_cookie(self, request: Request) -> bool:
        got = request.cookies.get(COOKIE_NAME, "")
        return hmac.compare_digest(got.encode(), self.session_secret.encode())

    def check_csrf(self, supplied: str | None) -> bool:
        return bool(supplied) and hmac.compare_digest(supplied.encode(), self.csrf_token().encode())

    def exchange_launch_token(self, supplied: str | None) -> bool:
        """One-time: the URL token is valid once, then dead (it may linger in browser history)."""
        if not self.launch_token or not supplied:
            return False
        ok = hmac.compare_digest(supplied.encode(), self.launch_token.encode())
        if ok:
            self.launch_token = None
        return ok


class Rejection(Exception):
    def __init__(self, check: str, reason: str, status: int = 403):
        super().__init__(reason)
        self.check, self.reason, self.status = check, reason, status


def _clip(value: object, n: int = 120) -> str:
    s = repr(value)
    return s if len(s) <= n else s[: n - 1] + "…'"


def split_host(host: str) -> tuple[str, str]:
    """'127.0.0.1:8000' -> ('127.0.0.1', '8000'); '[::1]:80' handled; no port -> ''."""
    if host.startswith("["):
        name, _, rest = host.partition("]")
        return name + "]", rest.lstrip(":")
    name, _, port = host.partition(":")
    return name.lower(), port


def check_host(request: Request, security: Security) -> tuple[str, str]:
    host = request.headers.get("host", "")
    name, port = split_host(host)
    if name not in ALLOWED_HOSTS:
        raise Rejection("host", f"Host header {_clip(host)} is not localhost or 127.0.0.1", 400)
    if security.port is not None and port != str(security.port):
        raise Rejection("host", f"Host port {_clip(port)} is not this server's port {security.port}", 400)
    return name, port


def expected_origins(port: str) -> list[str]:
    suffix = f":{port}" if port else ""
    return [f"http://127.0.0.1{suffix}", f"http://localhost{suffix}"]


def check_unsafe_request(request: Request, security: Security, port: str, supplied_csrf: str | None) -> None:
    """Origin / fetch-metadata / CSRF checks for state-changing requests. Raises Rejection."""
    sfs = request.headers.get("sec-fetch-site")
    if sfs is not None and sfs not in SAME_ORIGIN_FETCH:
        raise Rejection("fetch-metadata", f"Sec-Fetch-Site is {_clip(sfs)}, expected same-origin")
    origin = request.headers.get("origin")
    if origin is not None and origin != "null":
        allowed = expected_origins(port)
        if origin not in allowed:
            raise Rejection("origin", f"Origin is {_clip(origin)}, expected one of {allowed}")
    # null / missing Origin, and a matching one, all still need a valid CSRF token (cookie and
    # host were verified before we got here).
    if supplied_csrf is None or supplied_csrf == "":
        raise Rejection("csrf", f"CSRF token missing (Origin was {_clip(origin)})")
    if not security.check_csrf(supplied_csrf):
        raise Rejection("csrf", f"CSRF token invalid (Origin was {_clip(origin)})")


def harden(response: Response) -> Response:
    response.headers["Content-Security-Policy"] = CSP
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"   # browsers then send a real Origin on posts
    response.headers["Cache-Control"] = "no-store"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    return response


def error_page(rej: Rejection) -> Response:
    """Readable rejection page. The reason can contain request-controlled text: always escaped."""
    body = (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>Request blocked</title>"
        "<link rel=\"stylesheet\" href=\"/static/app.css\"></head><body><main>"
        f"<h1>Request blocked ({rej.status})</h1>"
        f"<p class=\"error\"><strong>{html.escape(rej.check)} check:</strong> {html.escape(rej.reason)}</p>"
        f"<p>{html.escape(HINTS.get(rej.check, ''))}</p>"
        "<p><a href=\"/\">Back to the digest</a></p></main></body></html>"
    )
    return harden(Response(body, status_code=rej.status, media_type="text/html"))


def install(app, security: Security, on_reject=None) -> None:
    """Install the one middleware that guards EVERY request (including unknown paths).
    on_reject(request, rejection) is called for every rejection (used for the audit log)."""

    def reject(request: Request, rej: Rejection) -> Response:
        log.warning("REJECTED %s %s: %s check: %s", request.method, request.url.path, rej.check, rej.reason)
        if on_reject:
            try:
                on_reject(request, rej)
            except Exception:  # auditing must never turn a rejection into a crash
                log.exception("could not audit rejection")
        return error_page(rej)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        try:
            # 1. DNS-rebinding defence: only localhost / 127.0.0.1 Host headers, on our port.
            _, port = check_host(request, security)

            # 2. One-time login: exchanges the launch token for the session cookie.
            if request.url.path == "/login" and request.method == "GET":
                if security.exchange_launch_token(request.query_params.get("token")):
                    resp = RedirectResponse("/replies", status_code=303)   # land on Replies
                    resp.set_cookie(COOKIE_NAME, security.session_secret, httponly=True,
                                    samesite="strict", path="/")
                    return harden(resp)
                raise Rejection("session", "login link is invalid or was already used")

            # 3. Session cookie required on everything else.
            if not security.check_cookie(request):
                raise Rejection("session", "session cookie is missing or does not match this server run")

            # 4. State-changing requests: origin / fetch-metadata / CSRF.
            if request.method in UNSAFE_METHODS:
                supplied = request.headers.get("x-csrf-token")
                ctype = request.headers.get("content-type", "")
                if ctype.lower().startswith("multipart/"):
                    if request.url.path not in MULTIPART_PATHS:
                        raise Rejection("multipart", "multipart bodies are not accepted on this route", 415)
                    try:
                        length = int(request.headers.get("content-length", ""))
                    except ValueError:
                        raise Rejection("size", "an upload must declare its size", 411) from None
                    if length > MAX_UPLOAD_REQUEST:
                        raise Rejection("size", f"upload is {length} bytes; the limit is 10 MB per file", 413)
                    supplied = supplied or request.query_params.get("csrf")
                if supplied is None:
                    if ctype.startswith("application/x-www-form-urlencoded"):
                        body = (await request.body()).decode("utf-8", "replace")
                        supplied = (parse_qs(body).get("csrf") or [None])[0]
                check_unsafe_request(request, security, port, supplied)
        except Rejection as rej:
            return reject(request, rej)

        return harden(await call_next(request))
