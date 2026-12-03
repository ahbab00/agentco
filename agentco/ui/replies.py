"""View-models for the Replies tab: one card per open thread whose action is 'reply'."""
from __future__ import annotations

import time
from datetime import datetime

from agentco import approvals, net, versions
from agentco.digest import URGENCY_RANK, Item, countdown_text, fmt_deadline, load_items, parse_deadline
from agentco.drafts import DraftSnapshot, find_placeholders
from agentco.memory.store import Memory
from agentco.ui import views

SYNC_TTL = 60.0        # seconds a Gmail draft read is trusted before the card re-reads it
SYNC_BUDGET = 25       # max Gmail draft reads when the Replies page loads


def reply_items(store: Memory, now: datetime | None = None) -> list[Item]:
    """Open (not closed, not snoozed) tasks whose triage action_type is 'reply', most urgent first."""
    answered = {r["thread_id"] for r in store.conn.execute("SELECT DISTINCT thread_id FROM approvals WHERE status='sent'")}
    items = [i for i in load_items(store, now) if i.action_type == "reply" and i.thread_id not in answered]
    items.sort(key=lambda i: (URGENCY_RANK.get(i.urgency, 2), parse_deadline(i.deadline) is None,
                              parse_deadline(i.deadline) or datetime.max, -i.task_id))
    return items


def reply_item_for(store: Memory, thread_id: str) -> Item | None:
    return next((i for i in reply_items(store) if i.thread_id == thread_id), None)


def item_with_send_history(store: Memory, thread_id: str) -> Item | None:
    """A thread that has left the open-replies list (e.g. it was just sent) but still has a send record:
    rebuild a card item from its triage facts so the card can keep showing the result of the send."""
    import json
    from email.utils import parseaddr
    if not approvals.latest_for_thread(store, thread_id):
        return None
    f = store.get_fact(f"email:thread:{thread_id}:triage")
    if not f:
        return None
    raw = json.loads(f["value"])
    task = next((t for t in store.list_tasks(owner="email") if t["ref"] == f"email:thread:{thread_id}"), None)
    name, addr = parseaddr(raw.get("from", ""))
    return Item(task_id=task["id"] if task else 0, thread_id=thread_id, subject=raw.get("subject", ""),
                sender=addr.lower(), sender_name=name or addr, action_type="reply", deadline=None, urgency="low",
                summary=raw.get("summary", ""), draft_id=None)


def card_for(ctx, store: Memory, item: Item, budget: list[int] | None = None) -> dict:
    """Everything one card shows. Reads Gmail only when the cached version is stale (budgeted)."""
    import json
    tid = item.thread_id
    with ctx.jobs_lock:
        job = dict(ctx.jobs.get(tid) or {}) or None
    approval = views.approval_view(approvals.latest_for_thread(store, tid))
    inflight = bool(approval and approval["inflight"])
    card = {
        "thread_id": tid, "task_id": item.task_id, "subject": item.subject, "sender_name": item.sender_name,
        "sender": item.sender, "summary": item.summary, "urgency": item.urgency, "relevance": item.relevance,
        "deadline_text": fmt_deadline(item.deadline), "deadline_rel": countdown_text(item.deadline),
        "state": "no_draft", "job_kind": (job or {}).get("kind", "draft"), "error": None, "warning": None,
        "draft": None, "placeholders": [], "needs_input": False, "approval": approval, "inflight": inflight,
        **views.poll_info(approval, "card", ctx.send_delay),
        "versions_count": len(versions.history(store, tid)), "send_delay": ctx.send_delay,
        "sending_on": ctx.switch.enabled(),
    }
    if approval and approval["status"] == "sent":        # drafts.send consumed the Gmail draft: show the result
        return {**card, "state": "sent"}
    if job and job["status"] == "running":
        return {**card, "state": "job_running", "poll": True, "poll_url": f"/thread/{tid}/card",
                "poll_kind": "job", "poll_max": 240}
    if job and job["status"] == "error":
        card["error"] = job["error"]
    fact = store.get_fact(f"email:thread:{tid}:draft")
    if not fact:
        return card
    draft_id = json.loads(fact["value"]).get("draft_id")
    last = versions.latest(store, tid)
    fresh = bool(last and last["draft_id"] == draft_id and time.monotonic() - ctx.draft_sync.get(tid, 0) < SYNC_TTL)
    snap = None
    if not fresh and (budget is None or budget[0] > 0):
        if budget is not None:
            budget[0] -= 1
        try:
            snap = DraftSnapshot.from_gmail(ctx.gmail.get_draft(draft_id))
            versions.record(store, snap, "agent" if last is None else "gmail")
            ctx.draft_sync[tid] = time.monotonic()
        except Exception as e:
            card["warning"] = f"Could not read the draft from Gmail ({net.describe(e)}) Showing the last saved version."
    if snap is not None:
        d = {"to": snap.to, "cc": snap.cc, "bcc": snap.bcc, "subject": snap.subject, "body": snap.body,
             "base_hash": snap.content_hash, "attachments": views.attachment_rows(snap.attachment_dicts)}
    elif last:
        d = {"to": last["to_addr"], "cc": last["cc"], "bcc": "", "subject": last["subject"], "body": last["body"],
             "base_hash": last["content_hash"],
             "attachments": views.attachment_rows(versions.cached_attachments(store, draft_id))}
    else:
        return {**card, "state": "draft", "warning": card["warning"] or "The draft has not been loaded yet."}
    card.update(state="draft", draft={**d, "draft_id": draft_id},
                placeholders=find_placeholders(d["subject"], d["body"]))
    card["needs_input"] = bool(card["placeholders"])
    card["versions_count"] = len(versions.history(store, tid))      # after the sync above may have added one
    return card
