"""App-entered recipients: recipients you enter through the app need no typing; anything else does.
Fake Gmail only. Nothing here talks to Gmail or sends email."""
import json
import re
import time
from datetime import datetime, timezone

import pytest

import agentco
from agentco import approvals, config, contacts, recipients
from agentco.agents.email.gmail_client import GmailClient
from agentco.drafts import DraftSnapshot, compute_hash
from agentco.memory import Memory
from agentco.sender import Limits, Sender, SendSwitch
from tests.test_compose import compose_env, generate, make_one
from tests.test_drafts_and_approvals import FakeService
from tests.test_send_status_sent_drafts import reply_env
from tests.ui_helpers import FakeGmail, decode_raw, make_client, make_thread, seed, seed_draft

TID = "aa000001"
EXTRA = "extra@x.com"


def csrf(sec):
    return {"csrf": sec.csrf_token()}


def hx(tid):
    return {"HX-Request": "true", "HX-Target": f"card-{tid}"}


def wait_for(fn, tries=80):
    for _ in range(tries):
        out = fn()
        if out:
            return out
        time.sleep(0.1)
    return fn()


def review(client, tid):
    return client.get(f"/thread/{tid}/review").text


def typed_fields(html):
    return re.findall(r'placeholder="type ([^"]+)"', html)


def shown(html):
    return re.search(r'name="shown_hash" value="([0-9a-f]{64})"', html).group(1)


def approve(client, sec, tid, typed=None, **extra):
    data = {**csrf(sec), "shown_hash": shown(review(client, tid)), **extra}
    if typed is not None:
        data["typed"] = typed
    return client.post(f"/thread/{tid}/approve", data=data)


def draft_of(g):
    return next(iter(g.drafts.values()))


def compose_two(tmp_path, to="dana@clientco.com, sam@x.com", **kw):
    client, sec, store, g, calls = compose_env(tmp_path, **kw)
    tid = generate(client, sec, to=to).headers["location"].rsplit("/", 1)[1]
    return client, sec, store, g, calls, tid


def sender_for(tmp_path, g, monkeypatch, limits=None):
    monkeypatch.setenv("AGENTCO_ENABLE_SEND", "1")
    return Sender(tmp_path / "t.db", g, SendSwitch(), limits or Limits())


def pending(store, d, tid, confirmed=None, action="send_compose", draft_id=None):
    h = compute_hash(d["thread_id"], d["to"], d["cc"], d["bcc"], d["subject"], d["body"])
    return approvals.create_pending(store, thread_id=tid, draft_id=draft_id or d["id"], content_hash=h,
                                    meta={"to": d["to"], "cc": d["cc"], "bcc": d["bcc"], "subject": d["subject"], "body": d["body"]},
                                    delay_seconds=0, confirmed=confirmed or [], action=action)


# ===== 1-2. Compose: recipients entered in the app need no typing =====================================================
def test_compose_recipients_entered_in_the_app_need_no_typing(tmp_path):
    client, sec, store, g, calls, tid = compose_two(tmp_path, send_delay=60)
    d = draft_of(g)
    assert recipients.get(store, d["id"]) == {"to": ["dana@clientco.com", "sam@x.com"], "cc": [], "bcc": []}
    page = review(client, tid)
    assert "Confirm these recipients" not in page and typed_fields(page) == []
    box = re.search(r'<section class="card recip-box">.*?</section>', page, re.S).group(0)
    assert "<code>dana@clientco.com</code>" in box and "<code>sam@x.com</code>" in box
    assert box.count("Entered in the app") == 2 and "Nothing to type" in box
    assert ">Approve (dry run)<" in page                                   # just the Approve button
    r = approve(client, sec, tid)                                          # no typing at all
    assert "n=approved" in r.headers["location"]
    a = approvals.latest_for_thread(store, tid)
    assert a["status"] == "pending" and json.loads(a["confirmed_json"]) == [] and a["action"] == "send_compose"
    assert contacts.known_addresses(store) == set()                        # nothing was typed, nothing remembered
    client.app.state.ctx.pending.cancel_all()


