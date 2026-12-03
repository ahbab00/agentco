"""Send status polling (BUG 1), the Sent tab (GAP 2), the all-drafts tab (GAP 3), sent banner (GAP 4).
Fake Gmail only: nothing here talks to Gmail or sends email."""
import json
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import agentco
from agentco import approvals, versions
from agentco.drafts import DraftSnapshot, compute_hash
from agentco.memory import Memory
from agentco.ui.app import create_app
from tests.test_compose import compose_env, make_one
from tests.ui_helpers import INJECT, FakeGmail, make_client, make_thread, seed, seed_draft

ROOT = Path(agentco.__file__).parent.parent
TID = "aa000001"
POLL_RE = re.compile(r'hx-get="([^"]+)"\s+hx-trigger="every 1s"[^>]*data-poll="(\w+)"\s+data-max="(\d+)"')
META = {"to": "bob@x.com", "cc": "", "bcc": "", "subject": "Re: Quote?", "body": "Hi Bob,\nHere you go.", "kind": "reply"}


def csrf(sec):
    return {"csrf": sec.csrf_token()}


def wait_for(fn, tries=80):
    for _ in range(tries):
        out = fn()
        if out:
            return out
        time.sleep(0.1)
    return fn()


def reply_env(tmp_path, monkeypatch=None, *, sending=False, send_delay=60, gmail_send_delay=0.0):
    if monkeypatch is not None:
        (monkeypatch.setenv if sending else monkeypatch.delenv)(*(("AGENTCO_ENABLE_SEND", "1") if sending else ("AGENTCO_ENABLE_SEND",)),
                                                                  **({} if sending else {"raising": False}))
    g = FakeGmail({TID: make_thread(TID, "Quote?", "Please send the quote", "Bob Lee <bob@x.com>")})
    g.send_delay = gmail_send_delay
    client, sec, store = make_client(tmp_path, gmail=g, send_delay=send_delay)
    seed(store, TID, "Quote?", "Bob Lee <bob@x.com>", action_type="reply", summary="Wants a quote")
    draft = seed_draft(store, g, TID, to="bob@x.com", subject="Re: Quote?", body="Hi Bob,\nHere you go.")
    return client, sec, store, g, draft


def put_approval(store, tid, status, *, delay=60, error=None, msg=None, meta=None, action="send_draft",
                 draft_id="d1", created_ago=0):
    """Insert an approval row directly in a given state (what the database would hold)."""
    now = datetime.now(timezone.utc) - timedelta(seconds=created_ago)
    terminal = status not in ("pending", "sending")
    store.conn.execute("DELETE FROM approvals")
    cur = store.conn.execute(
        "INSERT INTO approvals(agent,action,payload_json,status,created_at,resolved_at,thread_id,draft_id,"
        "content_hash,execute_at,sent_message_id,error,confirmed_json) VALUES ('user',?,?,?,?,?,?,?,?,?,?,?,'[]')",
        (action, json.dumps(meta or META), status, now.isoformat(timespec="milliseconds"),
         now.isoformat(timespec="milliseconds") if terminal else None, tid, draft_id, "h" * 64,
         (now + timedelta(seconds=delay)).isoformat(timespec="milliseconds"), msg, error))
    store.conn.commit()
    return cur.lastrowid


def polls(html):
    m = POLL_RE.search(html)
    return {"url": m.group(1), "kind": m.group(2), "max": int(m.group(3))} if m else None


def pages_for(client, aid, tid="aa000001"):
    """The three places a send status can be shown, fetched the way htmx would."""
    return {"card": client.get(f"/send/{aid}/status?view=card").text,
            "panel": client.get(f"/send/{aid}/status?view=panel").text,
            "card-direct": client.get(f"/thread/{tid}/card").text,
            "thread-page": client.get(f"/thread/{tid}").text}


