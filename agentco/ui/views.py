"""View-models for the UI. Reuses digest.py / store; no HTML, no escaping decisions here."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from agentco import approvals, net, versions
from agentco.agents.email.triage_model import ACTION_LABELS, CATEGORIES, normalize_triage
from agentco.digest import countdown_text, digest_view, fmt_deadline, parse_deadline
from agentco.drafts import DraftSnapshot
from agentco.memory.store import Memory

THREAD_ID_RE = re.compile(r"^[0-9a-f]{8,32}$")
NOISE_FILTERS = ["newsletter_noise", "fyi", "waiting_on_others"]


def digest_page(store: Memory, *, hide_overdue: bool = False, now: datetime | None = None) -> dict:
    return digest_view(store, now=now, hide_overdue=hide_overdue)


KIND_LABELS = {"reply": "Reply", "compose": "Composed", "selftest": "Self-test"}


def human_size(n: int) -> str:
    return f"{n} B" if n < 1024 else (f"{n / 1024:.0f} KB" if n < 1024 * 1024 else f"{n / (1024 * 1024):.1f} MB")


def attachment_rows(items: list[dict]) -> list[dict]:
    """Display rows for a draft's attachments: name, size, type, short hash. Never any file content."""
    return [{"filename": a["filename"], "mime": a.get("mime", ""), "size": a.get("size", 0),
             "size_text": human_size(int(a.get("size", 0))), "sha256": a["sha256"], "short": a["sha256"][:12]}
            for a in items or []]