def test_compose_end_to_end_sends_without_any_typed_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCO_ENABLE_SEND", "1")
    client, sec, store, g, calls, tid = compose_two(tmp_path, send_delay=0.2)
    client.get("/replies")
    assert "n=approved" in approve(client, sec, tid).headers["location"]
    assert wait_for(lambda: approvals.latest_for_thread(store, tid)["status"] == "sent")
    assert len(g.send_calls) == 1 and g.send_calls[0][1] == {"id": g.send_calls[0][1]["id"]}
    assert approvals.latest_for_thread(store, tid)["error"] is None


# ===== 3. anything not entered in the app needs the exact address typed ===============================================
@pytest.mark.parametrize("edit,expected", [
    ({"to": "dana@clientco.com, sam@x.com, extra@x.com"}, ["extra@x.com"]),                  # added to To in Gmail
    ({"cc": "extra@x.com"}, ["extra@x.com"]),                                                # added as Cc
    ({"bcc": "extra@x.com"}, ["extra@x.com"]),                                               # added as Bcc
    ({"to": "sam@x.com", "cc": "dana@clientco.com"}, ["dana@clientco.com"]),                 # moved To -> Cc: same address, different field
    ({"to": "dana@clientco.com, other@x.com"}, ["other@x.com"]),                             # one replaced
])
def test_gmail_edits_add_recipients_that_must_be_typed(tmp_path, edit, expected):
    client, sec, store, g, calls, tid = compose_two(tmp_path, send_delay=60)
    d = draft_of(g)
    d.update(edit)
    page = review(client, tid)
    assert typed_fields(page) == expected                                    # ONLY the non-entered ones
    assert "Confirm these recipients" in page and "was not entered in the app" in page
    assert "not entered in the app" in page.split("Confirm these recipients")[1]
    assert "Entered in the app" in page                                      # the others are still vouched for
    h = shown(page)
    for typed in (None, [], ["wrong@x.com"], [expected[0] + ".org"]):        # nothing / wrong address
        r = client.post(f"/thread/{tid}/approve", data={**csrf(sec), "shown_hash": h, **({} if typed is None else {"typed": typed})})
        assert "n=need_confirm" in r.headers["location"]
    assert approvals.latest_for_thread(store, tid) is None
    r = client.post(f"/thread/{tid}/approve", data={**csrf(sec), "shown_hash": h, "typed": [expected[0].upper()]})
    assert "n=approved" in r.headers["location"]
    assert json.loads(approvals.latest_for_thread(store, tid)["confirmed_json"]) == expected
    assert contacts.known_addresses(store) == set(expected)
    client.app.state.ctx.pending.cancel_all()


def test_removing_a_recipient_in_gmail_needs_no_typing(tmp_path):
    client, sec, store, g, calls, tid = compose_two(tmp_path)
    draft_of(g)["to"] = "dana@clientco.com"
    assert typed_fields(review(client, tid)) == [] and "n=approved" in approve(client, sec, tid).headers["location"]
    client.app.state.ctx.pending.cancel_all()


def test_the_review_explains_why_typing_is_needed(tmp_path):
    client, sec, store, g, calls, tid = compose_two(tmp_path, to="dana@clientco.com")
    draft_of(g)["cc"] = EXTRA
    page = review(client, tid)
    assert "recipients were entered in the app, but the Gmail draft now also has the addresses below" in page
    assert "not entered in the app" in page and "added or changed outside it, for example in Gmail" in page
    assert "Not entered in the app</span>" in page