# ===== BUG 1: polling must stop in every terminal state, and must NOT stop while sending =====================
@pytest.mark.parametrize("state", ["pending", "sending"])
def test_polling_continues_while_a_send_is_in_flight_including_sending(tmp_path, state):
    """Regression: the card used to stop polling at 'sending' and spin forever."""
    client, sec, store, g, d = reply_env(tmp_path, send_delay=60)
    aid = put_approval(store, TID, state)
    for name, html in pages_for(client, aid).items():
        if name == "thread-page":
            html = html.split('id="draft-panel"')[1]
        p = polls(html)
        assert p and p["url"].startswith(f"/send/{aid}/status?view=") and p["kind"] == "send", (state, name)
        assert p["max"] == 60 + 120                                  # a maximum polling time is built in
    assert "Sending&hellip;" in client.get(f"/send/{aid}/status?view=card").text or state == "pending"


@pytest.mark.parametrize("status,needle", [
    ("sent", "<strong>Sent</strong> to bob@x.com"),
    ("dryrun", "Dry run, nothing was sent."),
    ("failed", "<strong>Failed:</strong> outcome unknown, check your Sent folder."),
    ("blocked", "<strong>Blocked:</strong> hash mismatch"),
    ("cancelled", "Send cancelled"),
    ("rejected", "You rejected this draft."),
])
def test_polling_stops_in_every_terminal_state_and_a_clear_result_is_shown(tmp_path, status, needle):
    client, sec, store, g, d = reply_env(tmp_path)
    aid = put_approval(store, TID, status, error="hash mismatch: changed" if status == "blocked" else
                       ("outcome unknown, check the Sent folder (ConnectionError)" if status == "failed" else None),
                       msg="msg-77" if status == "sent" else None)
    for name, html in pages_for(client, aid).items():
        assert "hx-trigger=\"every" not in html, (status, name)       # no polling at all
        assert "Sending&hellip;" not in html and 'class="spinner"' not in html, (status, name)
        assert needle in html, (status, name)


def test_sent_result_has_time_message_id_and_link(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path)
    aid = put_approval(store, TID, "sent", msg="msg-77")
    store.conn.execute("UPDATE approvals SET payload_json=? WHERE id=?",
                       (json.dumps({**META, "sent_check": "confirmed in Sent folder"}), aid))
    store.conn.commit()
    html = client.get(f"/send/{aid}/status?view=card").text
    assert 'class="state state-sent"' in html and "Gmail message msg-77" in html and "confirmed in Sent folder" in html
    assert re.search(r"&middot; \w{3} \d{1,2} \w{3} \d{1,2}:\d{2}", html)         # a readable time
    assert 'href="/sent"' in html and "Find it in the" in html
    assert "Not needed" not in html and "Save edits" not in html and "<textarea" not in html   # nothing left to act on


def test_failed_and_blocked_are_visibly_red_and_dryrun_grey(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path)
    css = (ROOT / "agentco" / "ui" / "static" / "app.css").read_text("utf-8")
    assert ".state-sent { background:#d1fadf" in css                                # green
    assert ".state-failed, .state-blocked { background:#fee4e2" in css              # red
    assert ".state-dryrun, .state-cancelled, .state-rejected { background:#eceef2" in css   # grey
    for st, cls in (("sent", "state-sent"), ("dryrun", "state-dryrun"), ("failed", "state-failed"), ("blocked", "state-blocked")):
        aid = put_approval(store, TID, st, error="x")
        assert f'class="state {cls}"' in client.get(f"/send/{aid}/status?view=panel").text


def test_status_route_basics(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path)
    aid = put_approval(store, TID, "pending")
    assert client.get("/send/9999/status").status_code == 404
    anon, _, _ = make_client(tmp_path / "anon", login=False)
    assert anon.get(f"/send/{aid}/status").status_code == 403
    assert 'id="draft-panel"' in client.get(f"/send/{aid}/status").text                  # default view: the thread panel
    assert f'id="card-{TID}"' in client.get(f"/send/{aid}/status?view=card").text
    assert "<html" not in client.get(f"/send/{aid}/status?view=card").text


