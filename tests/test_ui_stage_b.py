import asyncio
import json
import re
import time

from agentco import approvals
from agentco.drafts import compute_hash
from agentco.memory import Memory
from agentco.ui.app import create_app
from tests.ui_helpers import (BASE, FakeGmail, make_client, make_thread, seed, seed_draft)

TID = "aa000001"


def setup(tmp_path, **app_kw):
    g = FakeGmail({TID: make_thread(TID, "Quote?", "Please send the quote")})
    client, sec, store = make_client(tmp_path, gmail=g, **app_kw)
    seed(store, TID, "Quote?", action_type="reply", summary="Wants a quote")
    draft = seed_draft(store, g, TID, to="bob@x.com", body="Sure, attached.")
    return client, sec, store, g, draft


def csrf(sec):
    return {"csrf": sec.csrf_token()}


def current_hash(draft):
    return compute_hash(draft["thread_id"], draft["to"], draft["cc"], draft["bcc"], draft["subject"], draft["body"])


# ---- draft editor ------------------------------------------------------------------------
def test_save_draft_updates_gmail_and_redirects(tmp_path):
    client, sec, store, g, draft = setup(tmp_path)
    r = client.post(f"/thread/{TID}/draft/save", data={**csrf(sec), "to": "alice@x.com", "cc": "c@x.com",
                                                         "subject": "Re: Quote?", "body": "New text"})
    assert r.status_code == 303 and "n=saved" in r.headers["location"]
    assert g.updates == [("d1", "alice@x.com", "c@x.com", "Re: Quote?", "New text")]
    assert "New text" in client.get(f"/thread/{TID}").text


def test_save_draft_rejects_bad_addresses_and_missing_draft(tmp_path):
    client, sec, store, g, draft = setup(tmp_path)
    bad = {**csrf(sec), "to": "not an address", "cc": "", "subject": "s", "body": "b"}
    assert "n=save_failed" in client.post(f"/thread/{TID}/draft/save", data=bad).headers["location"]
    assert g.updates == []
    # only threads WITH a draft are editable
    seed(store, "bb000002", "Other")
    r = client.post("/thread/bb000002/draft/save", data={**csrf(sec), "to": "a@x.com", "body": "b"})
    assert r.status_code == 404


def test_save_blocked_for_draft_that_belongs_to_another_thread(tmp_path):
    client, sec, store, g, draft = setup(tmp_path)
    draft["thread_id"] = "zz999999"
    r = client.post(f"/thread/{TID}/draft/save", data={**csrf(sec), "to": "a@x.com", "body": "b"})
    assert "n=wrong_thread" in r.headers["location"] and g.updates == []


def test_save_locked_while_a_send_is_pending(tmp_path):
    client, sec, store, g, draft = setup(tmp_path, send_delay=60)
    client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": current_hash(draft)})
    r = client.post(f"/thread/{TID}/draft/save", data={**csrf(sec), "to": "a@x.com", "body": "sneaky edit"})
    assert "n=save_locked" in r.headers["location"] and g.updates == []


# ---- approve / undo / reject ---------------------------------------------------------------
def test_approve_stores_hash_of_current_gmail_draft(tmp_path):
    client, sec, store, g, draft = setup(tmp_path, send_delay=60)
    r = client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": current_hash(draft)})
    assert r.status_code == 303 and "n=approved" in r.headers["location"]
    a = approvals.latest_for_thread(store, TID)
    assert a["status"] == "pending" and a["content_hash"] == current_hash(draft) and a["draft_id"] == "d1"
    assert json.loads(a["payload_json"])["to"] == "bob@x.com"
    page = client.get(f"/thread/{TID}").text
    assert "Dry run in" in page and "Undo" in page          # visible countdown + Undo (sending is off)
    assert 'hx-trigger="every 1s"' in page                  # panel polls while pending


def test_approve_refused_if_draft_changed_since_page_load(tmp_path):
    client, sec, store, g, draft = setup(tmp_path, send_delay=60)
    shown = current_hash(draft)
    draft["body"] = "Edited in Gmail after the page loaded"
    r = client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": shown})
    assert "n=draft_changed" in r.headers["location"]
    assert approvals.latest_for_thread(store, TID) is None
    # approving the hash of what is NOW in Gmail works, and that is what gets stored
    client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": current_hash(draft)})
    assert approvals.latest_for_thread(store, TID)["content_hash"] == current_hash(draft)


