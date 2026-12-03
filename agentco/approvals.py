"""Approval records and the send state machine. Pure database logic: no Gmail, no sending.

    approve  -> PENDING  (execute_at = now + delay; the DB allows only ONE pending/sending row)
    PENDING  -> CANCELLED   Undo, or server restart
    PENDING  -> SENDING     the timer fires and atomically claims the row
    SENDING  -> DRYRUN | SENT | FAILED | BLOCKED     decided by agentco.sender
    SENDING at restart -> FAILED   (outcome unknown, never retried)
    (user rejects a draft) -> REJECTED
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from agentco.memory.store import Memory

IN_FLIGHT = ("pending", "sending")


class PendingExists(Exception):
    """Another send is already pending or sending."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(d: datetime) -> str:
    return d.isoformat(timespec="milliseconds")


def create_pending(store: Memory, *, thread_id: str, draft_id: str, content_hash: str,
                   meta: dict, delay_seconds: float, confirmed: list[str] | None = None,
                   action: str = "send_draft") -> int:
    now = _now()
    try:
        cur = store.conn.execute(
            "INSERT INTO approvals(agent,action,payload_json,status,created_at,thread_id,draft_id,"
            "content_hash,execute_at,confirmed_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("user", action, json.dumps(meta), "pending", _iso(now), thread_id, draft_id,
             content_hash, _iso(now + timedelta(seconds=delay_seconds)), json.dumps(confirmed or [])))
    except sqlite3.IntegrityError as e:
        if "ux_one_inflight_send" in str(e) or "UNIQUE" in str(e):
            raise PendingExists("another send is already pending") from e
        raise
    store.conn.commit()
    store.audit("user", "approval.pending", {"approval_id": cur.lastrowid, "thread_id": thread_id,
                                             "hash": content_hash[:12]}, "pending")
    return cur.lastrowid


def get(store: Memory, approval_id: int) -> dict | None:
    row = store.conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
    return dict(row) if row else None


def latest_for_thread(store: Memory, thread_id: str) -> dict | None:
    row = store.conn.execute(
        "SELECT * FROM approvals WHERE thread_id=? ORDER BY id DESC LIMIT 1", (thread_id,)).fetchone()
    return dict(row) if row else None


def _transition(store: Memory, approval_id: int, from_status: str, to_status: str, *,
                error: str | None = None, sent_message_id: str | None = None,
                require_due: bool = False) -> bool:
    """Atomic compare-and-set. Returns True only for the caller that wins the race."""
    sql = ("UPDATE approvals SET status=?, resolved_at=?, error=COALESCE(?, error), "
           "sent_message_id=COALESCE(?, sent_message_id) WHERE id=? AND status=?")
    args = [to_status, _iso(_now()), error, sent_message_id, approval_id, from_status]
    if require_due:
        sql += " AND execute_at <= ?"
        args.append(_iso(_now()))
    cur = store.conn.execute(sql, args)
    store.conn.commit()
    ok = cur.rowcount == 1
    if ok:
        store.audit("user", f"approval.{to_status}", {"approval_id": approval_id}, error or to_status)
    return ok


def cancel(store: Memory, approval_id: int, reason: str = "undone by user") -> bool:
    return _transition(store, approval_id, "pending", "cancelled", error=reason)


def claim_for_send(store: Memory, approval_id: int) -> bool:
    """PENDING -> SENDING, only once the countdown has elapsed and nobody cancelled it."""
    return _transition(store, approval_id, "pending", "sending", require_due=True)


def finish(store: Memory, approval_id: int, status: str, *, error: str | None = None,
           sent_message_id: str | None = None) -> bool:
    if status not in ("sent", "dryrun", "failed", "blocked", "cancelled"):
        raise ValueError(status)
    return _transition(store, approval_id, "sending", status, error=error,
                       sent_message_id=sent_message_id)


def reject(store: Memory, *, thread_id: str, draft_id: str) -> int:
    now = _iso(_now())
    cur = store.conn.execute(
        "INSERT INTO approvals(agent,action,status,created_at,resolved_at,thread_id,draft_id)"
        " VALUES ('user','send_draft','rejected',?,?,?,?)", (now, now, thread_id, draft_id))
    store.conn.commit()
    store.audit("user", "approval.rejected", {"thread_id": thread_id, "draft_id": draft_id}, "rejected")
    return cur.lastrowid


def recover_on_startup(store: Memory) -> dict:
    """Run once when the server starts. A send that was pending when the process died is
    CANCELLED (never executed); one that was mid-send is FAILED (outcome unknown, never retried)."""
    now = _iso(_now())
    c = store.conn.execute(
        "UPDATE approvals SET status='cancelled', resolved_at=?, error='server restarted before send'"
        " WHERE status='pending'", (now,)).rowcount
    f = store.conn.execute(
        "UPDATE approvals SET status='failed', resolved_at=?,"
        " error='server stopped mid-send; outcome unknown, check the Sent folder; not retried'"
        " WHERE status='sending'", (now,)).rowcount
    store.conn.commit()
    if c or f:
        store.audit("system", "approval.recovered", {"cancelled": c, "failed": f}, "startup recovery")
    return {"cancelled": c, "failed": f}


def remaining_seconds(approval: dict) -> float:
    if approval["status"] != "pending" or not approval.get("execute_at"):
        return 0.0
    return max(0.0, (datetime.fromisoformat(approval["execute_at"]) - _now()).total_seconds())


def update_payload(store: Memory, approval_id: int, extra: dict) -> None:
    row = store.conn.execute("SELECT payload_json FROM approvals WHERE id=?", (approval_id,)).fetchone()
    data = json.loads(row["payload_json"] or "{}") if row else {}
    data.update(extra)
    store.conn.execute("UPDATE approvals SET payload_json=? WHERE id=?", (json.dumps(data), approval_id))
    store.conn.commit()


def cancel_all_pending(store: Memory, reason: str) -> list[int]:
    """Cancel every PENDING send (used by 'Disable sending now'). SENDING rows are never touched."""
    ids = [r["id"] for r in store.conn.execute("SELECT id FROM approvals WHERE status='pending'")]
    return [i for i in ids if cancel(store, i, reason)]


def count_recent(store: Memory, statuses: tuple[str, ...], since: datetime) -> int:
    """Rows that reached one of `statuses` at/after `since` (resolved_at is UTC ISO, so string order works)."""
    q = ",".join("?" for _ in statuses)
    return store.conn.execute(
        f"SELECT count(*) FROM approvals WHERE status IN ({q}) AND resolved_at >= ?",
        (*statuses, _iso(since))).fetchone()[0]


def history_for_thread(store: Memory, thread_id: str, limit: int = 6) -> list[dict]:
    rows = store.conn.execute(
        "SELECT * FROM approvals WHERE thread_id=? ORDER BY id DESC LIMIT ?", (thread_id, limit)).fetchall()
    return [dict(r) for r in rows]


def any_inflight(store: Memory) -> bool:
    """True if ANY send (any thread) is pending or sending. The DB's unique index is the real guard."""
    return store.conn.execute(
        "SELECT 1 FROM approvals WHERE status IN ('pending','sending') LIMIT 1").fetchone() is not None