def test_compose_preview_polls_and_shows_results_like_the_reply_card(tmp_path):
    client, sec, store, g, calls, tid = make_one(tmp_path, send_delay=60)
    aid = put_approval(store, tid, "sending", action="send_compose", draft_id=next(iter(g.drafts)))
    html = client.get(f"/send/{aid}/status?view=card").text
    assert "Regenerating" not in html and polls(html)["url"] == f"/send/{aid}/status?view=card"
    for status, needle in (("sent", "<strong>Sent</strong> to bob@x.com"), ("dryrun", "Dry run, nothing was sent."),
                           ("failed", "<strong>Failed:</strong>"), ("blocked", "<strong>Blocked:</strong>"),
                           ("cancelled", "Send cancelled")):
        aid = put_approval(store, tid, status, action="send_compose", error="why", msg="m1", draft_id="x")
        html = client.get(f"/send/{aid}/status?view=card").text
        assert needle in html and 'hx-trigger="every' not in html, status


# ===== end to end with a SLOW send: pending -> sending -> sent ==================================================
def test_slow_send_card_keeps_polling_through_sending_and_ends_on_sent(tmp_path, monkeypatch):
    client, sec, store, g, d = reply_env(tmp_path, monkeypatch, sending=True, send_delay=0.3, gmail_send_delay=1.2)
    client.get("/replies")
    h = re.search(r'name="shown_hash" value="([0-9a-f]{64})"', client.get(f"/thread/{TID}/review").text).group(1)
    assert "n=approved" in client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": h}).headers["location"]
    aid = approvals.latest_for_thread(store, TID)["id"]
    seen = []
    html = ""
    for _ in range(80):                                   # exactly what the browser does: follow the poll URL
        html = client.get(f"/send/{aid}/status?view=card").text
        p = polls(html)
        seen.append(("sending" if "Sending&hellip;" in html else "countdown" if "Undo" in html else "done", bool(p)))
        if not p:
            break
        time.sleep(0.1)
    assert ("sending", True) in seen                      # the old bug: no poll here, spinner forever
    assert seen[-1] == ("done", False)                     # and it ends by itself
    assert "<strong>Sent</strong> to bob@x.com" in html and "Gmail message sent-1" in html
    assert len(g.send_calls) == 1


def test_after_a_send_the_reply_card_leaves_the_replies_tab(tmp_path, monkeypatch):
    client, sec, store, g, d = reply_env(tmp_path, monkeypatch, sending=True, send_delay=0.2)
    assert f'id="card-{TID}"' in client.get("/replies").text and 'class="badge"' in client.get("/replies").text
    h = re.search(r'name="shown_hash" value="([0-9a-f]{64})"', client.get(f"/thread/{TID}/review").text).group(1)
    client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": h})
    assert wait_for(lambda: approvals.latest_for_thread(store, TID)["status"] == "sent")
    page = client.get("/replies").text
    assert f'id="card-{TID}"' not in page and 'class="badge"' not in page and "0 replies waiting" in page
    assert store.list_tasks(owner="email")[0]["status"] == "done"


# ===== reload mid-countdown, server restart, lost timer ===========================================================
def test_reload_mid_countdown_renders_the_remaining_time_from_the_database(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path, send_delay=60)
    aid = put_approval(store, TID, "pending", delay=20)                    # 20 seconds left, from the DB
    seen = []
    for _ in range(2):                                                      # two independent page loads
        fresh = TestClientFor(client.app)
        html = fresh.get("/replies").text
        m = re.search(r"Dry run in (\d+)s", html)
        assert m and 17 <= int(m.group(1)) <= 20, html[-400:]
        assert polls(html) and f"/send/{aid}/status?view=card" in html and "Undo" in html
        seen.append(int(m.group(1)))
    thread = client.get(f"/thread/{TID}").text
    assert re.search(r"Dry run in (\d+)s", thread) and "Undo" in thread


def TestClientFor(app):
    from fastapi.testclient import TestClient
    from tests.ui_helpers import BASE
    c = TestClient(app, base_url=BASE, follow_redirects=False)
    sec = app.state.security
    c.cookies.set("agentco_session", sec.session_secret, domain="127.0.0.1")
    return c


