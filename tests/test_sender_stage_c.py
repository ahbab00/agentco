"""Real sending (Stage C), exercised against a fake Gmail that records every API call.
NOTHING here talks to Gmail or sends email."""
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from agentco import approvals
from agentco.drafts import compute_hash, is_noreply
from agentco.memory import Memory
from agentco.sender import Limits, PendingSends, Sender, SendSwitch
from agentco.ui.app import create_app
from tests.ui_helpers import FakeGmail, make_thread, seed, seed_draft

TID = "aa000001"


def build(tmp_path, monkeypatch, *, enabled=True, to="bob@x.com", cc="", bcc="", limits=None, body="Sure."):
    if enabled:
        monkeypatch.setenv("AGENTCO_ENABLE_SEND", "1")
    else:
        monkeypatch.delenv("AGENTCO_ENABLE_SEND", raising=False)
    g = FakeGmail({TID: make_thread(TID, "Quote?", "Please send the quote", "Bob <bob@x.com>")})
    g.threads[TID]["messages"][0]["cc"] = "Carol <carol@x.com>"          # thread participants: bob, carol, me
    db = tmp_path / "s.db"
    store = Memory(db)
    seed(store, TID, "Quote?", action_type="reply")
    draft = seed_draft(store, g, TID, to=to, cc=cc, bcc=bcc, body=body)
    sender = Sender(db, g, SendSwitch(), limits or Limits())
    return g, store, sender, draft, db


def approve(store, draft, confirmed=None, delay=0):
    h = compute_hash(draft["thread_id"], draft["to"], draft["cc"], draft["bcc"], draft["subject"], draft["body"])
    return approvals.create_pending(
        store, thread_id=draft["thread_id"], draft_id=draft["id"], content_hash=h,
        meta={"to": draft["to"], "cc": draft["cc"], "bcc": draft["bcc"], "subject": draft["subject"]},
        delay_seconds=delay, confirmed=confirmed or [])


def status(store, aid):
    return approvals.get(store, aid)


def task(store):
    return next(t for t in store.list_tasks(owner="email") if t["ref"] == f"email:thread:{TID}")


def add_history(store, st, ago):
    when = (datetime.now(timezone.utc) - ago).isoformat(timespec="milliseconds")
    store.conn.execute("INSERT INTO approvals(agent,action,status,created_at,resolved_at) "
                       "VALUES ('user','send_draft',?,?,?)", (st, when, when))
    store.conn.commit()


# ---- the happy path, and "exactly once" ---------------------------------------------------------------
def test_successful_send_uses_drafts_send_for_that_draft_only(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)
    aid = approve(store, draft)
    assert sender.execute(aid) == "sent"
    assert g.send_calls == [("drafts.send", {"id": "d1"})]                   # that draft id, nothing else in the body
    kinds = {c[0] for c in g.api_calls}
    assert kinds == {"drafts.send", "messages.get"}                          # never creates / sends a new message
    a = status(store, aid)
    assert a["status"] == "sent" and a["sent_message_id"] == "sent-1"
    assert json.loads(a["payload_json"])["in_sent_folder"] is True            # fetched and confirmed in SENT
    assert task(store)["status"] == "done" and task(store)["closed_reason"] == "done"
    tools = {r["tool"]: r for r in store.list_audit()}
    assert "sent message sent-1" in tools["sent"]["output_summary"] and "sent_check" in tools
    assert "confirmed in Sent" in tools["sent_check"]["output_summary"]


def test_send_happens_once_even_if_executed_many_times_concurrently(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)
    aid = approve(store, draft)
    with ThreadPoolExecutor(8) as pool:
        outcomes = list(pool.map(lambda _: sender.execute(aid), range(8)))
    assert outcomes.count("sent") == 1 and outcomes.count(None) == 7
    assert len(g.send_calls) == 1


