import base64
import logging
import time

import pytest

from agentco import approvals
from agentco.agents.email.gmail_client import GmailClient
from agentco.drafts import DraftSnapshot, compute_hash
from agentco.memory import Memory
from agentco.sender import PendingSends, Sender
from tests.ui_helpers import decode_raw


# ---- Gmail draft update keeps the reply in its thread ------------------------------------
class Exec:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return self.value


class FakeService:
    """Just enough of googleapiclient's users().drafts() chain; records the update body."""

    def __init__(self, *, thread_id="T1", in_reply_to="<orig@mail>", references="<root@mail> <orig@mail>",
                 bcc="", body="old body"):
        hdr = [("To", "bob@x.com"), ("Subject", "Re: Hello"), ("In-Reply-To", in_reply_to),
               ("References", references)]
        if bcc:
            hdr.append(("Bcc", bcc))
        data = base64.urlsafe_b64encode(body.encode()).decode()
        self.draft = {"id": "d1", "message": {"id": "m1", "threadId": thread_id, "payload": {
            "mimeType": "text/plain", "headers": [{"name": k, "value": v} for k, v in hdr],
            "body": {"data": data}}}}
        self.update_body = None
        self.update_id = None

    def users(self): return self
    def drafts(self): return self
    def get(self, userId, id, format=None): return Exec(self.draft)

    def update(self, userId, id, body):
        self.update_id, self.update_body = id, body
        return Exec({"id": id})


def test_update_draft_preserves_thread_id_and_threading_headers():
    svc = FakeService()
    g = GmailClient(service=svc)
    g.update_draft("d1", to="alice@x.com", cc="carol@x.com", subject="Re: Hello", body="new body")
    sent = svc.update_body
    assert svc.update_id == "d1" and sent["id"] == "d1"
    assert sent["message"]["threadId"] == "T1"                      # still in the same thread
    m = decode_raw(sent["message"]["raw"])
    assert m["In-Reply-To"] == "<orig@mail>"                        # replies thread correctly
    assert m["References"] == "<root@mail> <orig@mail>"
    assert m["To"] == "alice@x.com" and m["Cc"] == "carol@x.com" and m["Subject"] == "Re: Hello"
    assert m.get_content().strip() == "new body"


def test_update_draft_keeps_existing_bcc_and_omits_empty_cc():
    svc = FakeService(bcc="boss@x.com")
    GmailClient(service=svc).update_draft("d1", to="a@x.com", cc="", subject="s", body="b")
    m = decode_raw(svc.update_body["message"]["raw"])
    assert m["Bcc"] == "boss@x.com" and m["Cc"] is None


def test_update_draft_without_threading_headers_does_not_invent_them():
    svc = FakeService(in_reply_to="", references="")
    GmailClient(service=svc).update_draft("d1", to="a@x.com", cc="", subject="s", body="b")
    m = decode_raw(svc.update_body["message"]["raw"])
    assert m["In-Reply-To"] is None and m["References"] is None
    assert svc.update_body["message"]["threadId"] == "T1"


@pytest.mark.parametrize("field", ["to", "cc", "subject"])
def test_update_draft_rejects_header_injection(field):
    svc = FakeService()
    kw = {"to": "a@x.com", "cc": "", "subject": "s", "body": "b"}
    kw[field] = "ok@x.com\r\nBcc: attacker@evil.com"
    with pytest.raises(ValueError):
        GmailClient(service=svc).update_draft("d1", **kw)
    assert svc.update_body is None  # nothing was sent to Gmail


# ---- hash ------------------------------------------------------------------------------------
def test_hash_covers_every_field_and_ignores_cosmetics():
    base = ("T1", "A <a@x.com>", "", "", "Subj", "Hello")
    h = compute_hash(*base)
    assert len(h) == 64 and h == compute_hash(*base)
    assert h == compute_hash("T1", "a@x.com", "", "", " Subj ", "Hello\r\n\r\n")       # cosmetic only
    assert h == compute_hash("T1", "A@X.com", "", "", "Subj", "Hello")                  # address case
    for i, changed in enumerate(["T2", "a@x.com, evil@x.com", "c@x.com", "b@x.com", "Other", "Hello!"]):
        args = list(base)
        args[i] = changed
        assert compute_hash(*args) != h, f"field {i} not covered"