def test_restart_during_countdown_shows_cancelled_and_never_polls(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path, send_delay=60)
    aid = put_approval(store, TID, "pending", delay=30)
    app2 = create_app(db_path=tmp_path / "t.db", gmail_factory=lambda: g, send_delay=60)       # the server restarts
    assert approvals.get(store, aid)["status"] == "cancelled"
    fresh = TestClientFor(app2)
    html = fresh.get("/replies").text
    assert "Send cancelled (server restarted before send)" in html and 'hx-trigger="every' not in html
    assert "Sending&hellip;" not in html


def test_restart_while_sending_shows_failed_outcome_unknown_and_never_polls(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path, send_delay=60)
    aid = put_approval(store, TID, "sending")
    app2 = create_app(db_path=tmp_path / "t.db", gmail_factory=lambda: g, send_delay=60)
    fresh = TestClientFor(app2)
    html = fresh.get("/replies").text
    assert "<strong>Failed:</strong> outcome unknown, check your Sent folder." in html and 'hx-trigger="every' not in html
    assert "not retried" in html


def test_pending_whose_timer_was_lost_still_renders_and_has_a_poll_limit(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path, send_delay=45)
    aid = put_approval(store, TID, "pending", delay=-30)                  # countdown long over, nobody fired it
    html = client.get("/replies").text
    assert "in 0s" in html and polls(html)["max"] == 45 + 120             # bounded: the page will stop and say so