def test_timer_firing_twice_sends_once(tmp_path, monkeypatch, manual_scheduler, fake_utc):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)
    aid = approve(store, draft, delay=0.2)
    ps = PendingSends(sender, manual_scheduler)
    ps.start(aid, 0.2)
    (job,) = manual_scheduler.jobs
    fake_utc.advance(1)
    assert job.run() == "sent"
    assert job.run() is None                             # the same countdown firing again: the DB refuses it
    assert len(g.send_calls) == 1 and status(store, aid)["status"] == "sent"


def test_sent_approval_cannot_be_sent_again(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)
    aid = approve(store, draft)
    sender.execute(aid)
    assert sender.execute(aid) is None and len(g.send_calls) == 1


# ---- check 1: sending must be switched on --------------------------------------------------------------
@pytest.mark.parametrize("value", [None, "", "0", "true", "yes", "on", "2"])
def test_only_exactly_1_enables_sending(tmp_path, monkeypatch, value):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch, enabled=False)
    if value is not None:
        monkeypatch.setenv("AGENTCO_ENABLE_SEND", value)
    aid = approve(store, draft)
    assert sender.execute(aid) == "dryrun"
    assert g.send_calls == [] and g.api_calls == []                 # Gmail is not even touched
    assert status(store, aid)["status"] == "dryrun" and task(store)["status"] == "open"


def test_dry_run_logs_would_send(tmp_path, monkeypatch, caplog):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch, enabled=False)
    with caplog.at_level(logging.WARNING, logger="agentco.sender"):
        sender.execute(approve(store, draft))
    assert "WOULD SEND" in caplog.text and "dry run" in caplog.text


def test_disabled_switch_wins_over_the_env_var(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)            # env says ON
    sender.switch.disable()
    assert sender.execute(approve(store, draft)) == "dryrun" and g.send_calls == []
    assert SendSwitch().enabled() is True                                # a fresh process (restart) is ON again


# ---- check 2: hash --------------------------------------------------------------------------------------
@pytest.mark.parametrize("field,value", [("body", "Changed after approval"), ("to", "carol@x.com"),
                                         ("subject", "Re: something else"), ("cc", "bob@x.com"),
                                         ("bcc", "carol@x.com")])
def test_any_change_after_approval_blocks_the_send(tmp_path, monkeypatch, field, value):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)
    aid = approve(store, draft)
    draft[field] = value                                                  # edited in Gmail during the countdown
    assert sender.execute(aid) == "blocked"
    a = status(store, aid)
    assert a["status"] == "blocked" and "hash mismatch" in a["error"]
    assert g.send_calls == [] and task(store)["status"] == "open"
    assert any(r["tool"] == "blocked" and "hash mismatch" in r["output_summary"] for r in store.list_audit())


def test_deleted_or_unreadable_draft_blocks_instead_of_sending(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)
    aid = approve(store, draft)
    del g.drafts["d1"]
    assert sender.execute(aid) == "blocked" and "nothing was sent" in status(store, aid)["error"]
    assert g.send_calls == []


def test_draft_moved_to_another_thread_blocks(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)
    aid = approve(store, draft)
    draft["thread_id"] = "zz999999"
    assert sender.execute(aid) == "blocked" and g.send_calls == []


# ---- check 3: recipient guard ----------------------------------------------------------------------------
def test_participants_and_my_own_address_need_no_confirmation(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch, to="bob@x.com", cc="Carol <carol@x.com>",
                                       bcc="me@x.com")
    assert sender.execute(approve(store, draft)) == "sent"


@pytest.mark.parametrize("where", ["to", "cc", "bcc"])
def test_recipient_outside_the_thread_is_blocked_until_confirmed(tmp_path, monkeypatch, where):
    kw = {"to": "bob@x.com", "cc": "", "bcc": ""}
    kw[where] = "stranger@evil.com" if where != "to" else "bob@x.com, stranger@evil.com"
    g, store, sender, draft, _ = build(tmp_path, monkeypatch, **kw)
    aid = approve(store, draft)                                          # no typed confirmation
    assert sender.execute(aid) == "blocked"
    assert "stranger@evil.com" in status(store, aid)["error"] and g.send_calls == []