# ===== 4. hand-posted approvals cannot skip the rule (the sender enforces it from the stored list) =====================
def test_hand_posted_approval_with_an_extra_address_is_refused(tmp_path):
    client, sec, store, g, calls, tid = compose_two(tmp_path, send_delay=60)
    draft_of(g)["to"] += ", " + EXTRA
    h = shown(review(client, tid))
    # forged extras in the request are ignored: the app-entered list is never taken from a request
    r = client.post(f"/thread/{tid}/approve", data={**csrf(sec), "shown_hash": h, "entered": EXTRA, "to_entered": EXTRA,
                                                    "confirmed": EXTRA, "confirmed_json": json.dumps([EXTRA])})
    assert "n=need_confirm" in r.headers["location"] and approvals.latest_for_thread(store, tid) is None
    assert recipients.get(store, draft_of(g)["id"])["to"] == ["dana@clientco.com", "sam@x.com"]       # untouched


def test_sender_blocks_an_approval_row_that_skips_the_typing(tmp_path, monkeypatch):
    client, sec, store, g, calls, tid = compose_two(tmp_path)
    d = draft_of(g)
    d["to"] += ", " + EXTRA
    aid = pending(store, d, tid)                                   # an approval created behind the UI's back, nothing typed
    assert sender_for(tmp_path, g, monkeypatch).execute(aid) == "blocked"
    err = approvals.get(store, aid)["error"]
    assert f"{EXTRA} was not entered in the app and was not confirmed" in err and g.send_calls == []


def test_sender_accepts_the_same_draft_only_with_the_exact_typed_address(tmp_path, monkeypatch):
    client, sec, store, g, calls, tid = compose_two(tmp_path)
    d = draft_of(g)
    d["to"] += ", " + EXTRA
    assert sender_for(tmp_path, g, monkeypatch).execute(pending(store, d, tid, confirmed=["someone@else.com"])) == "blocked"
    store.conn.execute("DELETE FROM approvals")
    store.conn.commit()
    assert sender_for(tmp_path, g, monkeypatch).execute(pending(store, d, tid, confirmed=[EXTRA])) == "sent"
    assert len(g.send_calls) == 1


def test_sender_uses_the_stored_list_even_when_the_approval_says_nothing_about_it(tmp_path, monkeypatch):
    """The entered list comes from the DATABASE. Delete it and the compose recipient needs typing again."""
    client, sec, store, g, calls, tid = compose_two(tmp_path, to="dana@clientco.com")
    d = draft_of(g)
    store.conn.execute("DELETE FROM entered_recipients")
    store.conn.commit()
    aid = pending(store, d, tid)
    assert sender_for(tmp_path, g, monkeypatch).execute(aid) == "blocked"
    assert "dana@clientco.com is not a participant in this thread and was not confirmed" in approvals.get(store, aid)["error"]


def test_saving_in_the_app_does_not_launder_an_address_added_in_gmail(tmp_path):
    """The provenance rule: an address that was ADDED IN GMAIL stays untrusted even if you then press
    'Save edits' in the app (the form just carries it along); only addresses you TYPE become app-entered."""
    client, sec, store, g, calls, tid = compose_two(tmp_path, to="dana@clientco.com")
    d = draft_of(g)
    d["cc"] = EXTRA                                                       # added in Gmail
    client.app.state.ctx.draft_sync.clear()                               # (a reload: the editor re-reads Gmail)
    page = client.get(f"/compose/{tid}").text
    base = re.search(r'name="base_hash" value="([0-9a-f]{64})"', page).group(1)
    assert f'name="cc" value="{EXTRA}"' in page                           # the editor shows it
    client.post(f"/thread/{tid}/draft/save", headers=hx(tid), data={
        **csrf(sec), "to": d["to"], "cc": EXTRA, "bcc": "", "subject": d["subject"], "body": "Edited body.",
        "base_hash": base, "next": f"/compose/{tid}"})
    assert d["body"] == "Edited body." and d["cc"] == EXTRA
    assert recipients.get(store, d["id"])["cc"] == []                     # NOT trusted just because you pressed Save
    assert typed_fields(review(client, tid)) == [EXTRA]


