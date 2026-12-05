"""Outreach actions that combine the rules, the writer and the EXISTING compose pipeline. Nothing here sends: an email
becomes an ordinary composed Gmail draft that you review and approve like any other (typed address confirmation,
30-second Undo, the sending switch). The writer never receives an email address."""
from __future__ import annotations

from agentco import config
from agentco.drafts import parse_to_field, validate_composed
from agentco.memory.store import Memory
from agentco.outreach import checks
from agentco.outreach import store as ostore
from agentco.outreach.store import OutreachError

APPLIED_STATUSES = ("applied", "interview")


def listing_row(store: Memory, listing_id: int) -> dict | None:
    r = store.conn.execute("SELECT * FROM job_listings WHERE id=?", (listing_id,)).fetchone()
    return dict(r) if r else None


def has_applied(row: dict) -> bool:
    return row.get("status") in APPLIED_STATUSES


def writer_listing(row: dict) -> dict:
    """What the writer may see about the listing (all of it is untrusted text)."""
    return {k: row.get(k) or "" for k in ("title", "company", "location", "experience_text", "description")}


def writer_contact(contact: dict) -> dict:
    """What the writer may see about the person: never the email address or the LinkedIn link."""
    return {k: contact.get(k) or "" for k in ("name", "title", "company")}


def prepare(store: Memory, cid: int, listing_id: int) -> tuple[dict, dict, str, str]:
    """Check every rule BEFORE the writer runs. -> (contact, listing row, kind, previous text)."""
    contact = ostore.get_contact(store, cid)
    row = listing_row(store, listing_id)
    if not contact or not row:
        raise OutreachError("That contact or listing no longer exists.")
    kind = ostore.next_kind(store, contact, listing_id)
    reason = ostore.block_reason(store, contact, listing_id, kind)
    if reason:
        raise OutreachError(reason)
    previous = ""
    if kind == "follow_up":
        previous = (ostore.first_sent(store, cid) or {}).get("body", "")
    return contact, row, kind, previous


async def generate(store: Memory, writer, profile_text: str, cid: int, listing_id: int) -> tuple[list[int] | None, list[str]]:
    contact, row, kind, previous = prepare(store, cid, listing_id)
    out, problems = await checks.write_checked(writer, profile_text, writer_listing(row), writer_contact(contact),
                                               applied=has_applied(row), kind=kind, previous=previous)
    if not out:
        ostore.event(store, "generate_failed", contact_id=cid, note="; ".join(problems)[:300])
        return None, problems
    contact, row, kind, previous = prepare(store, cid, listing_id)       # the rules again: time passed while writing
    return ostore.save_generated(store, cid, listing_id, kind, out), []


def create_email_draft(ctx, store: Memory, mid: int) -> str:
    """Your click on 'Create email draft'. Every rule is checked again here; the draft goes through the existing compose
    pipeline with entered=False, so the approve screen makes you type the (new) address before anything is sent."""
    from agentco.ui import compose_ops
    m = ostore.get_message(store, mid)
    if not m or m["channel"] != "email" or m["status"] != "draft":
        raise OutreachError("Only an email draft that is not in Gmail yet can be turned into a Gmail draft.")
    contact = ostore.get_contact(store, m["contact_id"])
    if not contact["email"]:
        raise OutreachError("Add this person's email address first (or use the LinkedIn note).")
    reason = ostore.block_reason(store, contact, m["listing_id"], m["kind"], exclude=mid)
    if reason:
        raise OutreachError(reason)
    if store.conn.execute("SELECT 1 FROM outreach_messages WHERE contact_id=? AND status='queued'",
                          (contact["id"],)).fetchone():
        raise OutreachError("An email to this person is already waiting in Gmail. Send or discard it first.")
    ostore.check_daily_cap(store)
    try:
        to = parse_to_field(contact["email"], 1)
        subject, body = validate_composed(m["subject"], m["body"])
    except ValueError as e:
        raise OutreachError(f"The email cannot be drafted: {e}.") from None
    row = listing_row(store, m["listing_id"]) or {}
    topic = " ".join(f"Outreach: {row.get('title', '')} at {row.get('company', '')}".split())[:120]
    try:
        tid = compose_ops.create_composed_draft(ctx, store, to, subject, body, [], topic=topic,
                                                description="Outreach email written in the Reach out panel", entered=False)
    except compose_ops.ComposeError as e:
        raise OutreachError(str(e)) from None
    ostore.mark_queued(store, mid, tid)
    store.audit("user", "outreach.email_draft", {"message_id": mid, "thread_id": tid},
                f"Gmail draft created (not sent); {ostore.emails_drafted_last_day(store)}/{config.OUTREACH_MAX_PER_DAY} today")
    return tid
