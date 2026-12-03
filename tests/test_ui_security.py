import inspect

import pytest
from fastapi.testclient import TestClient

from agentco.ui import server
from agentco.ui.app import create_app
from agentco.ui.security import Security
from tests.ui_helpers import BASE, make_client


def test_every_path_requires_the_session_cookie(tmp_path):
    client, _, _ = make_client(tmp_path, login=False)
    for path in ["/", "/audit", "/thread/abcdef12", "/static/app.css", "/nope", "/docs", "/openapi.json"]:
        assert client.get(path).status_code == 403, path


def test_login_token_is_single_use_and_must_match(tmp_path):
    client, sec, _ = make_client(tmp_path, login=False)
    token = sec.launch_token
    assert client.get("/login?token=wrong").status_code == 403
    assert client.get("/login").status_code == 403
    r = client.get(f"/login?token={token}")
    assert r.status_code == 303 and "httponly" in r.headers["set-cookie"].lower()
    assert "samesite=strict" in r.headers["set-cookie"].lower()
    assert client.get("/").status_code == 200
    other = TestClient(client.app, base_url=BASE, follow_redirects=False)
    assert other.get(f"/login?token={token}").status_code == 403  # replayed link is dead


def test_secrets_differ_per_launch():
    a, b = Security(), Security()
    assert a.session_secret != b.session_secret and a.launch_token != b.launch_token


@pytest.mark.parametrize("host", ["evil.com", "127.0.0.1.evil.com", "localhost.evil.com:8000",
                                  "192.168.1.5:8000", ""])
def test_bad_host_header_rejected_even_with_valid_cookie(tmp_path, host):
    client, _, _ = make_client(tmp_path)
    assert client.get("/", headers={"host": host}).status_code == 400


@pytest.mark.parametrize("host", ["127.0.0.1:8000", "localhost:8000", "localhost"])
def test_localhost_host_headers_allowed(tmp_path, host):
    client, _, _ = make_client(tmp_path)
    assert client.get("/", headers={"host": host}).status_code == 200


def test_login_also_checks_host_and_keeps_token(tmp_path):
    client, sec, _ = make_client(tmp_path, login=False)
    r = client.get(f"/login?token={sec.launch_token}", headers={"host": "evil.com"})
    assert r.status_code == 400 and sec.launch_token is not None


def test_post_requires_csrf_token(tmp_path):
    client, sec, _ = make_client(tmp_path)
    assert client.post("/anything").status_code == 403
    assert client.post("/anything", data={"csrf": "wrong"}).status_code == 403
    assert client.post("/anything", data={"csrf": sec.csrf_token()}).status_code in (404, 405)
    assert client.post("/anything", headers={"x-csrf-token": sec.csrf_token()}).status_code in (404, 405)


def test_csrf_token_without_cookie_is_useless(tmp_path):
    client, sec, _ = make_client(tmp_path, login=False)
    assert client.post("/anything", data={"csrf": sec.csrf_token()}).status_code == 403


def test_cross_origin_post_blocked_even_with_token(tmp_path):
    client, sec, _ = make_client(tmp_path)
    r = client.post("/anything", data={"csrf": sec.csrf_token()}, headers={"origin": "http://evil.com"})
    assert r.status_code == 403
    r = client.post("/anything", data={"csrf": sec.csrf_token()}, headers={"sec-fetch-site": "cross-site"})
    assert r.status_code == 403


def test_no_cors_headers_and_preflight_not_honoured(tmp_path):
    client, _, _ = make_client(tmp_path)
    r = client.get("/", headers={"origin": "http://evil.com"})
    assert "access-control-allow-origin" not in r.headers
    r = client.options("/", headers={"origin": "http://evil.com",
                                     "access-control-request-method": "POST"})
    assert "access-control-allow-origin" not in r.headers


def test_security_headers_present_everywhere(tmp_path):
    client, _, _ = make_client(tmp_path)
    for resp in (client.get("/"), client.get("/static/app.css"), client.get("/nope")):
        h = resp.headers
        assert "script-src 'self'" in h["content-security-policy"]
        assert "frame-ancestors 'none'" in h["content-security-policy"]
        assert h["x-content-type-options"] == "nosniff" and h["cache-control"] == "no-store"
    unauth, _, _ = make_client(tmp_path, login=False)
    assert unauth.get("/").headers["content-security-policy"]


def test_server_binds_localhost_only():
    assert server.HOST == "127.0.0.1"
    src = inspect.getsource(server)
    assert "0.0.0.0" not in src and "host=HOST" in src


def test_api_docs_disabled(tmp_path):
    app = create_app(db_path=tmp_path / "x.db", security=Security())
    assert app.docs_url is None and app.redoc_url is None and app.openapi_url is None