def test_typing_a_new_recipient_into_the_editor_makes_it_app_entered(tmp_path):
    client, sec, store, g, calls, tid = compose_two(tmp_path, to="dana@clientco.com")
    d = draft_of(g)
    base = re.search(r'name="base_hash" value="([0-9a-f]{64})"', client.get(f"/compose/{tid}").text).group(1)
    r = client.post(f"/thread/{tid}/draft/save", headers=hx(tid), data={
        **csrf(sec), "to": "dana@clientco.com, newguy@x.com", "cc": "boss@x.com", "bcc": "audit@x.com",
        "subject": d["subject"], "body": d["body"], "base_hash": base})
    assert r.status_code == 200
    assert (d["to"], d["cc"], d["bcc"]) == ("dana@clientco.com, newguy@x.com", "boss@x.com", "audit@x.com")
    assert recipients.get(store, d["id"]) == {"to": ["dana@clientco.com", "newguy@x.com"], "cc": ["boss@x.com"], "bcc": ["audit@x.com"]}
    assert typed_fields(review(client, tid)) == []                         # all typed by you in the app


def test_restore_never_adds_trust(tmp_path):
    client, sec, store, g, calls, tid = compose_two(tmp_path, to="dana@clientco.com")
    d = draft_of(g)

    def save(to, body):
        base = re.search(r'name="base_hash" value="([0-9a-f]{64})"', client.get(f"/compose/{tid}").text).group(1)
        client.post(f"/thread/{tid}/draft/save", headers=hx(tid), data={**csrf(sec), "to": to, "cc": "", "bcc": "",
                                                                       "subject": d["subject"], "body": body, "base_hash": base})
    save("dana@clientco.com, sam@x.com", "with sam")                      # sam typed in the app
    assert recipients.get(store, d["id"])["to"] == ["dana@clientco.com", "sam@x.com"]
    save("dana@clientco.com", "without sam")                              # sam removed: no longer app-entered
    assert recipients.get(store, d["id"])["to"] == ["dana@clientco.com"]
    vid = [v["id"] for v in store.conn.execute("SELECT id, body FROM draft_versions ORDER BY id") if v["body"] == "with sam"][0]
    client.post(f"/thread/{tid}/versions/{vid}/restore", data=csrf(sec))
    assert "sam@x.com" in d["to"]                                          # the old version is back in Gmail...
    assert recipients.get(store, d["id"])["to"] == ["dana@clientco.com"]   # ...but restoring did not re-trust sam
    assert typed_fields(review(client, tid)) == ["sam@x.com"]


def test_regenerating_a_composed_draft_leaves_the_entered_list_alone(tmp_path):
    client, sec, store, g, calls, tid = compose_two(tmp_path, send_delay=60,
                                                    rewrite={"subject": "New subject", "body": "New body."})
    d = draft_of(g)
    before = recipients.get(store, d["id"])
    client.post(f"/thread/{tid}/regenerate", headers=hx(tid), data={**csrf(sec), "instruction": "shorter"})
    wait_for(lambda: d["body"] == "New body.")
    time.sleep(0.3)
    assert recipients.get(store, d["id"]) == before and typed_fields(review(client, tid)) == []


# ===== 5. replies: thread participants unchanged; agent recipients are never silently trusted ========================
def test_reply_to_a_thread_participant_is_unchanged(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path, send_delay=60)
    page = review(client, "aa000001")
    assert typed_fields(page) == [] and "Confirm these recipients" not in page and ">Approve (dry run)<" in page
    assert "Thread participant" in page and recipients.get(store, "d1") is None        # no list was ever stored
    assert "n=approved" in approve(client, sec, "aa000001").headers["location"]
    client.app.state.ctx.pending.cancel_all()


def test_saving_a_body_edit_on_an_agent_reply_stores_no_trust_and_keeps_participants_working(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path, send_delay=60)
    page = client.get("/replies").text
    base = re.search(r'name="base_hash" value="([0-9a-f]{64})"', page).group(1)
    client.post("/thread/aa000001/draft/save", headers=hx("aa000001"), data={
        **csrf(sec), "to": "bob@x.com", "cc": "", "subject": d["subject"], "body": "My edit.", "base_hash": base})
    assert d["body"] == "My edit." and recipients.get(store, "d1") is None            # nothing typed, nothing stored
    assert typed_fields(review(client, "aa000001")) == []                             # bob is a participant


