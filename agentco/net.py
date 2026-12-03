"""Outbound network behaviour for Google: IPv4-only resolution, timeouts, clear errors, safe retries.

Why this exists: on some networks the IPv6 route to Google is broken, and the Google API client
(httplib2) and OAuth token refresh (requests/urllib3) try IPv6 first, so every call hangs until it
times out (WinError 10060). Both libraries resolve names with `socket.getaddrinfo(host, port, 0, ...)`
("any family"), so a narrowly scoped wrapper around it fixes both.

Rules in this module:
  * only hostnames that belong to Google are affected (everything else resolves as normal);
  * only "any family" lookups are changed; an explicit family request is left alone;
  * if a Google host has no IPv4 record at all, we fall back to the normal lookup (IPv6-only networks);
  * READ-ONLY Gmail calls are retried (default 2 extra attempts); writes, and above all drafts.send,
    run exactly once and are never retried automatically.
"""
from __future__ import annotations

import errno
import logging
import re
import socket
import ssl
import time

from agentco import config

log = logging.getLogger("agentco.net")

NETWORK_MESSAGE = "Can't reach Gmail. Run `agentco net-check`."
CLAUDE_LOGIN_MESSAGE = "Claude login expired. Run `claude` then `/login` in another terminal, then retry."
GMAIL_LOGIN_MESSAGE = "Gmail login expired. Run `agentco auth`, then retry."

GOOGLE_SUFFIXES = (".googleapis.com", ".google.com", ".googleusercontent.com", ".gstatic.com")
GOOGLE_EXACT = frozenset({"googleapis.com", "google.com"})


class NetworkError(Exception):
    """Gmail / Google could not be reached (timeout, refused, DNS, unreachable network)."""

    def __init__(self, message: str = NETWORK_MESSAGE):
        super().__init__(message)


# ---------------------------------------------------------------------------------------------------
# IPv4-only name resolution for Google hosts
# ---------------------------------------------------------------------------------------------------
def is_google_host(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "ignore")
    if not isinstance(host, str):
        return False
    h = host.strip().lower().rstrip(".")
    return h in GOOGLE_EXACT or h.endswith(GOOGLE_SUFFIXES)


_original_getaddrinfo = None          # set while our wrapper is installed


def install_ipv4_resolver() -> bool:
    """Wrap socket.getaddrinfo (idempotent). Returns True if the wrapper is active afterwards."""
    global _original_getaddrinfo
    if _original_getaddrinfo is not None:
        return True
    original = socket.getaddrinfo
    _original_getaddrinfo = original

    def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        if family in (0, socket.AF_UNSPEC) and is_google_host(host):
            try:
                found = original(host, port, socket.AF_INET, type, proto, flags)
                if found:
                    return found                     # IPv4 only: the broken IPv6 route is never tried
            except socket.gaierror:
                pass                                 # no IPv4 record: use the normal lookup instead
        return original(host, port, family, type, proto, flags)

    socket.getaddrinfo = getaddrinfo
    return True


def uninstall_ipv4_resolver() -> None:
    global _original_getaddrinfo
    if _original_getaddrinfo is not None:
        socket.getaddrinfo = _original_getaddrinfo
        _original_getaddrinfo = None


def ipv4_resolver_active() -> bool:
    return _original_getaddrinfo is not None


def raw_getaddrinfo():
    """The resolver as it would behave without our wrapper (for diagnostics)."""
    return _original_getaddrinfo or socket.getaddrinfo


def setup(force_ipv4: bool | None = None) -> dict:
    """Apply the network settings. Safe to call many times. Returns what is in effect."""
    force = config.FORCE_IPV4 if force_ipv4 is None else force_ipv4
    if force:
        install_ipv4_resolver()
    else:
        uninstall_ipv4_resolver()
    try:
        import httplib2
        # Keep httplib2's own connection retries to a single attempt (our wrapper does the read retries).
        # The re-send-on-dropped-connection hazard for POSTs is handled by NoResendHttp, not by this setting.
        httplib2.RETRIES = 1
    except ImportError:  # pragma: no cover
        pass
    return {"force_ipv4": ipv4_resolver_active(), "timeout": config.HTTP_TIMEOUT, "read_retries": config.READ_RETRIES}


# ---------------------------------------------------------------------------------------------------
# an HTTP client that never re-sends a request which could have side effects (e.g. drafts.send)
# ---------------------------------------------------------------------------------------------------
class ResendBlockedError(ConnectionError):
    """The connection dropped after a non-idempotent request was sent. It was NOT re-sent: it may or may
    not have reached the server, so the outcome is unknown."""