def test_approve_requires_a_recipient_and_a_matching_thread(tmp_path):
    client, sec, store, g, draft = setup(tmp_path, send_delay=60)
    draft["to"] = ""
    r = client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": current_hash(draft)})
    assert "n=no_recipient" in r.headers["location"]
    draft["to"], draft["thread_id"] = "bob@x.com", "zz999999"
    r = client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": current_hash(draft)})
    assert "n=wrong_thread" in r.headers["location"]
    assert approvals.latest_for_thread(store, TID) is None


def test_only_one_pending_send_at_a_time(tmp_path):
    client, sec, store, g, draft = setup(tmp_path, send_delay=60)
    other = "cc000003"
    g.threads[other] = make_thread(other)
    seed(store, other, "Other", action_type="reply")
    d2 = seed_draft(store, g, other, draft_id="d2", to="z@x.com")
    client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": current_hash(draft)})
    r = client.post(f"/thread/{other}/approve", data={**csrf(sec), "shown_hash": current_hash(d2)})
    assert "n=pending_exists" in r.headers["location"]
    n = store.conn.execute("SELECT count(*) FROM approvals WHERE status='pending'").fetchone()[0]
    assert n == 1


def test_undo_cancels_and_it_never_executes(tmp_path):
    client, sec, store, g, draft = setup(tmp_path, send_delay=0.4)
    client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": current_hash(draft)})
    aid = approvals.latest_for_thread(store, TID)["id"]
    r = client.post(f"/send/{aid}/undo", data=csrf(sec))
    assert r.status_code == 303 and "n=undone" in r.headers["location"]
    time.sleep(0.9)                                  # past the original execute time
    assert approvals.get(store, aid)["status"] == "cancelled"
    assert not any(x["tool"] == "would_send" for x in store.list_audit())
    assert "Send cancelled" in client.get(f"/thread/{TID}").text


def test_countdown_elapses_into_a_recorded_dry_run(tmp_path):
    client, sec, store, g, draft = setup(tmp_path, send_delay=0.3)
    client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": current_hash(draft)})
    aid = approvals.latest_for_thread(store, TID)["id"]
    for _ in range(40):
        if approvals.get(store, aid)["status"] == "dryrun":
            break
        time.sleep(0.1)
    assert approvals.get(store, aid)["status"] == "dryrun"
    page = client.get(f"/thread/{TID}").text
    assert "Dry run, nothing was sent" in page
    assert g.updates == []   # and the fake Gmail has no send method at all


def test_restart_cancels_pending_send_and_never_executes_it(tmp_path):
    client, sec, store, g, draft = setup(tmp_path, send_delay=60)
    client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": current_hash(draft)})
    aid = approvals.latest_for_thread(store, TID)["id"]
    assert approvals.get(store, aid)["status"] == "pending"
    # "restart": a brand-new app process on the same database
    app2 = create_app(db_path=tmp_path / "t.db", gmail_factory=lambda: g, send_delay=0)
    assert approvals.get(store, aid)["status"] == "cancelled"
    assert "restarted" in approvals.get(store, aid)["error"]
    assert app2.state.ctx.sender.execute(aid) is None
    assert approvals.get(store, aid)["status"] == "cancelled"
    client.app.state.ctx.pending.cancel(aid)


def test_reject_records_and_blocks_nothing_later(tmp_path):
    client, sec, store, g, draft = setup(tmp_path, send_delay=60)
    r = client.post(f"/thread/{TID}/reject", data=csrf(sec))
    assert "n=rejected" in r.headers["location"]
    assert approvals.latest_for_thread(store, TID)["status"] == "rejected"
    assert "You rejected this draft" in client.get(f"/thread/{TID}").text


def test_htmx_requests_get_the_panel_partial_plain_posts_get_redirects(tmp_path):
    client, sec, store, g, draft = setup(tmp_path, send_delay=60)
    r = client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": current_hash(draft)},
                    headers={"HX-Request": "true"})
    assert r.status_code == 200 and 'id="draft-panel"' in r.text and "<html" not in r.text
    assert "Sending in" in r.text