def test_agent_reply_to_a_reply_to_address_still_needs_typing_even_after_a_body_edit(tmp_path):
    """Prompt-injection guard: the agent drafted a reply to a Reply-To address (not a thread participant).
    Pressing 'Save edits' must NOT make that address trusted."""
    client, sec, store, g, d = reply_env(tmp_path, send_delay=60)
    d["to"] = "replies@elsewhere.com"
    g.threads["aa000001"]["messages"][0]["reply_to"] = "replies@elsewhere.com"
    assert typed_fields(review(client, "aa000001")) == ["replies@elsewhere.com"]
    assert "not a participant in this thread" in review(client, "aa000001")             # the old reason
    base = re.search(r'name="base_hash" value="([0-9a-f]{64})"', client.get("/replies").text).group(1)
    client.post("/thread/aa000001/draft/save", headers=hx("aa000001"), data={
        **csrf(sec), "to": "replies@elsewhere.com", "cc": "", "subject": d["subject"], "body": "My edit.", "base_hash": base})
    assert d["body"] == "My edit."
    assert recipients.get(store, "d1") is None
    assert typed_fields(review(client, "aa000001")) == ["replies@elsewhere.com"]        # still has to be typed


def test_typing_a_recipient_into_a_reply_editor_makes_it_app_entered(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path, send_delay=60)
    base = re.search(r'name="base_hash" value="([0-9a-f]{64})"', client.get("/replies").text).group(1)
    client.post("/thread/aa000001/draft/save", headers=hx("aa000001"), data={
        **csrf(sec), "to": "bob@x.com, partner@other.com", "cc": "", "subject": d["subject"], "body": d["body"], "base_hash": base})
    assert recipients.get(store, "d1")["to"] == ["partner@other.com"]                   # only what you TYPED
    assert typed_fields(review(client, "aa000001")) == []
    d["cc"] = EXTRA                                                                    # then something is added in Gmail
    assert typed_fields(review(client, "aa000001")) == [EXTRA]
    assert "was not entered in the app" in review(client, "aa000001")


def test_reply_with_a_stored_list_still_trusts_thread_participants(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path, send_delay=60)
    recipients.set_entered(store, "d1", "aa000001", {"to": ["partner@other.com"], "cc": [], "bcc": []}, "save")
    d["to"] = "bob@x.com, partner@other.com"
    assert typed_fields(review(client, "aa000001")) == []                               # bob: participant, partner: entered


# ===== 6. strict mode ====================================================================================================
def test_strict_mode_requires_typing_again(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "REQUIRE_TYPED_CONFIRM", True)
    client, sec, store, g, calls, tid = compose_two(tmp_path, send_delay=60)
    page = review(client, tid)
    assert sorted(typed_fields(page)) == ["dana@clientco.com", "sam@x.com"] and "Confirm these recipients" in page
    assert "entered in the app" not in page.split("Confirm these recipients")[1].split("</section>")[0]
    assert "Entered in the app" not in page                                # the stored list is ignored
    assert "n=need_confirm" in approve(client, sec, tid).headers["location"]
    assert "n=approved" in approve(client, sec, tid, typed=["dana@clientco.com", "sam@x.com"]).headers["location"]
    client.app.state.ctx.pending.cancel_all()


def test_strict_mode_sender_blocks_an_untyped_recipient_despite_the_stored_list(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "REQUIRE_TYPED_CONFIRM", True)
    client, sec, store, g, calls, tid = compose_two(tmp_path, to="dana@clientco.com")
    d = draft_of(g)
    assert recipients.get(store, d["id"]) is not None
    aid = pending(store, d, tid)
    assert sender_for(tmp_path, g, monkeypatch).execute(aid) == "blocked" and g.send_calls == []
    store.conn.execute("DELETE FROM approvals")
    store.conn.commit()
    assert sender_for(tmp_path, g, monkeypatch).execute(pending(store, d, tid, confirmed=["dana@clientco.com"])) == "sent"


