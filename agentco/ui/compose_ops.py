"""Backend side of Compose. The agent only returns {subject, body}; everything that touches Gmail,
validates input or enforces limits happens here, in plain code."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from agentco import attachments, config, net, recipients, versions
from agentco.digest import Item
from agentco.drafts import (MAX_DESCRIPTION, MAX_TOPIC, DraftSnapshot, clean_text_field, parse_to_field,
                            validate_composed)
from agentco.memory.store import Memory
import time


class ComposeError(Exception):
    """A problem with the request or the generated email. The message is safe to show (it is escaped)."""


def meta_key(tid: str) -> str:
    return f"compose:{tid}"


def compose_meta(store: Memory, tid: str) -> dict | None:
    f = store.get_fact(meta_key(tid))
    return json.loads(f["value"]) if f else None


def active_meta(store: Memory, tid: str) -> dict | None:
    m = compose_meta(store, tid)
    return m if m and m.get("status") == "active" else None


def recent_composes(store: Memory, limit: int = 10) -> list[dict]:
    """Active composed drafts, newest first, with their current subject."""
    out = []
    for f in reversed(store.list_facts("compose:")):
        m = json.loads(f["value"])
        if m.get("status") != "active":
            continue
        tid = f["key"].split(":", 1)[1]
        if store.conn.execute("SELECT 1 FROM approvals WHERE thread_id=? AND status='sent'", (tid,)).fetchone():
            continue                                    # already sent: it lives in the Sent tab
        last = versions.latest(store, tid)
        out.append({"thread_id": tid, "topic": m.get("topic", ""), "subject": (last or {}).get("subject", ""),
                    "to": (last or {}).get("to_addr", "")})
    return out[:limit]


def _generations_last_hour(store: Memory) -> int:
    since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
    return store.conn.execute("SELECT count(*) FROM facts WHERE key LIKE 'compose:%' AND created_at >= ?",
                              (since,)).fetchone()[0]


def check_inputs(to_raw: str, topic_raw: str, description_raw: str) -> tuple[list[str], str, str]:
    """Validate the three form fields. Raises ComposeError with a message safe to show."""
    try:
        to = parse_to_field(to_raw, config.MAX_RECIPIENTS)
    except ValueError as e:
        raise ComposeError(str(e)) from None
    if len(topic_raw or "") > MAX_TOPIC:
        raise ComposeError(f"The topic is too long (max {MAX_TOPIC} characters).")
    if len(description_raw or "") > MAX_DESCRIPTION:
        raise ComposeError(f"The description is too long (max {MAX_DESCRIPTION} characters).")
    topic = clean_text_field(topic_raw, MAX_TOPIC, multiline=False)
    description = clean_text_field(description_raw, MAX_DESCRIPTION, multiline=True)
    if not topic:
        raise ComposeError("Enter a topic.")
    if not description:
        raise ComposeError("Enter a description: what the email should say.")
    return to, topic, description


def load_attachments(store: Memory, ids: list[str]) -> list:
    """Library files the owner ticked on the Compose form -> AttachmentData (re-hashed, size-checked)."""
    out, seen = [], set()
    for raw in ids[:20]:
        if not str(raw).isdigit():
            raise ComposeError("Choose attachments from the list.")
        try:
            data = attachments.load(store, int(raw))
        except attachments.AttachmentError as e:
            raise ComposeError(str(e)) from None
        if data.sha256 not in seen:
            seen.add(data.sha256)
            out.append(data)
    try:
        attachments.check_total([], out)
    except attachments.AttachmentError as e:
        raise ComposeError(str(e)) from None
    return out


def generate(ctx, store: Memory, to: list[str], topic: str, description: str, files=()) -> str:
    """Run the compose agent, validate its output, create the Gmail draft (drafts.create, no threadId)
    addressed ONLY to `to`. Returns the draft's thread id. The agent never sees `to`."""
    import asyncio
    if _generations_last_hour(store) >= config.COMPOSE_MAX_PER_HOUR:
        raise ComposeError(f"Compose limit reached ({config.COMPOSE_MAX_PER_HOUR} emails per hour). Try again later.")
    try:
        out = asyncio.run(ctx.composer(topic, description))           # NOTE: no recipients passed
    except Exception as e:
        msg = net.describe(e)
        if net.error_kind(e):                                   # login / network: the plain message says what to do
            raise ComposeError(f"{msg} Nothing was created.") from None
        raise ComposeError(f"The compose agent failed ({msg}) Nothing was created.") from None
    try:
        if not isinstance(out, dict):
            raise ValueError("the agent did not return a subject and a body")
        subject, body = validate_composed(out.get("subject"), out.get("body"))
    except ValueError as e:
        raise ComposeError(f"The generated email was rejected: {e}. Nothing was created.") from None
    return create_composed_draft(ctx, store, to, subject, body, files, topic, description, entered=True)


