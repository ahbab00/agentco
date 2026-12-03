"""Digest: open email tasks grouped by sender + subject pattern, sorted by deadline."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parseaddr

from agentco.agents.email.triage_model import ACTION_LABELS, normalize_triage
from agentco.memory.store import Memory

URGENCY_RANK = {"high": 0, "medium": 1, "low": 2}
NL = chr(10)
PREFIX_WORDS = 3
REL_RANK = {"high": 0, "medium": 1, "low": 2}


@dataclass
class Item:
    task_id: int
    thread_id: str
    subject: str
    sender: str
    sender_name: str
    action_type: str
    deadline: str | None
    urgency: str
    summary: str
    draft_id: str | None
    relevance: str = "low"
    item_type: str = ""
    label: str = ""


@dataclass
class Group:
    key: tuple
    items: list[Item] = field(default_factory=list)

    @property
    def earliest_deadline(self) -> str | None:
        ds = [i.deadline for i in self.items if parse_deadline(i.deadline)]
        return min(ds, key=parse_deadline) if ds else None

    @property
    def urgency(self) -> str:
        return min((i.urgency for i in self.items), key=lambda u: URGENCY_RANK.get(u, 2))


def parse_deadline(value: str | None) -> datetime | None:
    """ISO string -> naive datetime (aware values converted to UTC) for sorting; None if invalid."""
    if not value:
        return None
    try:
        d = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    # naive values are interpreted as local time; all comparisons are done in naive UTC
    return d.astimezone(timezone.utc).replace(tzinfo=None)


def is_overdue(value: str | None, now: datetime | None = None) -> bool:
    d = parse_deadline(value)
    if d is None:
        return False
    now = now or datetime.now(timezone.utc)
    now_utc = now.astimezone(timezone.utc).replace(tzinfo=None)
    return d < now_utc


def fmt_deadline(value: str | None) -> str:
    d = parse_deadline(value)
    if not d:
        return ""
    # show the wall-clock time as written in the stored value
    shown = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return shown.strftime("%d %b %H:%M")


def countdown_text(value: str | None, now: datetime | None = None) -> str:
    """'in 15h 4m' / 'in 2d 3h' / 'overdue 2h'. Two most significant units."""
    d = parse_deadline(value)
    if d is None:
        return ""
    now = now or datetime.now(timezone.utc)
    secs = int((d - now.astimezone(timezone.utc).replace(tzinfo=None)).total_seconds())
    late = secs < 0
    secs = abs(secs)
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days:
        core = f"{days}d {hours}h" if hours else f"{days}d"
    elif hours:
        core = f"{hours}h {mins}m" if mins else f"{hours}h"
    else:
        core = f"{mins}m" if mins else "<1m"
    return f"overdue {core}" if late else f"in {core}"


def _words(subject: str) -> list[str]:
    s = re.sub(r"^((re|fwd?|fw)\s*:\s*)+", "", subject.strip(), flags=re.I)
    return re.sub(r"\d+", "", s).lower().split()


def subject_pattern(subject: str) -> str:
    return " ".join(_words(subject)[:PREFIX_WORDS])


def load_items(store: Memory, now: datetime | None = None) -> list[Item]:
    items = []
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None)
    for t in store.list_tasks(owner="email", status="open"):
        wake = parse_deadline(t.get("snooze_until"))
        if wake is not None and wake > now_utc:
            continue  # snoozed: hidden until its time
        payload = json.loads(t["payload_json"])
        tid = payload.get("thread_id")
        fact = store.get_fact(f"email:thread:{tid}:triage") if tid else None
        tri = normalize_triage(json.loads(fact["value"])) if fact else normalize_triage(
            {"category": "needs_you", "reply_needed": bool(payload.get("draft_id"))})
        subject = (json.loads(fact["value"]).get("subject") if fact else None) or t["title"]
        name, addr = parseaddr(json.loads(fact["value"]).get("from", "") if fact else "")
        items.append(Item(
            task_id=t["id"], thread_id=tid or "", subject=subject, sender=addr.lower(),
            sender_name=name or addr.split("@")[0] or "unknown",
            action_type=tri["action_type"], deadline=tri["deadline"], urgency=tri["urgency"],
            summary=tri.get("summary") or payload.get("summary", ""),
            draft_id=payload.get("draft_id"), relevance=tri["relevance"],
            item_type=tri["item_type"], label=tri["label"]))
    return items


def build_groups(items: list[Item], *, newest_first: bool = False) -> list[Group]:
    groups: dict[tuple, Group] = {}
    for it in items:
        key = (it.sender, it.action_type, subject_pattern(it.subject))
        groups.setdefault(key, Group(key)).items.append(it)

    def sort_key(g: Group):
        d = parse_deadline(g.earliest_deadline)
        if newest_first:  # overdue: most recently missed first
            return (d is None, -(d.timestamp() if d else 0), -len(g.items))
        return (d is None, d or datetime.max, URGENCY_RANK.get(g.urgency, 2), -len(g.items))

    return sorted(groups.values(), key=sort_key)


def _common_prefix(subjects: list[str]) -> str:
    split = [re.sub(r"^((re|fwd?|fw)\s*:\s*)+", "", s.strip(), flags=re.I).split() for s in subjects]
    prefix = []
    for words in zip(*split):
        if len({w.lower() for w in words}) == 1:
            prefix.append(words[0])
        else:
            break
    return " ".join(prefix)


def group_title(g: Group) -> str:
    """What the group IS: the most common generic item_type; falls back to shared subject prefix."""
    types = Counter(i.item_type for i in g.items if i.item_type)
    if types:
        return types.most_common(1)[0][0]
    subjects = [i.subject for i in g.items]
    pat = _common_prefix(subjects) or subjects[0]
    return pat + ("…" if any(s.strip() != subjects[0].strip() for s in subjects) else "")


def best_item(g: Group) -> Item:
    return min(g.items, key=lambda i: (REL_RANK.get(i.relevance, 2),
                                       parse_deadline(i.deadline) is None,
                                       parse_deadline(i.deadline) or datetime.max))


def _sorted_items(g: Group) -> list[Item]:
    return sorted(g.items, key=lambda i: (REL_RANK.get(i.relevance, 2),
                                          parse_deadline(i.deadline) is None,
                                          parse_deadline(i.deadline) or datetime.max))


def group_view(g: Group, *, overdue: bool = False, now: datetime | None = None) -> dict:
    """Plain-data view of a group. Shared by the text digest and the web UI."""
    first = g.items[0]
    multi = len(g.items) > 1
    dl = g.earliest_deadline
    top = best_item(g) if multi else None
    return {
        "gid": hashlib.sha1(repr(g.key).encode()).hexdigest()[:8],   # stable id: keeps a group open after an action
        "tag": "OVERDUE" if overdue else g.urgency.upper(),
        "overdue": overdue,
        "count": len(g.items),
        "multi": multi,
        "sender_name": first.sender_name,
        "action_label": ACTION_LABELS[first.action_type],
        "title": group_title(g) if multi else first.subject,
        "deadline_word": ("deadline was" if overdue else "deadline"),
        "deadline_prefix": "earliest " if multi else "",
        "deadline_text": fmt_deadline(dl) if dl else "",
        "deadline_rel": countdown_text(dl, now) if dl else "",
        "task_ids": [i.task_id for i in g.items],
        "task_id": first.task_id,
        "top_relevance": top.relevance if top and top.relevance in ("high", "medium") else "",
        "top_label": (top.label or top.subject) if top else "",
        "single_relevance": first.relevance if not multi and first.relevance in ("high", "medium") else "",
        "draft_id": first.draft_id if not multi else None,
        "thread_id": first.thread_id,
        "rows": [{"thread_id": i.thread_id, "subject": i.subject, "label": i.label,
                   "relevance": i.relevance, "deadline_text": fmt_deadline(i.deadline),
                   "deadline_rel": countdown_text(i.deadline, now), "task_id": i.task_id,
                   "draft_id": i.draft_id, "sender_name": i.sender_name, "summary": i.summary}
                  for i in _sorted_items(g)],
    }


def format_group(g: Group, expand: bool = False, *, overdue: bool = False) -> str:
    v = group_view(g, overdue=overdue)
    tail = ""
    if v["deadline_text"]:
        tail = f" — {v['deadline_prefix']}{v['deadline_word']} {v['deadline_text']}"
    tag = f"[{v['tag']}]"
    if not v["multi"]:
        line = f"{tag} {v['action_label']}: {v['title']} ({v['sender_name']}){tail}"
        if v["single_relevance"]:
            line += f" — relevance {v['single_relevance']}"
        if v["draft_id"]:
            line += f" [DRAFT: {v['draft_id']}]"
        return line
    line = f"{tag} {v['count']}x {v['sender_name']}: {v['title']} — {v['action_label']}{tail}"
    if v["top_relevance"]:
        line += f" — most relevant ({v['top_relevance']}): {v['top_label']}"
    if expand:
        for i in v["rows"]:
            line += (NL + f"      - [{i['relevance']}] {i['label'] or i['subject']}"
                     + (f" | deadline {i['deadline_text']}" if i["deadline_text"] else "")
                     + (f" | draft {i['draft_id']}" if i["draft_id"] else "")
                     + f" | thread {i['thread_id']}")
    return line


def digest_view(store: Memory, *, now: datetime | None = None, hide_overdue: bool = False) -> dict:
    items = load_items(store, now)
    active = [i for i in items if not is_overdue(i.deadline, now)]
    overdue = [i for i in items if is_overdue(i.deadline, now)]
    ag = build_groups(active)
    og = build_groups(overdue, newest_first=True)
    return {
        "n_active": len(active), "n_active_groups": len(ag),
        "n_overdue": len(overdue), "n_overdue_groups": len(og),
        "hide_overdue": hide_overdue,
        "active_groups": ag, "overdue_groups": [] if hide_overdue else og,
        "active": [group_view(g, now=now) for g in ag],
        "overdue": [] if hide_overdue else [group_view(g, overdue=True, now=now) for g in og],
    }


def render_digest(store: Memory, expand: bool = False, *, hide_overdue: bool = False,
                  now: datetime | None = None) -> str:
    d = digest_view(store, now=now, hide_overdue=hide_overdue)
    lines = [f"{d['n_active']} open item(s) in {d['n_active_groups']} group(s):",
             *[format_group(g, expand) for g in d["active_groups"]]]
    if d["n_overdue"]:
        if hide_overdue:
            lines.append(NL + f"({d['n_overdue']} overdue item(s) hidden; drop --hide-overdue to see them)")
        else:
            lines.append(NL + f"Overdue — deadline passed ({d['n_overdue']} item(s) in "
                         f"{d['n_overdue_groups']} group(s)):")
            lines += [format_group(g, expand, overdue=True) for g in d["overdue_groups"]]
    return NL.join(lines)