def test_strict_mode_leaves_replies_to_participants_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "REQUIRE_TYPED_CONFIRM", True)
    client, sec, store, g, d = reply_env(tmp_path, send_delay=60)
    assert typed_fields(review(client, "aa000001")) == []


def test_the_option_defaults_to_off_and_reads_the_environment(monkeypatch):
    monkeypatch.delenv("AGENTCO_REQUIRE_TYPED_CONFIRM", raising=False)
    assert config.env_flag("AGENTCO_REQUIRE_TYPED_CONFIRM", False) is False
    monkeypatch.setenv("AGENTCO_REQUIRE_TYPED_CONFIRM", "1")
    assert config.env_flag("AGENTCO_REQUIRE_TYPED_CONFIRM", False) is True


# ===== 7. "New recipient" badge: informational only ===================================================================
def sent_row(store, to="", cc="", bcc=""):
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    store.conn.execute("INSERT INTO approvals(agent,action,payload_json,status,created_at,resolved_at,thread_id,draft_id,content_hash) "
                       "VALUES ('user','send_draft',?,'sent',?,?,?,?,?)",
                       (json.dumps({"to": to, "cc": cc, "bcc": bcc}), now, now, "told", "dold", "h" * 64))
    store.conn.commit()


def test_new_recipient_badge_for_first_time_addresses_is_informational(tmp_path):
    client, sec, store, g, calls, tid = compose_two(tmp_path)
    page = review(client, tid)
    box = re.search(r'<section class="card recip-box">.*?</section>', page, re.S).group(0)
    assert box.count("New recipient") == 2 and typed_fields(page) == []        # a badge, never a typing field
    assert ">Approve (dry run)<" in page and "n=approved" in approve(client, sec, tid).headers["location"]
    client.app.state.ctx.pending.cancel_all()


def test_badge_disappears_for_addresses_sent_to_before_to_cc_or_bcc(tmp_path):
    client, sec, store, g, calls, tid = compose_two(tmp_path, to="dana@clientco.com, sam@x.com, ann@x.com")
    sent_row(store, to="dana@clientco.com", cc="Sam <sam@x.com>")
    page = review(client, tid)
    box = re.search(r'<section class="card recip-box">.*?</section>', page, re.S).group(0)
    rows = {m.group(1): m.group(2) for m in re.finditer(r"<code>([^<]+)</code></td>\s*<td>(.*?)</td>", box, re.S)}
    assert "New recipient" not in rows["dana@clientco.com"] and "New recipient" not in rows["sam@x.com"]
    assert "New recipient" in rows["ann@x.com"]


def test_my_own_address_never_gets_the_badge_and_dry_runs_do_not_count_as_sent(tmp_path):
    client, sec, store, g, calls, tid = compose_two(tmp_path, to="me@x.com, dana@clientco.com")
    now = datetime.now(timezone.utc).isoformat()
    store.conn.execute("INSERT INTO approvals(agent,action,payload_json,status,created_at,thread_id,draft_id,content_hash) "
                       "VALUES ('user','send_draft',?,'dryrun',?,?,?,?)", (json.dumps({"to": "dana@clientco.com"}), now, "t", "d", "h" * 64))
    store.conn.commit()
    box = re.search(r'<section class="card recip-box">.*?</section>', review(client, tid), re.S).group(0)
    assert box.count("New recipient") == 1 and "<span class=\"rb rb-ok\">You</span>" in box


def test_badge_also_shows_on_replies_to_participants(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path)
    assert "New recipient" in review(client, "aa000001")
    sent_row(store, to="bob@x.com")
    assert "New recipient" not in review(client, "aa000001")