def test_typed_confirmation_of_that_exact_address_allows_it(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch, to="bob@x.com, stranger@evil.com")
    aid = approve(store, draft, confirmed=["stranger@evil.com"])
    assert sender.execute(aid) == "sent" and len(g.send_calls) == 1


def test_confirming_a_different_address_does_not_help(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch, to="stranger@evil.com")
    aid = approve(store, draft, confirmed=["someone-else@evil.com", "stranger@evil.org"])
    assert sender.execute(aid) == "blocked" and g.send_calls == []


def test_reply_to_header_does_not_make_an_address_a_participant(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch, to="replies@elsewhere.com")
    g.threads[TID]["messages"][0]["reply_to"] = "replies@elsewhere.com"
    assert sender.execute(approve(store, draft)) == "blocked"


# ---- check 4: recipient count, no-reply ------------------------------------------------------------------
def many(n):
    return ", ".join(f"p{i}@x.com" for i in range(n))


def test_max_five_recipients(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch, to=many(6))
    g.threads[TID]["messages"][0]["cc"] = many(6)                        # all are thread participants
    aid = approve(store, draft, confirmed=[f"p{i}@x.com" for i in range(6)])   # even confirmed: still too many
    assert sender.execute(aid) == "blocked" and "exceeds the limit of 5" in status(store, aid)["error"]
    assert g.send_calls == []


def test_exactly_five_recipients_is_allowed(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch, to="p0@x.com, p1@x.com, p2@x.com",
                                       cc="p3@x.com, p4@x.com")
    g.threads[TID]["messages"][0]["cc"] = many(5)                        # all five are thread participants
    assert sender.execute(approve(store, draft)) == "sent"


def test_recipient_limit_is_configurable(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch, to="bob@x.com, carol@x.com",
                                       limits=Limits(max_recipients=1))
    assert sender.execute(approve(store, draft)) == "blocked" and g.send_calls == []


def test_noreply_recipient_needs_explicit_confirmation_even_in_thread(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch, to="noreply@jobs.com")
    g.threads[TID]["messages"][0]["from"] = "Jobs <noreply@jobs.com>"    # a participant, still no-reply
    aid = approve(store, draft)
    assert sender.execute(aid) == "blocked" and "no-reply" in status(store, aid)["error"]
    assert g.send_calls == []


def test_noreply_confirmed_goes_through(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch, to="noreply@jobs.com")
    g.threads[TID]["messages"][0]["from"] = "Jobs <noreply@jobs.com>"
    aid = approve(store, draft, confirmed=["noreply@jobs.com"])
    assert sender.execute(aid) == "sent" and len(g.send_calls) == 1


@pytest.mark.parametrize("addr,expected", [
    ("noreply@x.com", True), ("no-reply@x.com", True), ("no_reply@x.com", True), ("donotreply@x.com", True),
    ("do-not-reply@x.com", True), ("do.not.reply@x.com", True), ("NoReply@x.com", True),
    ("jobs-noreply@x.com", True), ("noreply+tag@x.com", True), ("no.reply2@x.com", True),
    ("reply@x.com", False), ("support@x.com", False), ("replyguy@x.com", False),
    ("bob@noreply.com", False),   # only the local part counts
])
def test_noreply_detection(addr, expected):
    assert is_noreply(addr) is expected


# ---- check 5: rate limits ----------------------------------------------------------------------------------
def test_five_sends_in_the_last_hour_blocks_the_next(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)
    for _ in range(5):
        add_history(store, "sent", timedelta(minutes=10))
    aid = approve(store, draft)
    assert sender.execute(aid) == "blocked" and "rate limit" in status(store, aid)["error"]
    assert "last hour" in status(store, aid)["error"] and g.send_calls == []


def test_four_recent_sends_still_allows_the_fifth(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)
    for _ in range(4):
        add_history(store, "sent", timedelta(minutes=10))
    assert sender.execute(approve(store, draft)) == "sent"