# ===== the polling fallback script (real JS, run with node) ====================================================================
def test_every_polling_element_is_marked_for_the_fallback_script(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path)
    aid = put_approval(store, TID, "pending")
    html = client.get("/replies").text
    assert re.search(r'<article class="rcard[^"]*" id="card-\w+"\s+hx-get="[^"]+" hx-trigger="every 1s" hx-swap="outerHTML" data-poll="send" data-max="\d+">', html)
    assert '<script src="/static/app.js" defer></script>' in html and '"timeout": 10000' in html
    assert client.get("/static/app.js").status_code == 200
    anon, _, _ = make_client(tmp_path / "anon", login=False)
    assert anon.get("/static/app.js").status_code == 403
    assert "eval(" not in (ROOT / "agentco/ui/static/app.js").read_text("utf-8")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_polling_fallback_script_behaviour_in_real_javascript():
    out = subprocess.run(["node", str(ROOT / "tests" / "js_harness.js"), str(ROOT / "agentco/ui/static/app.js")],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    r = json.loads(out.stdout)
    for name in ("htmx:responseError", "htmx:sendError", "htmx:timeout"):      # a failed poll never spins forever
        x = r[name]
        assert x["replaced"] and x["role"] == "alert" and x["id"].startswith("card-a-")
        assert "Status unknown." in x["text"] and "Reload" in x["text"] and "Sent folder" in x["text"] and x["link"]
        assert "cancelled on restart" in x["text"]
    assert r["first"] == {"prevented": False, "replaced": 0} and r["within"] == {"prevented": False, "replaced": 0}
    assert r["late"]["prevented"] and r["late"]["replaced"] and "Still waiting." in r["late"]["text"]      # max polling time
    assert "Reload to see the real status" in r["late"]["text"] and r["late"]["id"] == "card-b"
    assert r["ignored"] == {"replaced": 0}                                      # non-polling elements untouched
    assert r["restart"] == {"prevented": False}                                  # the clock restarts after a terminal state
    assert "Status unknown." in r["job"] and "Sent folder" not in r["job"]


# ===== GAP 2: the Sent tab ==========================================================================================
def test_approval_stores_a_snapshot_of_subject_recipients_and_body(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path, send_delay=60)
    h = re.search(r'name="shown_hash" value="([0-9a-f]{64})"', client.get(f"/thread/{TID}/review").text).group(1)
    client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": h})
    meta = json.loads(approvals.latest_for_thread(store, TID)["payload_json"])
    assert meta["subject"] == "Re: Quote?" and meta["to"] == "bob@x.com" and meta["body"] == "Hi Bob,\nHere you go."
    assert meta["kind"] == "reply" and "cc" in meta and "bcc" in meta
    client.app.state.ctx.pending.cancel_all()


def test_sent_tab_shows_the_snapshot_after_gmail_consumed_the_draft(tmp_path, monkeypatch):
    client, sec, store, g, d = reply_env(tmp_path, monkeypatch, sending=True, send_delay=0.2)
    client.get("/replies")
    h = re.search(r'name="shown_hash" value="([0-9a-f]{64})"', client.get(f"/thread/{TID}/review").text).group(1)
    client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": h})
    assert wait_for(lambda: approvals.latest_for_thread(store, TID)["status"] == "sent")
    assert g.drafts == {}                                               # Gmail consumed the draft
    page = client.get("/sent").text
    assert "Re: Quote?" in page and "bob@x.com" in page and "Hi Bob,\nHere you go." in page
    assert ">Reply<" in page and "<span class=\"status st-sent\">Sent</span>" in page and "<code>sent-1</code>" in page
    assert "<details>" in page and "View the exact body that was approved" in page
    assert "confirmed in Sent folder" in page
    assert re.search(r"<td class=\"nowrap\">\w{3} \d{1,2} \w{3} \d{1,2}:\d{2}</td>", page)


def test_sent_tab_lists_replies_and_composed_and_only_sent_or_unknown(tmp_path):
    client, sec, store, g, calls, tid = make_one(tmp_path)
    store.conn.execute("DELETE FROM approvals")
    rows = [("sent", "send_draft", {**META, "subject": "Reply one", "kind": "reply"}, "m-1"),
            ("sent", "send_compose", {**META, "subject": "Composed one", "kind": "compose", "to": "dana@clientco.com", "cc": "c@x.com"}, "m-2"),
            ("failed", "send_draft", {**META, "subject": "Unknown outcome"}, None),
            ("dryrun", "send_draft", {**META, "subject": "Dry run one"}, None),
            ("blocked", "send_draft", {**META, "subject": "Blocked one"}, None),
            ("cancelled", "send_draft", {**META, "subject": "Cancelled one"}, None),
            ("rejected", "send_draft", {**META, "subject": "Rejected one"}, None)]
    for st, action, meta, msg in rows:
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        store.conn.execute("INSERT INTO approvals(agent,action,payload_json,status,created_at,resolved_at,thread_id,draft_id,"
                           "content_hash,sent_message_id,error) VALUES ('user',?,?,?,?,?,?,?,?,?,?)",
                           (action, json.dumps(meta), st, now, now, "t" + st, "d", "h" * 64, msg, "boom" if st == "failed" else None))
    store.conn.commit()
    page = client.get("/sent").text
    assert "Reply one" in page and "Composed one" in page and "Unknown outcome" in page
    for hidden in ("Dry run one", "Blocked one", "Cancelled one", "Rejected one"):
        assert hidden not in page
    assert ">Reply<" in page and ">Composed<" in page and "cc c@x.com" in page
    assert "Failed: outcome unknown" in page and "check your Sent folder" in page
    assert page.index("Composed one") < page.index("Reply one")                  # newest first
    assert "Sent <span class=\"note\">(3)</span>" in page


def test_sent_tab_escapes_everything_and_handles_old_rows_without_a_body(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path)
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    for i, meta in enumerate([{"to": INJECT, "cc": INJECT, "bcc": INJECT, "subject": INJECT, "body": INJECT, "kind": "reply"},
                              {"to": "old@x.com", "subject": "Legacy send"}]):
        store.conn.execute("INSERT INTO approvals(agent,action,payload_json,status,created_at,resolved_at,thread_id,draft_id,"
                           "content_hash,sent_message_id,error) VALUES ('user','send_draft',?,'sent',?,?,?,?,?,?,?)",
                           (json.dumps(meta), now, now, f"t{i}", "d", "h" * 64, INJECT if i == 0 else "m2", INJECT if i == 0 else None))
    store.conn.commit()
    resp = client.get("/sent")
    html = resp.text
    assert "<script>alert" not in html and "<img src=x" not in html and "<svg onload" not in html and "<b>bold</b>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert re.findall(r"<script(?![^>]*src=)", html) == [] and "script-src 'self'" in resp.headers["content-security-policy"]
    assert "Legacy send" in html and "(this was sent before snapshots existed)" in html


def test_sent_tab_empty_state_nav_and_session(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path)
    page = client.get("/sent").text
    assert "Nothing has been sent yet." in page and 'class="on">Sent<' in page
    assert page.index(">Drafts<") < page.index(">Sent<") < page.index(">Job alerts<")
    anon, _, _ = make_client(tmp_path / "a", login=False)
    assert anon.get("/sent").status_code == 403


def test_composed_email_is_marked_composed_in_the_sent_tab_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCO_ENABLE_SEND", "1")
    client, sec, store, g, calls, tid = make_one(tmp_path, send_delay=0.2)
    client.get("/replies")
    r = client.get(f"/thread/{tid}/review")
    h = re.search(r'name="shown_hash" value="([0-9a-f]{64})"', r.text).group(1)
    client.post(f"/thread/{tid}/approve", data={**csrf(sec), "shown_hash": h, "typed": ["dana@clientco.com"]})
    assert wait_for(lambda: approvals.latest_for_thread(store, tid)["status"] == "sent")
    page = client.get("/sent").text
    assert ">Composed<" in page and "dana@clientco.com" in page and "Follow-up: ML internship interview" in page
    assert "Thank you for the interview." in page
    card = client.get(f"/send/{approvals.latest_for_thread(store, tid)['id']}/status?view=card").text
    assert "<strong>Sent</strong> to dana@clientco.com" in card and 'hx-trigger="every' not in card


# ===== GAP 3: Drafts tab with ALL drafts =============================================================================
def snap(tid, did, to, subject, body):
    return DraftSnapshot(draft_id=did, thread_id=tid, to=to, cc="", bcc="", subject=subject, body=body)


def test_drafts_tab_lists_reply_and_composed_drafts_with_statuses_and_buttons(tmp_path):
    client, sec, store, g, calls, ctid = make_one(tmp_path, send_delay=60)       # a composed draft
    seed(store, "aa000001", "Reply draft", "Bob <bob@x.com>", action_type="reply", summary="Reply summary")
    seed(store, "aa000002", "Needs input reply", "Amy <amy@x.com>", action_type="reply")
    seed(store, "aa000003", "Pending reply", "Pat <pat@x.com>", action_type="reply")
    seed(store, "aa000004", "Sent reply", "Sue <sue@x.com>", action_type="reply")
    for tid, did in (("aa000001", "d-1"), ("aa000002", "d-2"), ("aa000003", "d-3"), ("aa000004", "d-4")):
        seed_draft(store, g, tid, draft_id=did, to="bob@x.com")
    versions.record(store, snap("aa000001", "d-1", "bob@x.com", "Reply draft", "Hi Bob"), "agent")
    versions.record(store, snap("aa000002", "d-2", "amy@x.com", "Needs input reply", "I am free [YOUR AVAILABILITY]"), "agent")
    store.conn.execute("DELETE FROM approvals")
    put_approval(store, "aa000004", "sent", msg="m4")
    store.conn.execute("DELETE FROM approvals WHERE thread_id='aa000003'")
    store.conn.execute("INSERT INTO approvals(agent,action,payload_json,status,created_at,execute_at,thread_id,draft_id,content_hash,confirmed_json) "
                       "VALUES ('user','send_draft','{}','pending',?,?,?,?,?,'[]')",
                       (datetime.now(timezone.utc).isoformat(), (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat(),
                        "aa000003", "d-3", "h" * 64))
    store.conn.commit()
    page = client.get("/drafts").text
    row = lambda subject: re.search(rf"<tr[^>]*>(?:(?!</tr>).)*{re.escape(subject)}(?:(?!</tr>).)*</tr>", page, re.S).group(0)
    assert ">Composed<" in row("Follow-up: ML internship interview") and "st-draft" in row("Follow-up: ML internship interview")
    assert ">Reply<" in row("Reply draft") and "st-draft" in row("Reply draft")
    assert "st-needs_input" in row("Needs input reply") and "[YOUR AVAILABILITY]" in row("Needs input reply")
    assert "st-pending" in row("Pending reply") and "Pending approval" in row("Pending reply")
    assert "st-sent" in row("Sent reply")
    # buttons: Open / Edit / Discard for live drafts; no Discard while pending or after sending
    r = row("Reply draft")
    assert ">Open<" in r and ">Edit<" in r and ">Discard<" in r
    assert f'href="/thread/aa000001"' in r and 'action="/thread/aa000001/draft/discard"' in r and 'name="next" value="/drafts"' in r
    c = row("Follow-up: ML internship interview")
    assert f'href="/compose/{ctid}"' in c and f'action="/compose/{ctid}/discard"' in c and f'href="/compose/{ctid}#card-{ctid}"' in c
    assert ">Discard<" not in row("Pending reply") and ">Discard<" not in row("Sent reply")
    assert ">Edit<" not in row("Sent reply") and ">Open<" in row("Sent reply")
    assert ">Discard<" in row("Needs input reply")


def test_composed_draft_is_reachable_from_drafts_after_leaving_the_compose_page(tmp_path):
    client, sec, store, g, calls, tid = make_one(tmp_path)
    client.get("/replies")                                              # navigate away
    assert f"/compose/{tid}" not in client.get("/replies").text
    page = client.get("/drafts").text
    assert f'href="/compose/{tid}"' in page and "Follow-up: ML internship interview" in page
    opened = client.get(f"/compose/{tid}")
    assert opened.status_code == 200 and "Save edits" in opened.text and "Discard" in opened.text


def test_discarding_from_the_drafts_tab(tmp_path):
    client, sec, store, g, calls, ctid = make_one(tmp_path)
    seed(store, "aa000001", "Reply draft", "Bob <bob@x.com>", action_type="reply", summary="s")
    seed_draft(store, g, "aa000001", draft_id="d-r1", to="bob@x.com", subject="Re: x", body="Hi")
    r = client.post(f"/compose/{ctid}/discard", data={**csrf(sec), "next": "/drafts"})
    assert r.status_code == 303 and r.headers["location"].startswith("/drafts?n=compose_discarded")
    r = client.post("/thread/aa000001/draft/discard", data={**csrf(sec), "next": "/drafts"})
    assert r.status_code == 303 and r.headers["location"].startswith("/drafts?n=compose_discarded")
    assert ("drafts.delete", "d-r1") in g.api_calls and "d-r1" not in g.drafts and g.send_calls == []
    assert store.get_fact("email:thread:aa000001:draft") is None and store.get_fact("draft:discarded:aa000001")
    page = client.get("/drafts").text
    assert page.count("st-discarded") == 2 and "Discarded" in page
    assert page.count(">Discard<") == 0                                # nothing left to discard
    # a discarded reply thread can be drafted again
    assert "Draft a reply" in client.get("/replies").text and "<textarea" not in client.get("/replies").text
    assert any(x["tool"] == "ui.draft.discard" for x in store.list_audit())


def test_reply_discard_rules(tmp_path):
    client, sec, store, g, calls, ctid = make_one(tmp_path, send_delay=60)
    seed(store, "aa000001", "R", action_type="reply")
    assert client.post("/thread/aa000001/draft/discard", data=csrf(sec)).status_code == 404      # no draft
    seed_draft(store, g, "aa000001", draft_id="d-r1", to="bob@x.com")
    assert "n=bad_request" in client.post(f"/thread/{ctid}/draft/discard", data=csrf(sec)).headers["location"]   # compose: other route
    put_approval(store, "aa000001", "pending", draft_id="d-r1")
    assert "n=pending_exists" in client.post("/thread/aa000001/draft/discard", data=csrf(sec)).headers["location"]
    assert "d-r1" in g.drafts
    assert client.post("/thread/aa000001/draft/discard", data={"csrf": "x"}).status_code == 403


def test_drafts_tab_escapes_html_and_empty_state(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path)
    store.conn.execute("DELETE FROM facts WHERE key LIKE '%:draft'")
    store.conn.commit()
    assert "No drafts yet" in client.get("/drafts").text
    seed(store, "aa000009", INJECT, INJECT, action_type="reply", summary=INJECT)
    seed_draft(store, g, "aa000009", draft_id="d-9", to=INJECT, subject=INJECT, body=INJECT)
    versions.record(store, snap("aa000009", "d-9", INJECT, INJECT, INJECT + " [YOUR NAME]"), "agent")
    resp = client.get("/drafts")
    html = resp.text
    assert "<script>alert" not in html and "<img src=x" not in html and "<svg onload" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html and re.findall(r"<script(?![^>]*src=)", html) == []


# ===== GAP 4: banner after a send =====================================================================================
def test_next_page_after_a_send_shows_a_banner_with_a_link_to_sent_once(tmp_path, monkeypatch):
    client, sec, store, g, d = reply_env(tmp_path, monkeypatch, sending=True, send_delay=0.2)
    assert 'class="sent-banner"' not in client.get("/replies").text          # nothing sent yet
    h = re.search(r'name="shown_hash" value="([0-9a-f]{64})"', client.get(f"/thread/{TID}/review").text).group(1)
    client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": h})
    assert wait_for(lambda: approvals.latest_for_thread(store, TID)["status"] == "sent")
    page = client.get("/")                                                    # the NEXT full page
    assert 'class="sent-banner"' in page.text and "<strong>Sent</strong> to bob@x.com" in page.text
    assert 'href="/sent">View in Sent</a>' in page.text and "Re: Quote?" in page.text
    assert 'class="sent-banner"' not in client.get("/").text                  # shown once


def test_banner_is_not_shown_for_dry_runs_and_counts_several_sends(tmp_path, monkeypatch):
    client, sec, store, g, d = reply_env(tmp_path)
    client.get("/replies")
    put_approval(store, TID, "dryrun")
    assert 'class="sent-banner"' not in client.get("/").text
    store.conn.execute("DELETE FROM approvals")
    for i in range(3):
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        store.conn.execute("INSERT INTO approvals(agent,action,payload_json,status,created_at,resolved_at,thread_id,draft_id,content_hash) "
                           "VALUES ('user','send_draft',?,'sent',?,?,?,?,?)", (json.dumps({**META, "to": f"p{i}@x.com"}), now, now, f"t{i}", "d", "h" * 64))
    store.conn.commit()
    html = client.get("/").text
    assert "Sent</strong> to p2@x.com" in html and "(and 2 more)" in html


def test_old_sends_are_history_not_news_and_the_banner_is_escaped(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path)
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    store.conn.execute("INSERT INTO approvals(agent,action,payload_json,status,created_at,resolved_at,thread_id,draft_id,content_hash) "
                       "VALUES ('user','send_draft',?,'sent',?,?,?,?,?)", (json.dumps(META), now, now, "told", "d", "h" * 64))
    store.conn.commit()
    assert 'class="sent-banner"' not in client.get("/replies").text          # first use: pre-existing sends are baseline
    store.conn.execute("INSERT INTO approvals(agent,action,payload_json,status,created_at,resolved_at,thread_id,draft_id,content_hash) "
                       "VALUES ('user','send_draft',?,'sent',?,?,?,?,?)", (json.dumps({**META, "to": INJECT, "subject": INJECT}), now, now, "tnew", "d", "h" * 64))
    store.conn.commit()
    html = client.get("/").text
    assert 'class="sent-banner"' in html and "<script>alert" not in html and "&lt;script&gt;" in html


def test_status_partials_do_not_consume_the_banner(tmp_path, monkeypatch):
    client, sec, store, g, d = reply_env(tmp_path, monkeypatch, sending=True, send_delay=0.2)
    client.get("/replies")
    h = re.search(r'name="shown_hash" value="([0-9a-f]{64})"', client.get(f"/thread/{TID}/review").text).group(1)
    client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": h})
    aid = approvals.latest_for_thread(store, TID)["id"]
    wait_for(lambda: not polls(client.get(f"/send/{aid}/status?view=card").text))
    assert 'class="sent-banner"' in client.get("/replies").text              # polling did not use it up