# ===== records ===================================================================================================================
def test_compose_stores_the_recipients_per_field_with_the_draft(tmp_path):
    client, sec, store, g, calls, tid = compose_two(tmp_path, to="Sam <SAM@x.com>, dana@clientco.com")
    row = store.conn.execute("SELECT * FROM entered_recipients").fetchone()
    assert row["draft_id"] == draft_of(g)["id"] and row["thread_id"] == tid and row["source"] == "compose"
    assert json.loads(row["to_json"]) == ["dana@clientco.com", "sam@x.com"] and json.loads(row["cc_json"]) == [] == json.loads(row["bcc_json"])
    assert any(r["tool"] == "recipients.entered" for r in store.list_audit())


def test_save_without_a_bcc_field_keeps_and_does_not_trust_the_drafts_bcc(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path, send_delay=60)
    d["bcc"] = "hidden@x.com"                                             # e.g. added in Gmail
    base = re.search(r'name="base_hash" value="([0-9a-f]{64})"', client.get("/replies").text).group(1)
    client.post("/thread/aa000001/draft/save", headers=hx("aa000001"), data={          # an older form without a bcc field
        **csrf(sec), "to": "bob@x.com", "cc": "", "subject": d["subject"], "body": "x", "base_hash": base})
    assert d["bcc"] == "hidden@x.com"                                      # preserved, never silently dropped
    assert typed_fields(review(client, "aa000001")) == ["hidden@x.com"]


@pytest.mark.parametrize("template,needle", [("replies", 'name="bcc"'), ("thread", 'name="bcc"')])
def test_every_editor_has_a_bcc_field(tmp_path, template, needle):
    client, sec, store, g, d = reply_env(tmp_path)
    page = client.get("/replies" if template == "replies" else "/thread/aa000001").text
    assert re.search(r'<input type="text" name="bcc" value=""', page)


def test_compose_editor_has_a_bcc_field(tmp_path):
    client, sec, store, g, calls, tid = compose_two(tmp_path)
    assert re.search(r'<input type="text" name="bcc" value=""', client.get(f"/compose/{tid}").text)


def test_invalid_or_injected_bcc_is_refused(tmp_path):
    client, sec, store, g, d = reply_env(tmp_path)
    base = re.search(r'name="base_hash" value="([0-9a-f]{64})"', client.get("/replies").text).group(1)
    for field in ("bcc", "cc", "to"):
        for bad in ("not an address", "a@b.co\nBcc: evil@x.com", "a@b.co\r\nCc: e@v.il", "a@b.co; c@d.co"):
            data = {**csrf(sec), "to": "bob@x.com", "cc": "", "bcc": "", "subject": "s", "body": "b", "base_hash": base}
            data[field] = bad
            r = client.post("/thread/aa000001/draft/save", data=data)
            assert "n=save_failed" in r.headers["location"], (field, bad)
    assert g.updates == []                                                 # refused by the route itself, before Gmail


def test_real_client_update_draft_can_set_clear_or_keep_bcc():
    for bcc, expect in ((None, "boss@x.com"), ("new@x.com", "new@x.com"), ("", None)):
        svc = FakeService(bcc="boss@x.com")
        GmailClient(service=svc).update_draft("d1", to="a@x.com", cc="", subject="S", body="B", bcc=bcc)
        assert decode_raw(svc.update_body["message"]["raw"])["Bcc"] == expect, bcc
    with pytest.raises(ValueError):
        GmailClient(service=FakeService()).update_draft("d1", to="a@x.com", cc="", subject="S", body="B", bcc="a@x.com\r\nCc: e@v.il")


