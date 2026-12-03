import sqlite3

import pytest

from agentco.memory import Memory, OwnershipError


@pytest.fixture
def mem():
    m = Memory(":memory:")
    yield m
    m.close()


def test_task_create_and_ref_is_idempotent(mem):
    tid = mem.create_task("email", "Reply to Bob", ref="email:thread:1", payload={"x": 1})
    assert tid is not None
    assert mem.create_task("email", "Reply to Bob again", ref="email:thread:1") is None
    assert len(mem.list_tasks(owner="email")) == 1
    # Same ref under a different agent is a different record
    assert mem.create_task("sales", "x", ref="email:thread:1") is not None


def test_task_status_ownership(mem):
    tid = mem.create_task("email", "t")
    mem.update_task_status("email", tid, "done")
    assert mem.list_tasks(status="done")[0]["id"] == tid
    with pytest.raises(OwnershipError):
        mem.update_task_status("sales", tid, "failed")


def test_task_rejects_bad_status_and_kind(mem):
    tid = mem.create_task("email", "t")
    with pytest.raises(sqlite3.IntegrityError):
        mem.update_task_status("email", tid, "bogus")
    with pytest.raises(sqlite3.IntegrityError):
        mem.create_task("email", "t", kind="nope")


def test_fact_upsert_and_ownership(mem):
    mem.set_fact("email", "k", {"a": 1}, source="test")
    mem.set_fact("email", "k", "v2")
    assert mem.get_fact("k")["value"] == "v2"
    with pytest.raises(OwnershipError):
        mem.set_fact("sales", "k", "hijack")
    assert mem.get_fact("k")["value"] == "v2"
    assert mem.get_fact("missing") is None


def test_list_facts_prefix(mem):
    mem.set_fact("email", "email:thread:1:triage", "a")
    mem.set_fact("email", "other:1", "b")
    assert [f["key"] for f in mem.list_facts("email:")] == ["email:thread:1:triage"]


def test_decisions_are_append_only(mem):
    d = mem.add_decision(topic="t", options=["a", "b"], scores={"a": 5}, winner="a", reason="r")
    with pytest.raises(sqlite3.DatabaseError):
        mem.conn.execute("UPDATE decisions SET winner='b' WHERE id=?", (d,))
    with pytest.raises(sqlite3.DatabaseError):
        mem.conn.execute("DELETE FROM decisions WHERE id=?", (d,))
    # A user override is a new row
    o = mem.add_decision(topic="t", options=["a", "b"], scores={}, winner="b", reason="me",
                         decided_by="user", overrides_id=d)
    assert [x["id"] for x in mem.list_decisions()] == [d, o]


def test_decisions_reject_bad_decided_by(mem):
    with pytest.raises(sqlite3.IntegrityError):
        mem.add_decision(topic="t", options=[], scores={}, winner="a", reason="r", decided_by="bot")


def test_audit_log_append_only(mem):
    mem.audit("email", "gmail_create_draft", {"thread_id": "1"}, "ok")
    rows = mem.list_audit()
    assert rows[0]["tool"] == "gmail_create_draft" and rows[0]["ok"] == 1
    with pytest.raises(sqlite3.DatabaseError):
        mem.conn.execute("DELETE FROM audit_log")


def test_approvals_table_exists(mem):
    # Schema-only in Phase 1; flow is not built.
    mem.conn.execute("INSERT INTO approvals(agent,action,created_at) VALUES ('email','x','now')")
    assert mem.conn.execute("SELECT status FROM approvals").fetchone()["status"] == "pending"