# ---- "Draft a reply" background job ----------------------------------------------------------
def test_draft_a_reply_runs_in_background_with_progress_then_editor(tmp_path):
    g = FakeGmail({TID: make_thread(TID, "Quote?")})
    calls = []

    async def fake_drafter(store, gmail, tid):
        calls.append(tid)
        await asyncio.sleep(0.5)
        store.set_fact("email", f"email:thread:{tid}:draft", {"draft_id": "d9"})
        g.drafts["d9"] = {"id": "d9", "thread_id": tid, "to": "bob@x.com", "cc": "", "bcc": "",
                              "subject": "Re: Quote?", "body": "Agent wrote this"}
        return "d9"

    client, sec, store = make_client(tmp_path, gmail=g, drafter=fake_drafter)
    seed(store, TID, "Quote?", action_type="reply")
    assert "Draft a reply" in client.get(f"/thread/{TID}").text
    r = client.post(f"/thread/{TID}/draft", data=csrf(sec), headers={"HX-Request": "true"})
    assert "Drafting a reply" in r.text and 'hx-trigger="every 1s"' in r.text       # progress state
    client.post(f"/thread/{TID}/draft", data=csrf(sec), headers={"HX-Request": "true"})   # double click
    done = ""
    for _ in range(40):
        done = client.get(f"/thread/{TID}/panel").text
        if "Agent wrote this" in done:
            break
        time.sleep(0.1)
    assert "Agent wrote this" in done and 'name="to" value="bob@x.com"' in done
    assert calls == [TID]                                                           # ran once


def test_draft_job_error_is_shown_escaped(tmp_path):
    g = FakeGmail({TID: make_thread(TID)})

    async def boom(store, gmail, tid):
        raise RuntimeError("<b>agent exploded</b>")

    client, sec, store = make_client(tmp_path, gmail=g, drafter=boom)
    seed(store, TID, "Quote?")
    client.post(f"/thread/{TID}/draft", data=csrf(sec), headers={"HX-Request": "true"})
    html = ""
    for _ in range(30):
        html = client.get(f"/thread/{TID}/panel").text
        if "exploded" in html:
            break
        time.sleep(0.1)
    assert "&lt;b&gt;agent exploded&lt;/b&gt;" in html and "<b>agent exploded</b>" not in html
    assert "Draft a reply" in html   # can retry


# ---- csrf on every POST route ------------------------------------------------------------------
EXPECTED_POSTS = {
    "/thread/{tid}/draft", "/thread/{tid}/draft/save", "/thread/{tid}/approve", "/thread/{tid}/reject",
    "/send/{approval_id}/undo", "/task/{task_id}/done", "/task/{task_id}/snooze",
    "/task/{task_id}/not-relevant", "/task/{task_id}/reopen", "/group/confirm", "/group/done",
    "/thread/{tid}/correct", "/undo/{token}", "/send/disable",
    "/check-mail", "/settings/auto-check", "/thread/{tid}/regenerate",
    "/thread/{tid}/versions/{vid}/restore", "/task/{task_id}/not-needed",
    "/compose", "/compose/{tid}/discard", "/thread/{tid}/draft/discard",
    "/attachments/upload", "/attachments/{lib_id}/delete", "/thread/{tid}/attachments/add",
    "/thread/{tid}/attachments/remove",
    "/jobs/import", "/jobs/{listing_id}/status", "/jobs/{listing_id}/link-thread", "/send/enable",
    "/jobs/duplicates/merge", "/jobs/score", "/jobs/{listing_id}/rescore",
    "/jobs/{listing_id}/description", "/jobs/{listing_id}/package", "/jobs/{listing_id}/apply-email", "/jobs/stale-close",
    "/jobs/{listing_id}/applied",
    "/jobs/{listing_id}/outreach/contacts", "/outreach/contacts/{cid}/dnc", "/outreach/contacts/{cid}/generate",
    "/outreach/messages/{mid}/save", "/outreach/messages/{mid}/email-draft", "/outreach/messages/{mid}/linkedin-sent",
    "/outreach/messages/{mid}/discard", "/outreach/messages/{mid}/replied", "/outreach/messages/{mid}/no-reply",
}


def test_every_post_route_requires_csrf(tmp_path):
    client, sec, store = make_client(tmp_path)
    posts = {r.path for r in client.app.routes if "POST" in (getattr(r, "methods", None) or set())}
    assert posts == EXPECTED_POSTS, "a POST route was added/removed: update EXPECTED_POSTS and its tests"
    for path in posts:
        url = path.format(tid="abcdef12", approval_id=1, task_id=1, token="abc", vid=1, lib_id=1, listing_id=1, cid=1, mid=1)
        assert client.post(url).status_code == 403, url
        assert client.post(url, data={"csrf": "nope"}).status_code == 403, url
        assert client.post(url, data={"csrf": sec.csrf_token()}, headers={"origin": "http://evil.com"}
                           ).status_code == 403, url


def test_post_routes_without_session_cookie_rejected(tmp_path):
    client, sec, store = make_client(tmp_path, login=False)
    for path in ("/thread/abcdef12/approve", "/send/1/undo", "/task/1/done", "/group/done"):
        assert client.post(path, data={"csrf": sec.csrf_token()}).status_code == 403
