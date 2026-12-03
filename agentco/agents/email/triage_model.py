"""Pure triage data model (no SDK/Gmail imports): categories, actions, normalization, titles."""
from __future__ import annotations

CATEGORIES = ["needs_you", "waiting_on_others", "fyi", "job_alert", "newsletter_noise"]
ACTION_TYPES = ["reply", "complete_task", "attend", "review", "none"]
URGENCIES = ["high", "medium", "low"]
RELEVANCES = ["high", "medium", "low"]

ACTION_LABELS = {
    "reply": "Reply",
    "complete_task": "Complete task",
    "attend": "Attend",
    "review": "Review",
    "none": "Check",
}

TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": CATEGORIES},
        "action_type": {"type": "string", "enum": ACTION_TYPES},
        "summary": {"type": "string"},
        "deadline": {"type": ["string", "null"]},
        "urgency": {"type": "string", "enum": URGENCIES},
        "relevance": {"type": "string", "enum": RELEVANCES},
        "item_type": {"type": "string"},
        "label": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["category", "action_type", "summary", "deadline", "urgency", "relevance",
                 "item_type", "label", "reason"],
    "additionalProperties": False,
}


def normalize_triage(t: dict) -> dict:
    """Fill defaults / enforce invariants. Also upgrades facts saved before action_type existed."""
    out = dict(t)
    if "action_type" not in out:  # legacy fact: only had reply_needed
        if out.get("category") != "needs_you":
            out["action_type"] = "none"
        else:
            out["action_type"] = "reply" if out.get("reply_needed") else "review"
    if out.get("category") != "needs_you":
        out["action_type"] = "none"
    out.setdefault("deadline", None)
    out["deadline"] = out["deadline"] or None
    out.setdefault("urgency", "low")
    out.setdefault("relevance", "low")
    out["item_type"] = (out.get("item_type") or "").strip()
    out["label"] = (out.get("label") or "").strip()
    out.pop("reply_needed", None)
    return out


def needs_draft(t: dict) -> bool:
    """Only replies get a drafted email. Everything else is a task with no draft."""
    return t["category"] == "needs_you" and t["action_type"] == "reply"


def task_title(t: dict, subject: str) -> str:
    return f"{ACTION_LABELS[t['action_type']]}: {subject}"
