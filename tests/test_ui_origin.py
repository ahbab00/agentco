"""POST protection when browsers send Origin: null / no Origin (Referrer-Policy: no-referrer),
a real Chromium behaviour that used to make every form post fail with 'Cross-origin request blocked'."""
import logging
from html.parser import HTMLParser

import pytest

from tests.ui_helpers import make_client, seed

PORT = 8000
SAME = {"sec-fetch-site": "same-origin"}  # what Chrome/Edge send for a form post from our own page


def setup(tmp_path, **kw):
    client, sec, store = make_client(tmp_path, port=PORT, **kw)
    seed(store, "aa000001", "Finish the assessment")
    task = store.list_tasks(owner="email")[0]["id"]
    return client, sec, store, f"/task/{task}/done", task


def post(client, path, sec, origin="unset", csrf=True, extra=None, host=None):
    headers = dict(SAME)
    if origin != "unset" and origin is not None:
        headers["origin"] = origin
    if host:
        headers["host"] = host
    headers.update(extra or {})
    data = {"next": "/"}
    if csrf:
        data["csrf"] = sec.csrf_token()
    return client.post(path, data=data, headers=headers)


# ---- accepted -------------------------------------------------------------------------------
@pytest.mark.parametrize("origin,host", [
    ("http://127.0.0.1:8000", None),
    ("http://localhost:8000", "localhost:8000"),
    ("http://localhost:8000", None),            # either spelling of our own origin
    ("null", None),                             # Chromium with Referrer-Policy: no-referrer
    (None, None),                               # Origin header missing entirely
])
def test_same_origin_posts_accepted(tmp_path, origin, host):
    client, sec, store, path, task = setup(tmp_path)
    r = post(client, path, sec, origin=origin, host=host)
    assert r.status_code == 303, (origin, r.text[:200])
    assert store.get_task(task)["status"] == "done"      # and it actually did the work


# ---- rejected -------------------------------------------------------------------------------
def test_null_origin_without_csrf_rejected(tmp_path):
    client, sec, store, path, task = setup(tmp_path)
    r = post(client, path, sec, origin="null", csrf=False)
    assert r.status_code == 403 and "csrf check" in r.text and "missing" in r.text
    assert store.get_task(task)["status"] == "open"


def test_missing_token_rejected_whatever_the_origin(tmp_path):
    client, sec, store, path, task = setup(tmp_path)
    for origin in (None, "null", "http://127.0.0.1:8000"):
        assert post(client, path, sec, origin=origin, csrf=False).status_code == 403
    assert client.post(path, data={"csrf": "wrong"}, headers=SAME).status_code == 403
    assert store.get_task(task)["status"] == "open"


@pytest.mark.parametrize("origin", ["http://evil.com", "https://127.0.0.1:8000", "http://127.0.0.1:9999",
                                    "http://localhost.evil.com:8000", "http://127.0.0.1.evil.com:8000",
                                    "file://", "http://[::1]:8000"])
def test_foreign_explicit_origin_rejected_even_with_valid_token(tmp_path, origin):
    client, sec, store, path, task = setup(tmp_path)
    r = post(client, path, sec, origin=origin)
    assert r.status_code == 403 and "origin check" in r.text
    assert store.get_task(task)["status"] == "open"


def test_null_origin_needs_the_session_cookie_too(tmp_path):
    client, sec, store, path, task = setup(tmp_path)
    anon, _, _ = make_client(tmp_path / "anon", port=PORT, login=False)
    r = anon.post(path, data={"csrf": sec.csrf_token()}, headers={**SAME, "origin": "null"})
    assert r.status_code == 403 and "session" in r.text


def test_null_origin_needs_a_localhost_host_on_our_port(tmp_path):
    client, sec, store, path, task = setup(tmp_path)
    assert post(client, path, sec, origin="null", host="evil.com").status_code == 400
    assert post(client, path, sec, origin="null", host="127.0.0.1:9999").status_code == 400   # wrong port
    assert post(client, path, sec, origin=None, host="localhost").status_code == 400          # no port
    assert store.get_task(task)["status"] == "open"


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_browser_reported_non_same_origin_is_rejected(tmp_path, site):
    client, sec, store, path, task = setup(tmp_path)
    r = post(client, path, sec, origin="null", extra={"sec-fetch-site": site})
    assert r.status_code == 403 and "fetch-metadata" in r.text


