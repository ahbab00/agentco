"""Recipients the owner entered through the app, stored per draft. Pure database logic.

What counts as "entered through the app": Compose's To (and Cc), and an address the owner TYPED into a
To/Cc/Bcc field of an editor. An address that merely came along from the draft (an agent-written reply
to a Reply-To address, something added in Gmail) is NOT app-entered, so saving a body edit does not
quietly trust recipients nobody typed.

Only server-side code writes this table (the compose, save and restore routes). It is never written
from an approval request, and no agent tool can reach it.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from agentco.drafts import parse_addresses
from agentco.memory.store import Memory

FIELDS = ("to", "cc", "bcc")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get(store: Memory, draft_id: str) -> dict | None:
    """{'to': [...], 'cc': [...], 'bcc': [...]} or None when nothing is stored for this draft."""
    row = store.conn.execute("SELECT * FROM entered_recipients WHERE draft_id=?", (draft_id,)).fetchone()
    if not row:
        return None
    return {"to": json.loads(row["to_json"]), "cc": json.loads(row["cc_json"]), "bcc": json.loads(row["bcc_json"])}


def set_entered(store: Memory, draft_id: str, thread_id: str, entered: dict, source: str) -> None:
    clean = {f: sorted({a.strip().lower() for a in entered.get(f, []) if a.strip()}) for f in FIELDS}
    store.conn.execute(
        "INSERT INTO entered_recipients(draft_id,thread_id,to_json,cc_json,bcc_json,source,updated_at) "
        "VALUES (?,?,?,?,?,?,?) ON CONFLICT(draft_id) DO UPDATE SET thread_id=excluded.thread_id, "
        "to_json=excluded.to_json, cc_json=excluded.cc_json, bcc_json=excluded.bcc_json, "
        "source=excluded.source, updated_at=excluded.updated_at",
        (draft_id, thread_id, json.dumps(clean["to"]), json.dumps(clean["cc"]), json.dumps(clean["bcc"]),
         source, _now()))
    store.conn.commit()
    store.audit("user", "recipients.entered", {"draft_id": draft_id, **clean}, f"recorded via {source}")


def merge_entered(previous: dict | None, current: dict, submitted: dict) -> dict:
    """Provenance-preserving update used when the owner saves recipients in an editor.

    previous  : the stored app-entered list for this draft (or None)
    current   : the draft's recipients per field BEFORE this save (as in Gmail)
    submitted : the recipients per field in the saved form

    An address becomes app-entered only if the owner typed it into that field (it was not already
    there), or it was already app-entered in that field and is still present. Addresses carried over
    from the draft untouched keep whatever status they had.
    """
    out = {}
    for f in FIELDS:
        prev, cur, sub = set((previous or {}).get(f, [])), set(current.get(f, [])), set(submitted.get(f, []))
        out[f] = sorted((sub - cur) | (sub & cur & prev))
    return out


def by_field(snap) -> dict:
    return {"to": parse_addresses(snap.to), "cc": parse_addresses(snap.cc), "bcc": parse_addresses(snap.bcc)}


def previously_sent(store: Memory) -> set[str]:
    """Every address an email was actually SENT to (to/cc/bcc of sent approvals). Informational: used
    for the 'New recipient' badge."""
    out: set[str] = set()
    for r in store.conn.execute("SELECT payload_json FROM approvals WHERE status='sent'"):
        meta = json.loads(r["payload_json"] or "{}")
        for f in FIELDS:
            out.update(parse_addresses(meta.get(f, "") or ""))
    return out