def test_old_sends_do_not_count_toward_the_hourly_limit(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)
    for _ in range(5):
        add_history(store, "sent", timedelta(hours=2))
    assert sender.execute(approve(store, draft)) == "sent"


def test_daily_limit(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)
    for _ in range(20):
        add_history(store, "sent", timedelta(hours=5))
    aid = approve(store, draft)
    assert sender.execute(aid) == "blocked" and "24 hours" in status(store, aid)["error"]


def test_rate_limits_are_configurable_and_failed_sends_count(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch, limits=Limits(per_hour=2, per_day=3))
    add_history(store, "failed", timedelta(minutes=5))                    # ambiguous: may have gone out
    add_history(store, "sent", timedelta(minutes=5))
    aid = approve(store, draft)
    assert sender.execute(aid) == "blocked" and "rate limit" in status(store, aid)["error"]


def test_blocked_and_dryrun_rows_do_not_use_up_the_rate_limit(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)
    for st in ("blocked", "dryrun", "cancelled", "rejected") * 3:
        add_history(store, st, timedelta(minutes=1))
    assert sender.execute(approve(store, draft)) == "sent"


# ---- never retry; ambiguous outcomes -------------------------------------------------------------------------
def test_network_error_during_send_is_failed_outcome_unknown_and_not_retried(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)
    g.send_error = ConnectionError("connection reset by peer")
    aid = approve(store, draft)
    assert sender.execute(aid) == "failed"
    a = status(store, aid)
    assert a["status"] == "failed" and "outcome unknown, check the Sent folder" in a["error"] and "not retried" in a["error"]
    assert task(store)["status"] == "open"                                # not marked done: we don't know
    g.send_error = None                                                   # even if Gmail recovers...
    assert sender.execute(aid) is None and len(g.send_calls) == 1         # ...nothing retries
    assert any(r["tool"] == "send_failed" and r["ok"] == 0 for r in store.list_audit())


def test_failed_send_counts_toward_the_rate_limit(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch, limits=Limits(per_hour=1))
    g.send_error = TimeoutError("timed out")
    sender.execute(approve(store, draft))
    g.send_error = None
    g.drafts["d1"] = dict(draft)
    aid2 = approve(store, draft)
    assert sender.execute(aid2) == "blocked" and "rate limit" in status(store, aid2)["error"]


def test_restart_while_sending_becomes_failed_and_is_never_retried(tmp_path, monkeypatch):
    g, store, sender, draft, db = build(tmp_path, monkeypatch)
    aid = approve(store, draft)
    assert approvals.claim_for_send(store, aid)                           # SENDING... then the process dies
    create_app(db_path=db, gmail_factory=lambda: g)                       # restart
    a = status(store, aid)
    assert a["status"] == "failed" and "outcome unknown" in a["error"] and "not retried" in a["error"]
    assert sender.execute(aid) is None and g.send_calls == []


def test_sent_check_failure_is_recorded_but_the_send_still_counts(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)
    g.sent_check_error = TimeoutError("gmail slow")
    aid = approve(store, draft)
    assert sender.execute(aid) == "sent" and len(g.send_calls) == 1
    p = json.loads(status(store, aid)["payload_json"])
    assert p["in_sent_folder"] is False and "could not confirm" in p["sent_check"]


def test_message_not_labelled_sent_is_noted(tmp_path, monkeypatch):
    g, store, sender, draft, _ = build(tmp_path, monkeypatch)
    g.in_sent = False
    aid = approve(store, draft)
    sender.execute(aid)
    assert "not labelled SENT" in json.loads(status(store, aid)["payload_json"])["sent_check"]


def test_exactly_one_send_call_site_exists_in_the_codebase():
    import ast
    from pathlib import Path
    import agentco
    src = (Path(agentco.__file__).parent / "sender.py").read_text("utf-8")
    sends = [n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Attribute) and n.attr == "send"]
    assert len(sends) == 1
    assert "drafts().create" not in src and "messages().send" not in src and "MIMEText" not in src