def sent_page(store: Memory, limit: int = 300) -> list[dict]:
    """Every email the app sent (plus sends whose outcome is unknown), newest first. Everything shown
    comes from the snapshot stored at approval time, so it is still here after Gmail consumed the draft."""
    rows = store.conn.execute(
        "SELECT * FROM approvals WHERE status IN ('sent','failed') AND action IN ('send_draft','send_compose') "
        "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        a = approval_view(dict(r))
        m = a["meta"]
        kind = m.get("kind") or ("compose" if a["action"] == "send_compose" else "reply")
        out.append({"id": a["id"], "when": a["when"], "status": a["status"], "kind": kind,
                    "kind_label": KIND_LABELS.get(kind, kind), "to": m.get("to", ""), "cc": m.get("cc", ""),
                    "bcc": m.get("bcc", ""), "subject": m.get("subject", ""), "body": m.get("body"),
                    "attachments": attachment_rows(m.get("attachments") or []),
                    "message_id": a.get("sent_message_id") or "", "sent_check": m.get("sent_check", ""),
                    "error": a.get("error") or "", "thread_id": a["thread_id"]})
    return out


def drafts_page(store: Memory) -> list[dict]:
    """ALL drafts the app knows about: reply drafts and composed drafts, with status and actions.
    Built from the database only (no Gmail calls): the latest saved version supplies the text."""
    from agentco.drafts import find_placeholders
    from agentco.ui import compose_ops
    from agentco.ui.replies import reply_items

    reply_open = {i.thread_id for i in reply_items(store)}
    triage = {f["key"].split(":")[2]: json.loads(f["value"]) for f in store.list_facts("email:thread:")
              if f["key"].endswith(":triage")}
    rows, seen = [], set()
    for f in store.list_facts("email:thread:"):
        if not f["key"].endswith(":draft"):
            continue
        tid = f["key"].split(":")[2]
        seen.add(tid)
        cmeta = compose_ops.compose_meta(store, tid)
        kind = "compose" if cmeta else "reply"
        last = versions.latest(store, tid)
        tri = triage.get(tid, {})
        appr = approvals.latest_for_thread(store, tid)
        ph = find_placeholders(last["subject"], last["body"]) if last else []
        if cmeta and cmeta.get("status") == "discarded":
            status, label = "discarded", "Discarded"
        elif appr and appr["status"] == "sent":
            status, label = "sent", "Sent"
        elif appr and appr["status"] in approvals.IN_FLIGHT:
            status, label = "pending", "Pending approval"
        elif ph:
            status, label = "needs_input", "Needs your input"
        elif appr and appr["status"] in ("blocked", "failed"):
            status, label = appr["status"], "Send " + appr["status"]
        else:
            status, label = "draft", "Draft"
        live = status not in ("discarded",)
        editable = status not in ("discarded", "sent")
        if kind == "compose":
            open_url = f"/compose/{tid}" if live else ""
            edit_url = f"/compose/{tid}#card-{tid}" if editable else ""
        else:
            open_url = f"/thread/{tid}"
            edit_url = ((f"/replies#card-{tid}" if tid in reply_open else f"/thread/{tid}#draft-panel")
                        if editable else "")
        rows.append({"thread_id": tid, "kind": kind, "kind_label": "Composed" if kind == "compose" else "Reply",
                     "subject": (last or {}).get("subject") or tri.get("subject") or (cmeta or {}).get("topic", ""),
                     "to": (last or {}).get("to_addr") or tri.get("from", ""),
                     "note": (cmeta or {}).get("topic", "") if cmeta else tri.get("summary", ""),
                     "status": status, "status_label": label, "placeholders": ph,
                     "updated": local_when(last["created_at"]) if last else "",
                     "open_url": open_url, "edit_url": edit_url,
                     "can_discard": status in ("draft", "needs_input", "blocked", "failed"),
                     "sort": (last or {}).get("id", 0) or f["id"]})
    for f in store.list_facts("draft:discarded:"):     # reply drafts that were discarded (no draft fact left)
        tid = f["key"].split(":", 2)[2]
        if tid in seen:
            continue
        v = json.loads(f["value"])
        rows.append({"thread_id": tid, "kind": "reply", "kind_label": "Reply",
                     "subject": v.get("subject") or triage.get(tid, {}).get("subject", ""), "to": v.get("to", ""),
                     "note": "", "status": "discarded", "status_label": "Discarded", "placeholders": [],
                     "updated": "", "open_url": f"/thread/{tid}", "edit_url": "", "can_discard": False,
                     "sort": f["id"]})
    rows.sort(key=lambda r: r["sort"], reverse=True)
    return rows[:300]


def audit_page(store: Memory, limit: int = 100) -> list[dict]:
    return store.list_audit(limit)


# ---- thread lists (tabs) -----------------------------------------------------------------
def override_key(tid: str) -> str:
    return f"email:thread:{tid}:category_override"


def effective_category(store: Memory, tid: str, triage_category: str) -> str:
    f = store.get_fact(override_key(tid))
    return json.loads(f["value"])["category"] if f else triage_category


def all_threads(store: Memory) -> list[dict]:
    """Every triaged thread (newest first) with its effective category, draft and task state."""
    overrides = {f["key"]: json.loads(f["value"])["category"]
                 for f in store.list_facts("email:thread:") if f["key"].endswith(":category_override")}
    drafts = {f["key"].split(":")[2] for f in store.list_facts("email:thread:")
              if f["key"].endswith(":draft")}
    tasks = {t["ref"]: t for t in store.list_tasks(owner="email") if t["ref"]}
    last_approval: dict[str, str] = {}
    for r in store.conn.execute("SELECT thread_id, status FROM approvals WHERE thread_id IS NOT NULL ORDER BY id"):
        last_approval[r["thread_id"]] = r["status"]
    rows = []
    for f in reversed(store.list_facts("email:thread:")):
        if not f["key"].endswith(":triage"):
            continue
        tid = f["key"].split(":")[2]
        raw = json.loads(f["value"])
        tri = normalize_triage(raw)
        task = tasks.get(f"email:thread:{tid}")
        rows.append({
            "thread_id": tid, "subject": raw.get("subject", "(no subject)"), "sender": raw.get("from", ""),
            "summary": tri["summary"], "category": overrides.get(override_key(tid), tri["category"]),
            "original_category": tri["category"], "corrected": override_key(tid) in overrides,
            "action_label": ACTION_LABELS[tri["action_type"]], "has_draft": tid in drafts,
            "approval_status": last_approval.get(tid, ""), "task": task,
        })
    return rows


def thread_list(store: Memory, kind: str, *, noise_filter: str = "") -> dict:
    rows = all_threads(store)
    if kind == "drafts":
        rows = [r for r in rows if r["has_draft"]]
    elif kind == "job_alert":
        rows = [r for r in rows if r["category"] == "job_alert"]
    elif kind == "noise":
        allowed = [noise_filter] if noise_filter in NOISE_FILTERS else ["newsletter_noise"]
        rows = [r for r in rows if r["category"] in allowed]
    return {"rows": rows[:300], "total": len(rows), "noise_filter": noise_filter or "newsletter_noise"}


REASON_LABELS = {"done": "Done", "not_relevant": "Not relevant", "recategorized": "Moved to another category",
                "not_needed": "Reply not needed"}


def local_when(iso: str) -> str:
    """UTC ISO string -> 'Mon 23 Nov 9:00' in the server's local time."""
    d = parse_deadline(iso)
    if d is None:
        return iso
    local = d.replace(tzinfo=timezone.utc).astimezone()
    return f"{local:%a} {local.day} {local:%b} {local.hour}:{local:%M}"


TERMINAL = ("sent", "dryrun", "failed", "blocked", "cancelled", "rejected")
POLL_GRACE = 120          # seconds of polling allowed on top of the countdown before we stop and say so


def approval_view(a: dict | None) -> dict | None:
    """An approvals row plus everything a template needs to render ANY of its states from the database."""
    if not a:
        return None
    return {**a, "remaining": int(-(-approvals.remaining_seconds(a) // 1)),
            "meta": json.loads(a["payload_json"] or "{}"),
            "when": local_when(a["resolved_at"] or a["created_at"]),
            "inflight": a["status"] in approvals.IN_FLIGHT, "terminal": a["status"] in TERMINAL}


def poll_info(approval: dict | None, view: str, send_delay: float) -> dict:
    """Polling is needed ONLY while a send is in flight (pending OR sending). Every terminal state
    (sent, dryrun, failed, blocked, cancelled, rejected) returns poll=False, so polling stops."""
    if approval and approval["status"] in approvals.IN_FLIGHT:
        return {"poll": True, "poll_url": f"/send/{approval['id']}/status?view={view}", "poll_kind": "send",
                "poll_max": int(send_delay) + POLL_GRACE}
    return {"poll": False, "poll_url": "", "poll_kind": "", "poll_max": 0}


def closed_page(store: Memory, now: datetime | None = None) -> dict:
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None)
    by_ref = {r["thread_id"]: r for r in all_threads(store)}
    snoozed, closed = [], []
    for t in store.list_tasks(owner="email"):
        tid = (t["ref"] or "").rsplit(":", 1)[-1]
        row = by_ref.get(tid, {"thread_id": tid, "subject": t["title"], "sender": "", "summary": "",
                                "category": "", "action_label": ""})
        wake = parse_deadline(t.get("snooze_until"))
        reason = t.get("closed_reason") or ""
        item = {**row, "task_id": t["id"], "closed_reason": reason,
                "closed_at": t.get("closed_at") or "", "snooze_until": t.get("snooze_until") or "",
                "status_label": (REASON_LABELS.get(reason, reason.replace("_", " ").capitalize() or "Closed")
                                 if t["status"] == "done"
                                 else f"Snoozed until {local_when(t.get('snooze_until') or '')}"),
                "status_kind": reason if t["status"] == "done" else "snoozed",
                "closed_when": local_when(t.get("closed_at") or "")}
        if t["status"] == "done":
            closed.append(item)
        elif wake is not None and wake > now_utc:
            snoozed.append(item)
    closed.sort(key=lambda x: x["closed_at"], reverse=True)
    snoozed.sort(key=lambda x: x["snooze_until"])
    return {"snoozed": snoozed, "closed": closed}


# ---- thread page -------------------------------------------------------------------------
def thread_page(store: Memory, gmail, thread_id: str) -> dict:
    """Everything the thread page shows. Gmail failures are reported, not raised."""
    fact = store.get_fact(f"email:thread:{thread_id}:triage")
    raw = json.loads(fact["value"]) if fact else None
    tri = normalize_triage(raw) if raw else None
    task = next((t for t in store.list_tasks(owner="email")
                 if t["ref"] == f"email:thread:{thread_id}"), None)
    eff = effective_category(store, thread_id, tri["category"]) if tri else ""
    view = {"thread_id": thread_id, "triage": None, "task": task, "category": eff,
            "categories": CATEGORIES, "messages": [], "subject": (raw or {}).get("subject", "(unknown subject)"),
            "gmail_error": None, "versions": versions.history(store, thread_id),
            "has_draft_fact": store.get_fact(f"email:thread:{thread_id}:draft") is not None}
    if tri:
        view["triage"] = {**tri, "action_label": ACTION_LABELS[tri["action_type"]],
                          "deadline_text": fmt_deadline(tri["deadline"]),
                          "deadline_rel": countdown_text(tri["deadline"]),
                          "sender": (raw or {}).get("from", "")}
    try:
        t = gmail.get_thread(thread_id)
        view["subject"] = t["subject"] or view["subject"]
        view["messages"] = t["messages"]
    except Exception as e:  # shown escaped in the template
        view["gmail_error"] = net.describe(e)
    return view


def draft_panel(store: Memory, gmail, thread_id: str, job: dict | None, *, sending_on: bool = False,
                send_delay: float = 30) -> dict:
    """State of the draft area: no_draft | job_running | job_error | draft."""
    approval = approval_view(approvals.latest_for_thread(store, thread_id))
    inflight = bool(approval and approval["inflight"])
    base = {"thread_id": thread_id, "approval": approval, "inflight": inflight,
            **poll_info(approval, "panel", send_delay), "sending_on": sending_on, "state": "no_draft",
            "send_delay": int(send_delay) if float(send_delay).is_integer() else send_delay,
            "history": [{**h, "meta": json.loads(h["payload_json"] or "{}")}
                        for h in approvals.history_for_thread(store, thread_id)],
            "draft": None, "error": None}
    if approval and approval["status"] == "sent":   # drafts.send consumed the draft: nothing to edit
        return {**base, "state": "sent"}
    base["job_kind"] = (job or {}).get("kind", "draft")
    if job and job["status"] == "running":
        return {**base, "state": "job_running", "poll": True, "poll_url": f"/thread/{thread_id}/panel",
                "poll_kind": "job", "poll_max": 240}
    if job and job["status"] == "error":
        base.update(state="job_error", error=job["error"])
    fact = store.get_fact(f"email:thread:{thread_id}:draft")
    if not fact:
        return base
    draft_id = json.loads(fact["value"]).get("draft_id")
    try:
        snap = DraftSnapshot.from_gmail(gmail.get_draft(draft_id))
    except Exception as e:
        return {**base, "state": "draft", "error": f"Could not load the draft from Gmail: {net.describe(e)}"}
    return {**base, "state": "draft", "error": None if not job or job["status"] != "error" else base["error"],
            "draft": {"draft_id": draft_id, "to": snap.to, "cc": snap.cc, "bcc": snap.bcc,
                      "subject": snap.subject, "body": snap.body, "shown_hash": snap.content_hash,
                      "attachments": attachment_rows(snap.attachment_dicts),
                      "thread_matches": snap.thread_id == thread_id}}
