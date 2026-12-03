"""IPv4-only Google resolution, 30 s timeouts, clear network errors, read retries, and a send that is
never retried. Fake resolver / fake transports / local servers only: nothing here talks to the internet."""
import base64
import errno
import socket
import threading
import time
from collections import Counter

import httplib2
import pytest

from agentco import config, net
from agentco.agents.email.gmail_client import GmailClient, build_service
from tests.test_sender_stage_c import approve, build, status
from tests.ui_helpers import FakeGmail, make_client, make_thread, seed, seed_draft

GOOGLE_HOSTS = ["gmail.googleapis.com", "oauth2.googleapis.com", "www.googleapis.com", "accounts.google.com",
                "lh3.googleusercontent.com"]
OTHER_HOSTS = ["example.com", "localhost", "api.anthropic.com", "evilgoogle.com", "accounts.google.com.evil.com"]


@pytest.fixture(autouse=True)
def clean_net():
    """Every test starts and ends with the real socket.getaddrinfo and httplib2 defaults."""
    saved = (socket.getaddrinfo, httplib2.RETRIES)
    net.uninstall_ipv4_resolver()
    yield
    net.uninstall_ipv4_resolver()
    socket.getaddrinfo, httplib2.RETRIES = saved


class FakeResolver:
    """A resolver that, like the broken network in question, returns an IPv6 address FIRST."""

    def __init__(self, v6="2001:db8::1", v4="127.0.0.1", has_v4=True):
        self.v6, self.v4, self.has_v4, self.calls = v6, v4, has_v4, []

    def __call__(self, host, port, family=0, type=0, proto=0, flags=0):
        self.calls.append((host, family))
        out = []
        if family in (0, socket.AF_UNSPEC, socket.AF_INET6):
            out.append((socket.AF_INET6, type or socket.SOCK_STREAM, 6, "", (self.v6, port, 0, 0)))
        if self.has_v4 and family in (0, socket.AF_UNSPEC, socket.AF_INET):
            out.append((socket.AF_INET, type or socket.SOCK_STREAM, 6, "", (self.v4, port)))
        if not out:
            raise socket.gaierror(socket.EAI_NONAME, "no address")
        return out

    def families_for(self, hosts):
        return [f for h, f in self.calls if h in hosts]


def families(result):
    return [r[0] for r in result]


# ===== the option: default ON, can be turned OFF ============================================================
@pytest.mark.parametrize("value,expected", [(None, True), ("", True), ("  ", True), ("1", True), ("true", True),
                                            ("YES", True), ("0", False), ("false", False), ("No", False), ("off", False)])