# ---- referrer policy ---------------------------------------------------------------------------
def test_referrer_policy_is_same_origin_header_and_meta(tmp_path):
    client, _, _, _, _ = setup(tmp_path)
    r = client.get("/")
    assert r.headers["referrer-policy"] == "same-origin"
    assert '<meta name="referrer" content="same-origin">' in r.text and "no-referrer" not in r.text


# ---- rejections are logged, audited and readable ------------------------------------------------
def test_rejection_is_logged_audited_and_explained(tmp_path, caplog):
    client, sec, store, path, task = setup(tmp_path)
    with caplog.at_level(logging.WARNING, logger="agentco.ui.security"):
        r = post(client, path, sec, origin="http://evil.com")
    line = [x for x in caplog.messages if "REJECTED" in x]
    assert line and "origin check" in line[0] and "'http://evil.com'" in line[0] and "127.0.0.1:8000" in line[0]
    assert "\n" not in line[0]                                           # one line
    row = next(x for x in store.list_audit() if x["tool"] == "request_rejected")
    assert row["ok"] == 0 and "evil.com" in row["output_summary"] and "origin" in row["input_json"]
    assert "Request blocked (403)" in r.text and "origin check" in r.text and "http://evil.com" in r.text
    assert "Reload" in client.post(path, data={"csrf": "x"}, headers=SAME).text      # tells you what to do
    assert "request_rejected" in client.get("/audit").text


def test_error_page_escapes_request_controlled_text(tmp_path):
    client, sec, store, path, task = setup(tmp_path)
    evil = "http://<script>alert(1)</script>"
    r = post(client, path, sec, origin=evil)
    assert r.status_code == 403
    assert "<script>alert(1)" not in r.text and "&lt;script&gt;alert(1)" in r.text
    audit = client.get("/audit").text
    assert "<script>alert(1)" not in audit and "&lt;script&gt;" in audit


def test_login_failure_is_readable_and_audited(tmp_path):
    client, sec, store, _, _ = setup(tmp_path)
    anon, _, _ = make_client(tmp_path / "x", port=PORT, login=False)
    r = anon.get("/login?token=wrong")
    assert r.status_code == 403 and "Request blocked" in r.text and "session check" in r.text


# ---- forms: Done is its own form; nothing overflows ----------------------------------------------
class FormCollector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms, self._cur = [], None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self._cur = {"action": a.get("action"), "fields": [], "has_select": False}
            self.forms.append(self._cur)
        elif self._cur is not None and tag in ("input", "select", "button"):
            if a.get("name"):
                self._cur["fields"].append(a["name"])
            if tag == "select":
                self._cur["has_select"] = True

    def handle_endtag(self, tag):
        if tag == "form":
            self._cur = None


def test_done_snooze_not_relevant_are_three_separate_forms(tmp_path):
    client, sec, store, path, task = setup(tmp_path)
    p = FormCollector()
    p.feed(client.get("/").text)
    by_action = {f["action"]: f for f in p.forms}
    done, snooze, notrel = (by_action[f"/task/{task}/{a}"] for a in ("done", "snooze", "not-relevant"))
    assert done["fields"] == ["csrf", "next"] and not done["has_select"]          # Done never carries the select
    assert notrel["fields"] == ["csrf", "next"] and not notrel["has_select"]
    assert snooze["has_select"] and "preset" in snooze["fields"] and "csrf" in snooze["fields"]
    assert len({id(done), id(snooze), id(notrel)}) == 3


def test_layout_css_wraps_actions_on_narrow_widths():
    from pathlib import Path
    import agentco
    css = (Path(agentco.__file__).parent / "ui" / "static" / "app.css").read_text("utf-8")
    assert "@media (max-width: 720px)" in css and ".acts { flex-wrap:wrap; }" in css
    assert "@media (max-width: 1150px)" in css and ".c-acts { justify-self:end; }" in css