def create_composed_draft(ctx, store: Memory, to: list[str], subject: str, body: str, files, topic: str,
                          description: str, *, entered: bool) -> str:
    """Create ONE composed Gmail draft addressed only to `to` and register it like any composed email (preview, edit,
    Review & approve). `entered=False` = the address did not come from you typing it (e.g. a job description), so the
    approve screen asks you to type it before anything can be sent."""
    extra = {"attachments": list(files)} if files else {}                # chosen by the owner, never the agent
    draft_id = ctx.gmail.create_standalone_draft(", ".join(to), subject, body, **extra)
    snap = DraftSnapshot.from_gmail(ctx.gmail.get_draft(draft_id))
    if (snap.recipients != to or snap.cc or snap.bcc
            or sorted(a.sha256 for a in snap.attachments) != sorted(f.sha256 for f in files)):                   # belt and braces: never keep a draft that differs
        try:
            ctx.gmail.delete_draft(draft_id)
        finally:
            raise ComposeError("The created draft did not match the recipients you entered, so it was deleted.")
    tid = snap.thread_id
    store.set_fact("user", meta_key(tid), {"topic": topic, "description": description, "status": "active"},
                   source="compose")
    store.set_fact("user", f"email:thread:{tid}:draft", {"draft_id": draft_id}, source="compose")
    versions.record(store, snap, "agent")
    if entered:
        recipients.set_entered(store, draft_id, tid, {"to": to, "cc": [], "bcc": []}, "compose")   # typed in the form
    ctx.draft_sync[tid] = time.monotonic()
    store.audit("user", "ui.compose", {"thread_id": tid, "recipients": to, "topic": topic},
                "draft created (not sent)")
    return tid


async def rewrite(ctx, store: Memory, tid: str, instruction: str) -> None:
    """Regenerate a composed draft: the agent returns a new subject + body, which are validated and
    written to the existing Gmail draft. To/Cc/Bcc and threading are untouched."""
    meta = active_meta(store, tid)
    f = store.get_fact(f"email:thread:{tid}:draft")
    if not meta or not f:
        raise RuntimeError("this composed draft no longer exists")
    draft_id = json.loads(f["value"])["draft_id"]
    cur = ctx.gmail.get_draft(draft_id)
    out = await ctx.compose_rewriter(meta["topic"], meta["description"],
                                     {"subject": cur["subject"], "body": cur["body"]}, instruction)
    try:
        if not isinstance(out, dict):
            raise ValueError("the agent did not return a subject and a body")
        subject, body = validate_composed(out.get("subject"), out.get("body"))
    except ValueError as e:
        raise RuntimeError(f"The regenerated email was rejected: {e}") from None
    ctx.gmail.update_draft(draft_id, to=cur["to"], cc=cur["cc"], subject=subject, body=body)


def panel_card(ctx, store: Memory, tid: str, budget: list[int] | None = None) -> dict:
    """Reuse the reply-card view-model (job state, approval state, cached/synced draft, placeholders)."""
    from agentco.ui.replies import card_for
    meta = active_meta(store, tid) or {}
    item = Item(task_id=0, thread_id=tid, subject="", sender="", sender_name="", action_type="reply",
                deadline=None, urgency="low", summary=meta.get("topic", ""), draft_id=None)
    card = card_for(ctx, store, item, budget)
    card["topic"] = meta.get("topic", "")
    return card