class _OnceConnection:
    """Lets exactly one request go out on this connection object; a second one (httplib2 re-sending after
    the server dropped the connection without answering) is refused."""

    def __init__(self, conn):
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_sent", False)

    def request(self, *args, **kwargs):
        if self._sent:
            raise ResendBlockedError("connection lost after the request was sent; not re-sent (outcome unknown)")
        object.__setattr__(self, "_sent", True)
        return self._conn.request(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __setattr__(self, name, value):
        setattr(self._conn, name, value)


try:
    import httplib2 as _httplib2
except ImportError:  # pragma: no cover
    _httplib2 = None

if _httplib2 is not None:
    class NoResendHttp(_httplib2.Http):
        """httplib2 silently re-sends a request when the server closes the connection without answering,
        regardless of httplib2.RETRIES (it assumes a stale keep-alive socket). Harmless for GET, but for a
        POST such as drafts.send it can duplicate the effect. This client sends anything other than
        GET/HEAD/OPTIONS at most once; the failure then surfaces as a network error (outcome unknown)."""

        def _conn_request(self, conn, request_uri, method, body, headers):
            if (method or "GET").upper() not in ("GET", "HEAD", "OPTIONS"):
                conn = _OnceConnection(conn)
            return super()._conn_request(conn, request_uri, method, body, headers)
else:  # pragma: no cover
    NoResendHttp = None


# ---------------------------------------------------------------------------------------------------
# recognising network failures, and describing any error for a human
# ---------------------------------------------------------------------------------------------------
_WIN_NET_ERRORS = {10049, 10050, 10051, 10053, 10054, 10060, 10061, 10065}
_NET_ERRNOS = {getattr(errno, n) for n in ("ETIMEDOUT", "ECONNREFUSED", "ECONNRESET", "ECONNABORTED", "ENETUNREACH",
                                           "EHOSTUNREACH", "ENETDOWN", "EADDRNOTAVAIL") if hasattr(errno, n)}
_NET_CLASS_NAMES = {"ServerNotFoundError", "TransportError", "ConnectTimeout", "ReadTimeout", "ConnectTimeoutError",
                    "ReadTimeoutError", "NewConnectionError", "MaxRetryError", "ProxyError"}
_NET_MODULE_PREFIXES = ("httplib2", "google.auth", "requests", "urllib3")


def is_network_error(exc: BaseException | None) -> bool:
    """True for timeouts, refused/reset connections, DNS failures and unreachable networks, also when
    they are wrapped in another exception (raise X from Y)."""
    seen, stack = set(), [exc]
    while stack and len(seen) < 8:
        e = stack.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        if isinstance(e, (socket.timeout, TimeoutError, socket.gaierror, ConnectionError)):
            return True
        if isinstance(e, ssl.SSLError) and "timed out" in str(e).lower():
            return True
        if isinstance(e, OSError) and (getattr(e, "winerror", None) in _WIN_NET_ERRORS or e.errno in _NET_ERRNOS):
            return True
        for cls in type(e).__mro__:
            if cls.__name__ in _NET_CLASS_NAMES and cls.__module__.startswith(_NET_MODULE_PREFIXES):
                return True
            if cls.__name__ == "ConnectionError" and cls.__module__.startswith(_NET_MODULE_PREFIXES):
                return True
        stack.extend([e.__cause__, e.__context__])
    return False


_CLAUDE_LOGIN_RE = re.compile(
    r"/login|not logged in|please log ?in|oauth token (?:has )?expired|authentication_error|invalid api key|"
    r"invalid x-api-key|invalid bearer token|token (?:has )?expired.{0,40}claude|claude.{0,40}(?:login|log in)", re.I)
_GMAIL_LOGIN_RE = re.compile(
    r"invalid_grant|token has been expired or revoked|invalid_client|unauthorized_client|"
    r"request had invalid authentication credentials", re.I)
_errlog = logging.getLogger("agentco.errors")


def _chain(exc: BaseException | None):
    seen, stack = set(), [exc]
    while stack and len(seen) < 8:
        e = stack.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        yield e
        stack.extend([e.__cause__, e.__context__])


def error_kind(exc: BaseException | None) -> str | None:
    """'gmail_login' | 'claude_login' | 'network' | None, looking through wrapped exceptions too."""
    for e in _chain(exc):
        names = {(c.__module__, c.__name__) for c in type(e).__mro__}
        if any(m.startswith("google.auth") and n == "RefreshError" for m, n in names):
            return "gmail_login"
        if any(n == "HttpError" for _, n in names) and getattr(getattr(e, "resp", None), "status", None) == 401:
            return "gmail_login"
        if _GMAIL_LOGIN_RE.search(str(e)):
            return "gmail_login"
        if _CLAUDE_LOGIN_RE.search(str(e)):
            return "claude_login"
    if isinstance(exc, NetworkError) or is_network_error(exc):
        return "network"
    return None


def describe(exc: BaseException) -> str:
    """The cause in plain words, safe to show in the page. The raw error (with traceback) goes to the
    terminal log so nothing is lost:
      * Claude login expired -> run `claude` then `/login`;
      * Gmail token expired or revoked -> run `agentco auth`;
      * network -> run `agentco net-check`."""
    _errlog.warning("error shown to the user: %s: %s", type(exc).__name__, exc, exc_info=exc)
    kind = error_kind(exc)
    if kind == "gmail_login":
        return GMAIL_LOGIN_MESSAGE
    if kind == "claude_login":
        return CLAUDE_LOGIN_MESSAGE
    if kind == "network":
        return str(exc) if isinstance(exc, NetworkError) and str(exc) else NETWORK_MESSAGE
    text = " ".join(str(exc).split())
    return f"{type(exc).__name__}: {text[:300]}"


# ---------------------------------------------------------------------------------------------------
# a proxy around the Gmail service: reads retry, writes (and sends) run exactly once
# ---------------------------------------------------------------------------------------------------
READ_METHODS = frozenset({"get", "list", "getProfile"})      # anything else is treated as a write


class RetryPolicy:
    def __init__(self, retries: int | None = None, backoff=(0.5, 1.0), sleep=time.sleep):
        self.retries = config.READ_RETRIES if retries is None else retries
        self.backoff = backoff
        self.sleep = sleep


class _Request:
    def __init__(self, request, method: str, policy: RetryPolicy):
        self._request, self._method, self._policy = request, method, policy

    def execute(self, *args, **kwargs):
        read = self._method in READ_METHODS
        attempts = 1 + (self._policy.retries if read else 0)      # writes/sends: ONE attempt, always
        for i in range(attempts):
            try:
                return self._request.execute(*args, **kwargs)
            except Exception as e:
                if not is_network_error(e):
                    raise
                if i == attempts - 1:
                    log.error("Gmail %s failed after %d attempt(s): %s", self._method, attempts, e)
                    raise NetworkError() from e
                delay = self._policy.backoff[min(i, len(self._policy.backoff) - 1)] if self._policy.backoff else 0
                log.warning("Gmail %s network error (%s); retry %d/%d in %.1fs", self._method, type(e).__name__,
                            i + 1, attempts - 1, delay)
                self._policy.sleep(delay)

    def __getattr__(self, name):
        return getattr(self._request, name)


class _Node:
    def __init__(self, obj, name: str, policy: RetryPolicy):
        self._obj, self._name, self._policy = obj, name, policy

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return _Node(getattr(self._obj, name), name, self._policy)

    def __call__(self, *args, **kwargs):
        result = self._obj(*args, **kwargs)
        if hasattr(result, "execute"):
            return _Request(result, self._name, self._policy)
        return _Node(result, self._name, self._policy)


def wrap_service(service, policy: RetryPolicy | None = None):
    """Wrap a googleapiclient service so every .execute() follows the retry rules above."""
    return _Node(service, "", policy or RetryPolicy())


# ---------------------------------------------------------------------------------------------------
# diagnostics (used by `agentco net-check`)
# ---------------------------------------------------------------------------------------------------
def diagnose(host: str = "gmail.googleapis.com", port: int = 443, url: str | None = None,
             timeout: float | None = None) -> tuple[bool, list[str]]:
    """Resolve, connect and fetch a public Google URL. Returns (ok, lines)."""
    import urllib.request
    timeout = timeout or min(config.HTTP_TIMEOUT, 15)
    lines = [f"force IPv4 for Google hosts: {'ON' if ipv4_resolver_active() else 'OFF'}"
             f" (AGENTCO_FORCE_IPV4, default on); timeout {config.HTTP_TIMEOUT:g}s; read retries {config.READ_RETRIES}"]
    ok = True
    fam = {socket.AF_INET: "IPv4", socket.AF_INET6: "IPv6"}
    try:
        raw = raw_getaddrinfo()(host, port, 0, socket.SOCK_STREAM)
        lines.append(f"{host} as the system resolver returns it: "
                     + ", ".join(f"{fam.get(r[0], r[0])} {r[4][0]}" for r in raw[:6]))
        used = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        lines.append(f"{host} as this app resolves it:        "
                     + ", ".join(f"{fam.get(r[0], r[0])} {r[4][0]}" for r in used[:6]))
    except OSError as e:
        return False, lines + [f"DNS lookup failed: {describe(e)}"]
    t0 = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            lines.append(f"TCP connect to {host}:{port} OK via {s.getpeername()[0]} "
                         f"({(time.monotonic() - t0) * 1000:.0f} ms)")
    except OSError as e:
        ok = False
        lines.append(f"TCP connect to {host}:{port} FAILED after {time.monotonic() - t0:.1f}s: {describe(e)}")
    test_url = url or "https://www.googleapis.com/discovery/v1/apis/gmail/v1/rest"
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(test_url, timeout=timeout) as r:   # a public, read-only document
            lines.append(f"HTTPS GET {test_url.split('?')[0]} -> {r.status} in {time.monotonic() - t0:.1f}s")
    except OSError as e:
        ok = False
        lines.append(f"HTTPS GET failed after {time.monotonic() - t0:.1f}s: {describe(e)}")
    lines.append("RESULT: " + ("OK, Google is reachable." if ok else NETWORK_MESSAGE))
    return ok, lines
