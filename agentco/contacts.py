"""confirmed_contacts: addresses the owner explicitly typed to confirm. Pure database logic."""
from __future__ import annotations

from datetime import datetime, timezone

from agentco.memory.store import Memory


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def known_addresses(store: Memory) -> set[str]:
    return {r["address"] for r in store.conn.execute("SELECT address FROM confirmed_contacts")}


def confirm(store: Memory, address: str) -> None:
    """Remember an address the owner typed to confirm."""
    addr = address.strip().lower()
    if not addr or "@" not in addr:
        raise ValueError("not an email address")
    now = _now()
    store.conn.execute(
        "INSERT INTO confirmed_contacts(address, first_confirmed, last_confirmed) VALUES (?,?,?) "
        "ON CONFLICT(address) DO UPDATE SET last_confirmed=excluded.last_confirmed, "
        "times_confirmed=times_confirmed+1", (addr, now, now))
    store.conn.commit()


def list_contacts(store: Memory) -> list[dict]:
    return [dict(r) for r in store.conn.execute("SELECT * FROM confirmed_contacts ORDER BY last_confirmed DESC")]