def test_force_ipv4_flag_parsing_default_on(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("AGENTCO_FORCE_IPV4", raising=False)
    else:
        monkeypatch.setenv("AGENTCO_FORCE_IPV4", value)
    assert config.env_flag("AGENTCO_FORCE_IPV4", True) is expected


def test_setup_follows_the_config_flag_and_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", FakeResolver())
    monkeypatch.setattr(config, "FORCE_IPV4", True)
    assert net.setup()["force_ipv4"] is True and net.ipv4_resolver_active()
    monkeypatch.setattr(config, "FORCE_IPV4", False)
    assert net.setup()["force_ipv4"] is False and not net.ipv4_resolver_active()
    assert net.setup(force_ipv4=True)["force_ipv4"] is True                    # explicit argument wins
    assert net.setup(force_ipv4=False)["force_ipv4"] is False


# ===== resolution: only IPv4 for Google hosts when ON ==========================================================
@pytest.mark.parametrize("host", GOOGLE_HOSTS)
def test_google_hosts_resolve_to_ipv4_only_when_on(monkeypatch, host):
    fake = FakeResolver()
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    assert families(socket.getaddrinfo(host, 443, 0, socket.SOCK_STREAM))[0] == socket.AF_INET6   # baseline: IPv6 first
    net.setup(force_ipv4=True)
    fake.calls.clear()
    res = socket.getaddrinfo(host, 443, 0, socket.SOCK_STREAM)
    assert families(res) == [socket.AF_INET] and res[0][4] == ("127.0.0.1", 443)
    assert fake.calls == [(host, socket.AF_INET)]                      # IPv6 was never even asked for
    assert families(socket.getaddrinfo(host, 443)) == [socket.AF_INET]  # default args too


@pytest.mark.parametrize("host", OTHER_HOSTS)
def test_other_hosts_are_untouched_narrow_scope(monkeypatch, host):
    fake = FakeResolver()
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    net.setup(force_ipv4=True)
    fake.calls.clear()
    res = socket.getaddrinfo(host, 443, 0, socket.SOCK_STREAM)
    assert families(res) == [socket.AF_INET6, socket.AF_INET] and fake.calls == [(host, 0)]


def test_explicit_family_requests_are_left_alone(monkeypatch):
    fake = FakeResolver()
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    net.setup(force_ipv4=True)
    assert families(socket.getaddrinfo("gmail.googleapis.com", 443, socket.AF_INET6, socket.SOCK_STREAM)) == [socket.AF_INET6]


def test_option_off_leaves_resolution_alone_ipv6_first(monkeypatch):
    fake = FakeResolver()
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    assert net.setup(force_ipv4=False)["force_ipv4"] is False
    res = socket.getaddrinfo("gmail.googleapis.com", 443, 0, socket.SOCK_STREAM)
    assert families(res) == [socket.AF_INET6, socket.AF_INET] and fake.calls[-1] == ("gmail.googleapis.com", 0)
    assert socket.getaddrinfo is fake                                   # nothing was wrapped


def test_a_google_host_with_no_ipv4_record_falls_back_instead_of_failing(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", FakeResolver(has_v4=False))      # an IPv6-only network
    net.setup(force_ipv4=True)
    res = socket.getaddrinfo("gmail.googleapis.com", 443, 0, socket.SOCK_STREAM)
    assert families(res) == [socket.AF_INET6]


def test_install_is_idempotent_and_uninstall_restores_the_original(monkeypatch):
    fake = FakeResolver()
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    net.setup(force_ipv4=True)
    wrapped = socket.getaddrinfo
    net.setup(force_ipv4=True)
    assert socket.getaddrinfo is wrapped and wrapped is not fake        # not double-wrapped
    net.uninstall_ipv4_resolver()
    assert socket.getaddrinfo is fake


@pytest.mark.parametrize("host,expected", [("gmail.googleapis.com", True), ("GMAIL.GoogleAPIs.com.", True),
                                           ("googleapis.com", True), (b"oauth2.googleapis.com", True),
                                           ("evilgoogle.com", False), ("googleapis.com.evil.com", False),
                                           ("example.com", False), (None, False), (443, False)])
def test_google_host_matching(host, expected):
    assert net.is_google_host(host) is expected


# ===== proof with the REAL client libraries (local server, fake resolver) =========================================
@pytest.fixture
def web_port():
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def do_POST(self):
            # Drain the request body BEFORE answering. Closing a socket that still has unread data makes
            # Windows send a RST, and the client then fails reading the reply with WinError 10053
            # ("connection aborted"), depending purely on timing (this was the intermittent failure).
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.do_GET()

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


class RecordingSocket(socket.socket):
    """Records every connect() attempt. An IPv6 attempt fails like the broken route in question (a timeout);
    Google host names are pointed at the local test server."""
    attempts: list = []

    def connect(self, address):
        host, port = address[0], address[1]
        RecordingSocket.attempts.append((self.family, host))
        if self.family == socket.AF_INET6:
            raise TimeoutError("timed out (the IPv6 route to Google is broken)")
        if net.is_google_host(host):
            address = ("127.0.0.1", port)
        return super().connect(address)


@pytest.fixture
def recorded(monkeypatch):
    RecordingSocket.attempts = []
    monkeypatch.setattr(socket, "socket", RecordingSocket)
    return RecordingSocket.attempts


def test_gmail_api_client_and_token_refresh_use_only_ipv4_when_on(monkeypatch, web_port, recorded):
    """The Gmail API (httplib2) and the OAuth token refresh (requests/urllib3) both resolve names with
    getaddrinfo(any family). With the option on, only IPv4 is ever requested, created and connected."""
    import requests
    fake = FakeResolver()                                              # returns an IPv6 address FIRST
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    net.setup(force_ipv4=True)

    resp, body = net.NoResendHttp(timeout=5, proxy_info=None).request(f"http://gmail.googleapis.com:{web_port}/gmail/v1")
    assert resp.status == 200 and body == b"ok"                                       # Gmail API path
    s = requests.Session()
    s.trust_env = False
    assert s.post(f"http://oauth2.googleapis.com:{web_port}/token", data={"x": "1"}, timeout=5).status_code == 200   # token refresh path

    asked = fake.families_for(set(GOOGLE_HOSTS))
    assert asked and all(f == socket.AF_INET for f in asked), asked                    # resolver only asked for IPv4
    google_attempts = [a for a in recorded if a[1] in GOOGLE_HOSTS or a[1] == "127.0.0.1"]
    assert google_attempts and all(fam == socket.AF_INET for fam, _ in google_attempts), google_attempts   # no IPv6 socket was connected


def test_with_the_option_off_the_client_tries_ipv6_first_which_is_the_original_problem(monkeypatch, web_port, recorded):
    fake = FakeResolver()
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    net.setup(force_ipv4=False)
    try:
        net.NoResendHttp(timeout=5, proxy_info=None).request(f"http://gmail.googleapis.com:{web_port}/gmail/v1")
    except Exception:
        pass                                                           # a broken IPv6 route makes the call time out
    assert fake.families_for({"gmail.googleapis.com"})[0] == 0         # any family was requested...
    assert recorded and recorded[0][0] == socket.AF_INET6              # ...and IPv6 was tried FIRST


# ===== timeouts ====================================================================================================
class FakeCreds:
    token, valid, expired, refresh_token = "t", False, True, "r"

    def __init__(self):
        self.refresh_request = None

    def refresh(self, request):
        self.refresh_request = request
        self.valid = True

    def to_json(self):
        return "{}"


def test_gmail_http_client_has_an_explicit_30_second_timeout(monkeypatch):
    import googleapiclient.discovery as discovery
    captured = {}
    monkeypatch.setattr(discovery, "build", lambda *a, **kw: captured.update(kw) or object())
    build_service(FakeCreds())
    http = captured["http"]
    assert "credentials" not in captured and config.HTTP_TIMEOUT == 30.0
    assert http.http.timeout == 30.0 and isinstance(http.http, net.NoResendHttp)
    monkeypatch.setattr(config, "HTTP_TIMEOUT", 12.5)
    build_service(FakeCreds())
    assert captured["http"].http.timeout == 12.5


def test_token_refresh_uses_the_same_timeout_and_reports_network_failure_clearly(monkeypatch, tmp_path):
    from agentco.agents.email import gmail_client
    from google.oauth2.credentials import Credentials
    import google_auth_httplib2

    token = tmp_path / "token.json"
    token.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config, "GMAIL_TOKEN", token)
    creds = FakeCreds()
    monkeypatch.setattr(Credentials, "from_authorized_user_file", staticmethod(lambda *a, **k: creds))
    assert gmail_client.authorize() is creds
    req = creds.refresh_request
    assert isinstance(req, google_auth_httplib2.Request) and req.http.timeout == 30.0

    class Down(FakeCreds):
        def refresh(self, request):
            raise TimeoutError("timed out")

    monkeypatch.setattr(Credentials, "from_authorized_user_file", staticmethod(lambda *a, **k: Down()))
    with pytest.raises(net.NetworkError, match=r"Can't reach Gmail\. Run `agentco net-check`\."):
        gmail_client.authorize()


# ===== recognising network errors ==================================================================================
def raise_from(exc):
    try:
        try:
            raise exc
        except Exception as inner:
            raise RuntimeError("wrapper") from inner
    except RuntimeError as e:
        return e


NETWORK_ERRORS = [
    TimeoutError("timed out"), socket.timeout("timed out"), socket.gaierror(11001, "getaddrinfo failed"),
    ConnectionResetError(), ConnectionRefusedError(), ConnectionAbortedError(), OSError(errno.ETIMEDOUT, "timed out"),
    OSError(errno.ENETUNREACH, "network is unreachable"), OSError(errno.EHOSTUNREACH, "no route to host"),
    OSError(None, "A connection attempt failed", None, 10060),
    httplib2.ServerNotFoundError("Unable to find the server"), net.ResendBlockedError("x"),
    __import__("google.auth.exceptions", fromlist=["x"]).TransportError("boom"),
    __import__("requests").exceptions.ConnectTimeout(), __import__("requests").exceptions.ConnectionError(),
    __import__("ssl").SSLError("The read operation timed out"),
]


@pytest.mark.parametrize("exc", NETWORK_ERRORS, ids=lambda e: type(e).__name__)
def test_network_errors_are_recognised_and_described_clearly(exc):
    assert net.is_network_error(exc) and net.is_network_error(raise_from(exc))
    assert net.describe(exc) == "Can't reach Gmail. Run `agentco net-check`."


def test_other_errors_are_not_network_errors():
    from googleapiclient.errors import HttpError
    from google.auth.exceptions import RefreshError
    for e in (ValueError("x"), KeyError("k"), FileNotFoundError("f"), PermissionError("p"), RefreshError("bad token"),
              HttpError(httplib2.Response({"status": 404}), b"{}"), OSError(errno.ENOENT, "no file")):
        assert not net.is_network_error(e), e
        if isinstance(e, RefreshError):                       # an expired/revoked Gmail token has its own plain message
            assert net.describe(e) == net.GMAIL_LOGIN_MESSAGE
        else:
            assert net.describe(e).startswith(type(e).__name__)


# ===== read-only Gmail calls retry (2 extra attempts); writes and sends run exactly once ============================
def b64(text):
    return base64.urlsafe_b64encode(text.encode()).decode()


DRAFT = {"id": "d1", "message": {"id": "m1", "threadId": "T1", "payload": {
    "mimeType": "text/plain", "headers": [{"name": "To", "value": "bob@x.com"}, {"name": "Subject", "value": "Re: Hi"}],
    "body": {"data": b64("hello")}}}}
THREAD = {"messages": [{"id": "m1", "payload": {"mimeType": "text/plain", "body": {"data": b64("hi")},
                                                "headers": [{"name": "From", "value": "Bob <bob@x.com>"},
                                                            {"name": "To", "value": "me@x.com"},
                                                            {"name": "Subject", "value": "Hi"}]}}]}
RESULTS = {"users.getProfile": {"emailAddress": "Me@X.com"}, "threads.list": {"threads": [{"id": "t1"}]},
           "threads.get": THREAD, "drafts.get": DRAFT, "drafts.list": {"drafts": []}, "drafts.create": {"id": "dNEW"},
           "drafts.update": {"id": "d1"}, "drafts.delete": {}, "drafts.send": {"id": "msg1"}}


class FlakyService:
    """A Gmail service stand-in. script['drafts.get'] = [TimeoutError(), TimeoutError()] makes the first two
    executes fail; afterwards it returns RESULTS. calls counts every execute()."""

    def __init__(self, script=None):
        self.script = {k: list(v) for k, v in (script or {}).items()}
        self.calls = Counter()
        self._res = ""

    def users(self): self._res = "users"; return self
    def threads(self): self._res = "threads"; return self
    def drafts(self): self._res = "drafts"; return self
    def messages(self): self._res = "messages"; return self

    def _request(self, method):
        key = f"{self._res}.{method}"
        svc = self

        class Req:
            def execute(self):
                svc.calls[key] += 1
                q = svc.script.get(key)
                item = q.pop(0) if q else RESULTS[key]
                if isinstance(item, BaseException):
                    raise item
                return item
        return Req()

    def get(self, **kw): return self._request("get")
    def list(self, **kw): return self._request("list")
    def getProfile(self, **kw): return self._request("getProfile")
    def create(self, **kw): return self._request("create")
    def update(self, **kw): return self._request("update")
    def delete(self, **kw): return self._request("delete")
    def send(self, **kw): return self._request("send")


def client_for(svc, retries=2):
    sleeps = []
    return GmailClient(service=svc, retries=retries, backoff=(0.5, 1.0), sleep=sleeps.append), sleeps


READS = [
    ("list_thread_ids", lambda c: c.list_thread_ids(5), "threads.list"),
    ("get_draft", lambda c: c.get_draft("d1"), "drafts.get"),
    ("my_address", lambda c: c.my_address(), "users.getProfile"),
    ("thread_has_draft", lambda c: c.thread_has_draft("T1"), "drafts.list"),
    ("get_thread", lambda c: c.get_thread("T1"), "threads.get"),
]


@pytest.mark.parametrize("name,call,key", READS, ids=[r[0] for r in READS])
def test_reads_are_retried_up_to_twice_with_backoff(name, call, key):
    svc = FlakyService({key: [TimeoutError("t"), OSError(None, "A connection attempt failed", None, 10060)]})
    client, sleeps = client_for(svc)
    call(client)                                                       # succeeds on the 3rd attempt
    assert svc.calls[key] == 3 and sleeps == [0.5, 1.0]


@pytest.mark.parametrize("name,call,key", READS, ids=[r[0] for r in READS])
def test_reads_give_up_after_three_attempts_with_the_clear_message(name, call, key):
    svc = FlakyService({key: [TimeoutError("t")] * 5})
    client, sleeps = client_for(svc)
    with pytest.raises(net.NetworkError) as ei:
        call(client)
    assert str(ei.value) == "Can't reach Gmail. Run `agentco net-check`."
    assert svc.calls[key] == 3 and len(sleeps) == 2                    # 1 try + 2 retries, nothing more
    assert isinstance(ei.value.__cause__, TimeoutError)


def test_non_network_errors_are_not_retried():
    from googleapiclient.errors import HttpError
    for exc in (ValueError("bad"), HttpError(httplib2.Response({"status": 404}), b"{}")):
        svc = FlakyService({"drafts.get": [exc]})
        client, sleeps = client_for(svc)
        with pytest.raises(type(exc)):
            client.get_draft("d1")
        assert svc.calls["drafts.get"] == 1 and sleeps == []


def test_retry_count_is_configurable(monkeypatch):
    svc = FlakyService({"drafts.get": [TimeoutError()] * 9})
    client, _ = client_for(svc, retries=0)
    with pytest.raises(net.NetworkError):
        client.get_draft("d1")
    assert svc.calls["drafts.get"] == 1
    assert config.READ_RETRIES == 2


WRITES = [
    ("create_standalone_draft", lambda c: c.create_standalone_draft("a@x.com", "S", "B"), "drafts.create"),
    ("delete_draft", lambda c: c.delete_draft("d1"), "drafts.delete"),
    ("update_draft", lambda c: c.update_draft("d1", to="a@x.com", cc="", subject="S", body="B"), "drafts.update"),
    ("create_draft", lambda c: c.create_draft("T1", "B"), "drafts.create"),
]


@pytest.mark.parametrize("name,call,key", WRITES, ids=[w[0] for w in WRITES])
def test_writes_are_never_retried_even_when_retries_are_configured(name, call, key):
    svc = FlakyService({key: [TimeoutError("t")] * 9})
    client, sleeps = client_for(svc, retries=5)
    with pytest.raises(net.NetworkError, match="Can't reach Gmail"):
        call(client)
    assert svc.calls[key] == 1 and sleeps == []                        # exactly one attempt, no backoff, no retry


def test_a_send_through_the_gmail_client_is_never_retried():
    svc = FlakyService({"drafts.send": [TimeoutError("t")] * 9})
    client, sleeps = client_for(svc, retries=5)
    with pytest.raises(net.NetworkError):
        client.svc.users().drafts().send(userId="me", body={"id": "d1"}).execute()
    assert svc.calls["drafts.send"] == 1 and sleeps == []
    # ...and a successful send is executed exactly once too
    ok = FlakyService()
    assert client_for(ok)[0].svc.users().drafts().send(userId="me", body={"id": "d1"}).execute() == {"id": "msg1"}
    assert ok.calls["drafts.send"] == 1


def test_unknown_methods_are_treated_as_writes_and_not_retried():
    class Svc(FlakyService):
        def modify(self, **kw): return self._request("modify")
    RESULTS["messages.modify"] = {}
    try:
        svc = Svc({"messages.modify": [TimeoutError()] * 4})
        client, _ = client_for(svc, retries=3)
        with pytest.raises(net.NetworkError):
            client.svc.users().messages().modify(userId="me").execute()
        assert svc.calls["messages.modify"] == 1
    finally:
        RESULTS.pop("messages.modify")


# ===== transport level: httplib2 must not re-send a POST ===================================================================
def drop_server():
    """Reads the whole request, then closes the connection WITHOUT answering (a dropped connection)."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    hits = []

    def loop():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            conn.settimeout(2)
            data = b""
            try:
                while b"\r\n\r\n" not in data:
                    data += conn.recv(4096)
                head, _, rest = data.partition(b"\r\n\r\n")
                cl = [ln for ln in head.split(b"\r\n") if ln.lower().startswith(b"content-length")]
                n = int(cl[0].split(b":")[1]) if cl else 0
                while len(rest) < n:
                    rest += conn.recv(4096)
                hits.append(head.split(b" ")[0].decode())
            except OSError:
                pass
            conn.close()
    threading.Thread(target=loop, daemon=True).start()
    return srv, srv.getsockname()[1], hits


def test_plain_httplib2_resends_a_post_after_a_dropped_connection_which_is_why_we_do_not_use_it():
    """Documents the hazard: the server got the POST twice, whatever httplib2.RETRIES says."""
    for retries in (2, 1):
        httplib2.RETRIES = retries
        srv, port, hits = drop_server()
        with pytest.raises(Exception):
            httplib2.Http(timeout=3, proxy_info=None).request(f"http://127.0.0.1:{port}/send", "POST", body="x")
        time.sleep(0.3)
        srv.close()
        assert hits == ["POST", "POST"], (retries, hits)


def test_noresendhttp_sends_a_post_exactly_once_and_reports_an_unknown_outcome():
    net.setup()
    srv, port, hits = drop_server()
    with pytest.raises(net.ResendBlockedError) as ei:
        net.NoResendHttp(timeout=3, proxy_info=None).request(f"http://127.0.0.1:{port}/send", "POST", body="x")
    time.sleep(0.3)
    srv.close()
    assert hits == ["POST"]                                            # delivered once, NEVER twice
    assert net.is_network_error(ei.value) and "outcome unknown" in str(ei.value)


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
def test_other_non_idempotent_methods_are_also_sent_once(method):
    srv, port, hits = drop_server()
    with pytest.raises(net.ResendBlockedError):
        net.NoResendHttp(timeout=3, proxy_info=None).request(f"http://127.0.0.1:{port}/x", method, body="x")
    time.sleep(0.3)
    srv.close()
    assert hits == [method]


def test_noresendhttp_still_allows_reads_to_recover_from_a_stale_connection():
    srv, port, hits = drop_server()
    with pytest.raises(Exception):
        net.NoResendHttp(timeout=3, proxy_info=None).request(f"http://127.0.0.1:{port}/x", "GET")
    time.sleep(0.3)
    srv.close()
    assert hits == ["GET", "GET"]                                      # reads keep httplib2's normal behaviour


def test_a_googleapiclient_post_is_delivered_once_through_the_whole_stack():
    """googleapiclient HttpRequest -> our http -> dropped connection: the server sees ONE POST."""
    from googleapiclient.http import HttpRequest
    srv, port, hits = drop_server()
    req = HttpRequest(net.NoResendHttp(timeout=3, proxy_info=None), lambda resp, content: content,
                      f"http://127.0.0.1:{port}/gmail/v1/users/me/drafts/send", method="POST", body="{}",
                      headers={"content-type": "application/json"})
    with pytest.raises(net.ResendBlockedError):
        req.execute()
    time.sleep(0.3)
    srv.close()
    assert hits == ["POST"]


def test_setup_keeps_httplib2_connection_retries_to_a_single_attempt():
    httplib2.RETRIES = 2
    net.setup(force_ipv4=False)
    assert httplib2.RETRIES == 1


# ===== the sender: a network failure during send is FAILED, outcome unknown, never retried ===============================
SEND_ERRORS = [TimeoutError("timed out"), OSError(None, "A connection attempt failed", None, 10060),
               socket.gaierror(11001, "getaddrinfo failed"), ConnectionResetError(), httplib2.ServerNotFoundError("x"),
               net.NetworkError(), net.ResendBlockedError("dropped")]


@pytest.mark.parametrize("exc", SEND_ERRORS, ids=lambda e: type(e).__name__)
def test_network_error_during_send_is_failed_with_clear_message_and_not_retried(tmp_path, monkeypatch, exc):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)
    g.send_error = exc
    aid = approve(store, draft)
    assert sender.execute(aid) == "failed"
    err = status(store, aid)["error"]
    assert "outcome unknown, check the Sent folder" in err and "Can't reach Gmail" in err
    assert "not retried" in err
    g.send_error = None                                                # even if the network recovers
    assert sender.execute(aid) is None and len(g.send_calls) == 1


def test_a_non_network_send_error_is_reported_as_it_is(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)
    g.send_error = ValueError("weird")
    aid = approve(store, draft)
    assert sender.execute(aid) == "failed"
    assert "ValueError: weird" in status(store, aid)["error"] and "Cannot reach" not in status(store, aid)["error"]


def test_network_error_while_verifying_the_draft_blocks_the_send_clearly(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)
    aid = approve(store, draft)

    def down(draft_id):
        raise net.NetworkError()
    g.get_draft = down
    assert sender.execute(aid) == "blocked" and g.send_calls == []
    assert "Can't reach Gmail" in status(store, aid)["error"] and "nothing was sent" in status(store, aid)["error"]


# ===== what the UI shows ====================================================================================================
MSG = "Can't reach Gmail. Run `agentco net-check`."


class NetDownGmail(FakeGmail):
    def get_thread(self, tid):
        raise TimeoutError("timed out")

    def get_draft(self, draft_id):
        raise OSError(None, "A connection attempt failed", None, 10060)

    def create_standalone_draft(self, to, subject, body):
        raise net.NetworkError()


def test_ui_shows_the_clear_message_for_network_failures(tmp_path):
    g = NetDownGmail()
    client, sec, store = make_client(tmp_path, gmail=g)
    seed(store, "aa000001", "Quote?", action_type="reply")
    seed_draft(store, FakeGmail(), "aa000001", to="bob@x.com")
    store.set_fact("email", "email:thread:aa000001:draft", {"draft_id": "d1"}, source="test")
    thread = client.get("/thread/aa000001").text
    assert MSG.replace("'", "&#39;") in thread and "TimeoutError" not in thread                       # message, not a raw WinError
    replies = client.get("/replies").text
    assert "Can&#39;t reach Gmail" in replies and "WinError" not in replies and "10060" not in replies


def test_check_mail_and_compose_report_network_failures_clearly(tmp_path):
    async def checker(store, gmail, limit):
        raise TimeoutError("timed out")

    async def composer(topic, description):
        return {"subject": "S", "body": "B"}

    client, sec, store = make_client(tmp_path, gmail=NetDownGmail(), checker=checker, composer=composer)
    client.post("/check-mail", data={"csrf": sec.csrf_token()}, headers={"HX-Request": "true"})
    html = ""
    for _ in range(40):
        html = client.get("/check-mail/status").text
        if "Check failed" in html:
            break
        time.sleep(0.1)
    shown = MSG.replace("'", "&#39;")
    assert "Check failed" in html and f'title="{shown}"' in html and f"Check failed: {shown}" in html   # the cause is visible
    r = client.post("/compose", data={"csrf": sec.csrf_token(), "to": "a@b.co", "topic": "t", "description": "d"})
    assert r.status_code == 200 and "Can&#39;t reach Gmail" in r.text and "Nothing was sent" in r.text


# ===== the one-line verifier ===============================================================================================
def test_diagnose_reports_the_resolver_and_succeeds_against_a_local_server(monkeypatch, web_port):
    monkeypatch.setattr(socket, "getaddrinfo", FakeResolver())
    net.setup(force_ipv4=True)
    ok, lines = net.diagnose(host="gmail.googleapis.com", port=web_port,
                             url=f"http://www.googleapis.com:{web_port}/discovery", timeout=5)
    text = "\n".join(lines)
    assert ok and "force IPv4 for Google hosts: ON" in text and "RESULT: OK" in text
    assert "as the system resolver returns it: IPv6 2001:db8::1, IPv4 127.0.0.1" in text
    assert "as this app resolves it:        IPv4 127.0.0.1" in text and "-> 200" in text


def test_diagnose_reports_a_failure_with_the_clear_message(monkeypatch):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    dead = s.getsockname()[1]
    s.close()                                                          # nothing listens here: connection refused
    monkeypatch.setattr(socket, "getaddrinfo", FakeResolver())
    net.setup(force_ipv4=True)
    ok, lines = net.diagnose(host="gmail.googleapis.com", port=dead, url=f"http://www.googleapis.com:{dead}/x", timeout=3)
    assert not ok and lines[-1] == "RESULT: " + MSG and any("FAILED" in ln for ln in lines)


def test_net_check_command_exit_codes_and_output(monkeypatch, capsys):
    from agentco import cli
    monkeypatch.setattr(net, "diagnose", lambda: (True, ["line one", "RESULT: OK, Google is reachable."]))
    assert cli.main(["net-check"]) == 0 and "RESULT: OK" in capsys.readouterr().out
    monkeypatch.setattr(net, "diagnose", lambda: (False, ["RESULT: " + MSG]))
    assert cli.main(["net-check"]) == 1 and MSG in capsys.readouterr().out
