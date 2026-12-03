import re
from pathlib import Path

import agentco
from tests.ui_helpers import INJECT, FakeGmail, make_client, make_draft, make_thread, seed

FUTURE, PAST = "2099-01-02T08:56:00", "2001-01-02T08:56:00"


def test_digest_groups_overdue_and_relevance(tmp_path):
    client, _, store = make_client(tmp_path)
    ins = "Internshala <n@internshala.com>"
    rows = [("low", "Alpha sales"), ("high", "Simpli Intern ML"), ("medium", "Beta SDE")]
    for i, (rel, label) in enumerate(rows):
        seed(store, f"aa00000{i}", f"Interview Invite from X{i}", ins, relevance=rel, label=label,
             item_type="internship interview invite", deadline=FUTURE, urgency="high")
    seed(store, "bb000001", "Old assessment", "C <c@x.com>", deadline=PAST, urgency="high")
    html = client.get("/").text
    assert "3 open item(s) in 1 group(s)" in html
    assert "3&times;" in html and "Internshala</strong> &middot; internship interview invite" in html
    assert 'rel rel-high">high</span> Simpli Intern ML' in html
    assert "Overdue" in html and "Old assessment" in html and "tag-overdue" in html
    assert "/thread/aa000001" in html
    assert html.index("Simpli Intern ML") < html.index("Alpha sales")  # high relevance first
    hidden = client.get("/?hide_overdue=1").text
    assert "Old assessment" not in hidden and "1 overdue item(s) hidden" in hidden
    assert "<details open" not in html and "<details open" in client.get("/?expand=1").text


def test_page_and_cli_digest_share_one_view_model(tmp_path):
    from agentco.digest import render_digest
    client, _, store = make_client(tmp_path)
    for i in range(2):
        seed(store, f"cc00000{i}", f"Video assessment {i}", "A <a@x.com>", item_type="video assessment",
             deadline=FUTURE)
    assert "2x A: video assessment" in render_digest(store)
    page = client.get("/").text
    assert "2&times;" in page and "A</strong> &middot; video assessment" in page


def test_thread_page_shows_triage_and_draft(tmp_path):
    g = FakeGmail({"dd000001": make_thread("dd000001", "Quote?", "Please send the quote")})
    client, _, store = make_client(tmp_path, gmail=g)
    seed(store, "dd000001", "Quote?", action_type="reply", summary="Wants a quote", urgency="medium")
    store.set_fact("email", "email:thread:dd000001:draft", {"draft_id": "r-123"})
    g.drafts["r-123"] = make_draft("r-123", "dd000001", to="bob@x.com", body="Sure, here it is")
    html = client.get("/thread/dd000001").text
    assert "Wants a quote" in html and "Please send the quote" in html
    assert "Sure, here it is" in html and 'name="to" value="bob@x.com"' in html  # editor is shown
    assert "Quoted email" in html and 'class="quoted-email"' in html


def test_html_in_email_is_rendered_inert(tmp_path):
    tid = "ee000001"
    g = FakeGmail({tid: make_thread(tid, subject=INJECT, body=INJECT, sender=INJECT)})
    client, _, store = make_client(tmp_path, gmail=g)
    seed(store, tid, INJECT, sender=INJECT, summary=INJECT, label=INJECT, item_type=INJECT,
         deadline=FUTURE, reason=INJECT)
    seed(store, "ee000002", INJECT, sender=INJECT, label=INJECT, item_type=INJECT, deadline=PAST)
    for path in (f"/thread/{tid}", "/", "/?expand=1"):
        resp = client.get(path)
        html = resp.text
        assert "<script>alert(1)" not in html, path
        assert "<img src=x" not in html and "<svg onload" not in html and "<b>bold</b>" not in html, path
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html, path
        assert "script-src 'self'" in resp.headers["content-security-policy"]  # backstop
    page = client.get(f"/thread/{tid}").text
    assert re.findall(r"<script(?![^>]*src=)", page) == []          # no inline scripts, ever
    assert re.findall(r'<script[^>]*src="([^"]+)"', page) == ["/static/htmx.min.js", "/static/app.js"]  # vendored htmx + our own polling-fallback script


def test_audit_page_escapes_and_lists(tmp_path):
    client, _, store = make_client(tmp_path)
    store.audit("email", "gmail_read_thread", {"thread_id": "1"}, INJECT)
    html = client.get("/audit").text
    assert "gmail_read_thread" in html and "<script>alert(1)" not in html
    assert "&lt;script&gt;" in html


def test_gmail_error_shown_escaped_not_crashing(tmp_path):
    client, _, store = make_client(tmp_path, gmail=FakeGmail(error="<b>boom</b>"))
    seed(store, "ff000001", "Subj")
    r = client.get("/thread/ff000001")
    assert r.status_code == 200 and "&lt;b&gt;boom&lt;/b&gt;" in r.text and "<b>boom</b>" not in r.text


def test_thread_id_validated(tmp_path):
    client, _, _ = make_client(tmp_path)
    assert client.get("/thread/..%2F..%2Fetc").status_code == 404
    assert client.get("/thread/<script>").status_code == 404


def test_templates_never_disable_escaping():
    root = Path(agentco.__file__).parent / "ui"
    for p in (root / "templates").glob("*.html"):
        txt = p.read_text("utf-8")
        for bad in ("|safe", "| safe", "autoescape false", "autoescape off", "{% autoescape"):
            assert bad not in txt, f"{p.name}: {bad}"
        scripts = re.findall(r"<script[^>]*>", txt.lower())
        assert all(('src="/static/htmx.min.js"' in x or 'src="/static/app.js"' in x) for x in scripts), (p.name, scripts)  # no inline JS
        assert "onclick=" not in txt.lower() and "javascript:" not in txt.lower(), p.name
    for p in root.glob("*.py"):
        txt = p.read_text("utf-8")
        assert "Markup(" not in txt and "HTMLResponse(" not in txt, p.name