def test_snapshot_hash_matches_function():
    d = {"id": "d1", "thread_id": "T1", "to": "a@x.com", "cc": "", "bcc": "", "subject": "S", "body": "B"}
    s = DraftSnapshot.from_gmail(d)
    assert s.content_hash == compute_hash("T1", "a@x.com", "", "", "S", "B")


# ---- approvals state machine -----------------------------------------------------------------
@pytest.fixture
def db(tmp_path):
    path = tmp_path / "a.db"
    yield path


def new_pending(store, delay=60, tid="T1"):
    return approvals.create_pending(store, thread_id=tid, draft_id="d1", content_hash="h" * 64,
                                    meta={"to": "a@x.com"}, delay_seconds=delay)


def test_create_pending_stores_hash_and_execute_time(db):
    s = Memory(db)
    aid = new_pending(s, 30)
    a = approvals.get(s, aid)
    assert a["status"] == "pending" and a["content_hash"] == "h" * 64 and a["thread_id"] == "T1"
    assert 28 < approvals.remaining_seconds(a) <= 30


def test_only_one_pending_at_a_time(db):
    s = Memory(db)
    aid = new_pending(s)
    with pytest.raises(approvals.PendingExists):
        new_pending(s, tid="T2")                       # even for a different thread
    approvals.cancel(s, aid)
    assert new_pending(s, tid="T2")                    # allowed again after Undo


def test_undo_cancels_and_cannot_be_claimed(db):
    s = Memory(db)
    aid = new_pending(s, delay=0)
    assert approvals.cancel(s, aid) is True
    assert approvals.claim_for_send(s, aid) is False   # a cancelled send can never execute
    assert approvals.get(s, aid)["status"] == "cancelled"
    assert approvals.cancel(s, aid) is False           # idempotent


def test_claim_only_after_countdown_and_only_once(db):
    s = Memory(db)
    aid = new_pending(s, delay=60)
    assert approvals.claim_for_send(s, aid) is False   # not due yet
    s2 = Memory(db)
    aid2 = None
    approvals.cancel(s, aid)
    aid2 = new_pending(s2, delay=0)
    assert approvals.claim_for_send(s2, aid2) is True
    assert approvals.claim_for_send(s2, aid2) is False


def test_stub_sender_logs_would_send_and_records_dryrun(db, caplog):
    s = Memory(db)
    aid = new_pending(s, delay=0)
    with caplog.at_level(logging.WARNING, logger="agentco.sender"):
        assert Sender(db).execute(aid) == "dryrun"
    assert "WOULD SEND" in caplog.text
    assert approvals.get(Memory(db), aid)["status"] == "dryrun"
    assert any(r["tool"] == "would_send" for r in s.list_audit())


def test_timer_executes_dryrun_after_countdown(db, manual_scheduler, fake_utc):
    """Deterministic: a manual scheduler and a fake clock, no real time passes."""
    s = Memory(db)
    aid = new_pending(s, delay=0.2)
    PendingSends(Sender(db), manual_scheduler).start(aid, 0.2)
    (job,) = manual_scheduler.jobs
    assert job.delay == pytest.approx(0.25)                    # the countdown plus a small margin
    fake_utc.advance(0.1)                                      # fired too early (clock not yet due): nothing happens
    assert job.run() is None and approvals.get(s, aid)["status"] == "pending"
    fake_utc.advance(0.15)                                     # now due
    assert job.run() == "dryrun"
    assert approvals.get(s, aid)["status"] == "dryrun"


