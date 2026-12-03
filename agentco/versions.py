"""Draft version history (UI side). Records what the reply draft looked like at each step."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from agentco.drafts import DraftSnapshot
from agentco.memory.store import Memory

SOURCE_LABELS = {"agent": "Agent draft", "regenerate": "Regenerated", "edit": "Edited by you",
                 "restore": "Restored", "gmail": "Edited in Gmail"}


def record(store: Memory, snap: DraftSnapshot, source: str, instruction: str | None = None) -> int | None:
    """Append a version unless the latest one for this thread already has exactly this content.
    Also remembers which attachments the draft has (names, sizes, hashes) for display."""
    store.conn.execute(
        "INSERT INTO draft_attachments(draft_id,items_json,updated_at) VALUES (?,?,?) "
        "ON CONFLICT(draft_id) DO UPDATE SET items_json=excluded.items_json, updated_at=excluded.updated_at",
        (snap.draft_id, json.dumps(snap.attachment_dicts), datetime.now(timezone.utc).isoformat(timespec="seconds")))
    last = latest(store, snap.thread_id)
    if last and last["content_hash"] == snap.content_hash:
        return None
    cur = store.conn.execute(
        "INSERT INTO draft_versions(thread_id,draft_id,to_addr,cc,subject,body,content_hash,source,instruction,created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (snap.thread_id, snap.draft_id, snap.to, snap.cc, snap.subject, snap.body, snap.content_hash, source,
         instruction, datetime.now(timezone.utc).isoformat(timespec="seconds")))
    store.conn.commit()
    return cur.lastrowid


def cached_attachments(store: Memory, draft_id: str) -> list[dict]:
    row = store.conn.execute("SELECT items_json FROM draft_attachments WHERE draft_id=?", (draft_id,)).fetchone()
    return json.loads(row["items_json"]) if row else []


def latest(store: Memory, thread_id: str) -> dict | None:
    row = store.conn.execute(
        "SELECT * FROM draft_versions WHERE thread_id=? ORDER BY id DESC LIMIT 1", (thread_id,)).fetchone()
    return dict(row) if row else None


def get(store: Memory, version_id: int) -> dict | None:
    row = store.conn.execute("SELECT * FROM draft_versions WHERE id=?", (version_id,)).fetchone()
    return dict(row) if row else None


def history(store: Memory, thread_id: str, limit: int = 20) -> list[dict]:
    """Newest first, each with a per-thread number (v1 is the oldest)."""
    rows = [dict(r) for r in store.conn.execute(
        "SELECT * FROM draft_versions WHERE thread_id=? ORDER BY id", (thread_id,))]
    for i, r in enumerate(rows, start=1):
        r["number"] = i
        r["label"] = SOURCE_LABELS.get(r["source"], r["source"])
    rows.reverse()
    return rows[:limit]