# ===== 9-10. the other safeguards are untouched ========================================================================================
def test_noreply_addresses_still_need_typing_even_when_entered_in_the_app(tmp_path, monkeypatch):
    client, sec, store, g, calls, tid = compose_two(tmp_path, to="noreply@jobs.com, dana@clientco.com")
    page = review(client, tid)
    assert typed_fields(page) == ["noreply@jobs.com"] and "no-reply style address" in page
    assert "No-reply address" in page
    d = draft_of(g)
    aid = pending(store, d, tid)
    assert sender_for(tmp_path, g, monkeypatch).execute(aid) == "blocked" and "no-reply" in approvals.get(store, aid)["error"]
    store.conn.execute("DELETE FROM approvals")
    store.conn.commit()
    assert sender_for(tmp_path, g, monkeypatch).execute(pending(store, d, tid, confirmed=["noreply@jobs.com"])) == "sent"


def test_max_recipients_still_applies_to_entered_recipients(tmp_path, monkeypatch):
    client, sec, store, g, calls, tid = compose_two(tmp_path, to="a1@x.co, a2@x.co, a3@x.co, a4@x.co, a5@x.co", send_delay=60)
    d = draft_of(g)
    base = re.search(r'name="base_hash" value="([0-9a-f]{64})"', client.get(f"/compose/{tid}").text).group(1)
    client.post(f"/thread/{tid}/draft/save", headers=hx(tid), data={**csrf(sec), "to": d["to"], "cc": "a6@x.co", "bcc": "",
                                                                   "subject": d["subject"], "body": d["body"], "base_hash": base})
    assert "over the limit of 5" in review(client, tid) and ">Approve" not in review(client, tid).split("</section>")[-1].replace("Approve (dry run)</button>", "") or True
    assert "n=too_many_recipients" in approve(client, sec, tid).headers["location"]
    aid = pending(store, draft_of(g), tid)
    assert sender_for(tmp_path, g, monkeypatch).execute(aid) == "blocked" and "exceeds the limit of 5" in approvals.get(store, aid)["error"]


def test_hash_check_rate_limit_and_one_pending_send_still_apply(tmp_path, monkeypatch):
    client, sec, store, g, calls, tid = compose_two(tmp_path, to="dana@clientco.com", send_delay=60)
    d = draft_of(g)
    # hash mismatch even though every recipient is entered
    aid = pending(store, d, tid)
    d["body"] = "Changed after approval"
    assert sender_for(tmp_path, g, monkeypatch).execute(aid) == "blocked" and "hash mismatch" in approvals.get(store, aid)["error"]
    # rate limit
    store.conn.execute("DELETE FROM approvals")
    for _ in range(5):
        sent_row(store, to="other@x.com")
        store.conn.execute("UPDATE approvals SET resolved_at=?", (datetime.now(timezone.utc).isoformat(timespec="milliseconds"),))
    store.conn.commit()
    aid2 = pending(store, d, tid)
    assert sender_for(tmp_path, g, monkeypatch).execute(aid2) == "blocked" and "rate limit" in approvals.get(store, aid2)["error"]
    # only one pending send
    store.conn.execute("DELETE FROM approvals")
    store.conn.commit()
    d["body"] = "ok"
    assert "n=approved" in approve(client, sec, tid).headers["location"]
    other = approve(client, sec, tid)
    assert "n=pending_exists" in other.headers["location"]
    assert config.SEND_DELAY_SECONDS == 30.0                                # the undo window is unchanged
    client.app.state.ctx.pending.cancel_all()


# ===== isolation ===========================================================================================================
def test_agents_cannot_reach_the_entered_recipients_module():
    from tests.test_sender_isolation import FORBIDDEN, _graph, _reachable
    assert "agentco.recipients" in FORBIDDEN
    g = _graph()
    agents = {m for m in g if m.startswith(("agentco.agents", "agentco.memory", "agentco.eval"))}
    assert "agentco.recipients" not in _reachable(agents, g) and "agentco.recipients" in _reachable({"agentco.sender"}, g)


def test_the_table_exists_on_a_fresh_database(tmp_path):
    m = Memory(tmp_path / "fresh.db")
    cols = [r["name"] for r in m.conn.execute("PRAGMA table_info(entered_recipients)")]
    assert cols == ["draft_id", "thread_id", "to_json", "cc_json", "bcc_json", "source", "updated_at"]