def test_undo_before_timer_means_it_never_executes(db, manual_scheduler, fake_utc):
    s = Memory(db)
    aid = new_pending(s, delay=0.3)
    ps = PendingSends(Sender(db), manual_scheduler)
    ps.start(aid, 0.3)
    approvals.cancel(s, aid)
    ps.cancel(aid)
    assert manual_scheduler.jobs[0].cancelled is True and ps.active() == 0
    fake_utc.advance(1)
    assert manual_scheduler.fire_all() == []                    # a cancelled countdown never fires
    assert approvals.get(s, aid)["status"] == "cancelled"
    assert not any(r["tool"] == "would_send" for r in s.list_audit())


def test_even_a_surviving_timer_cannot_run_a_cancelled_send(db, manual_scheduler, fake_utc):
    """Belt and braces: the DB, not the timer, decides."""
    s = Memory(db)
    aid = new_pending(s, delay=0.2)
    ps = PendingSends(Sender(db), manual_scheduler)
    ps.start(aid, 0.2)
    approvals.cancel(s, aid)           # note: timer NOT cancelled
    fake_utc.advance(1)
    assert manual_scheduler.jobs[0].run() is None               # it fires, and the database refuses it
    assert approvals.get(s, aid)["status"] == "cancelled"
    assert not any(r["tool"] == "would_send" for r in s.list_audit())


def test_the_real_scheduler_is_a_daemon_timer_that_cancel_stops(db):
    from agentco.sender import ThreadScheduler
    calls = []
    h = ThreadScheduler().schedule(60, calls.append, 1)
    assert h.daemon is True and h.is_alive()
    h.cancel()
    h.join(2)
    assert not h.is_alive() and calls == []


def test_a_second_start_for_the_same_approval_replaces_the_first(db, manual_scheduler):
    ps = PendingSends(Sender(db), manual_scheduler)
    ps.start(1, 10)
    ps.start(1, 10)
    first, second = manual_scheduler.jobs
    assert first.cancelled and not second.cancelled and ps.active() == 1
    ps.cancel_all()


def test_restart_cancels_pending_and_fails_sending_and_never_executes(db):
    s = Memory(db)
    pending = new_pending(s, delay=0)                  # due, but the "process died" before the timer
    out = approvals.recover_on_startup(Memory(db))
    assert out == {"cancelled": 1, "failed": 0}
    assert approvals.get(s, pending)["status"] == "cancelled"
    assert Sender(db).execute(pending) is None         # even if something tries: never executes
    assert approvals.get(s, pending)["status"] == "cancelled"

    mid = new_pending(s, delay=0)
    assert approvals.claim_for_send(s, mid)            # now SENDING...
    out = approvals.recover_on_startup(Memory(db))     # ...and the server restarts
    assert out == {"cancelled": 0, "failed": 1}
    a = approvals.get(s, mid)
    assert a["status"] == "failed" and "not retried" in a["error"]
    assert Sender(db).execute(mid) is None             # FAILED is terminal: never retried


def test_reject_is_recorded(db):
    s = Memory(db)
    approvals.reject(s, thread_id="T1", draft_id="d1")
    assert approvals.latest_for_thread(s, "T1")["status"] == "rejected"
    assert new_pending(s)                              # rejected does not block a later approval


def test_legacy_approvals_table_is_migrated(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    c = sqlite3.connect(path)
    c.execute("""CREATE TABLE approvals (id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT NOT NULL,
        action TEXT NOT NULL, payload_json TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','approved','rejected','executed')), created_at TEXT NOT NULL, resolved_at TEXT)""")
    c.execute("INSERT INTO approvals(agent,action,status,created_at) VALUES ('email','x','executed','t')")
    c.execute("INSERT INTO approvals(agent,action,status,created_at) VALUES ('email','y','pending','t')")
    c.commit()
    c.close()
    m = Memory(path)
    rows = {r["action"]: r["status"] for r in m.conn.execute("SELECT * FROM approvals")}
    assert rows == {"x": "sent", "y": "cancelled"}     # a stale 'pending' must not become live
    assert new_pending(m)                              # new schema + unique index work
