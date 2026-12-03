"""View-models for the Jobs tab. Everything shown comes from the database (no Gmail calls)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from agentco.digest import countdown_text, fmt_deadline, is_overdue, parse_deadline
from agentco.jobs.model import SOURCE_LABELS, STATUSES
from agentco.memory.store import Memory

OPEN_STATUSES = ("new", "reviewing", "applied", "interview")
STATUS_LABELS = {"new": "New", "reviewing": "Reviewing", "applied": "Applied", "interview": "Interview",
                 "rejected": "Rejected", "closed": "Closed"}
FIT_LABELS = {"high": "High fit", "medium": "Medium fit", "low": "Low fit"}
SOON_DAYS = 7


def deadline_label(iso: str | None, has_time: bool) -> str:
    """'22 Nov 08:56', or '22 Nov (date only)' when the email gave no time of day."""
    if not iso:
        return ""
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return ""
    return d.strftime("%d %b %H:%M") if has_time else d.strftime("%d %b") + " (date only)"


def _invite_view(i: dict, store: Memory | None = None) -> dict:
    has_time = i.get("deadline_has_time") == 1
    emails = []
    if store is not None:
        emails = [{"thread_id": m["thread_id"], "subject": _thread_subject(store, m["thread_id"])}
                  for m in store.conn.execute("SELECT DISTINCT thread_id FROM job_invite_messages WHERE invite_id=? "
                                              "ORDER BY created_at", (i["id"],))]
    if not emails:
        emails = [{"thread_id": i["thread_id"], "subject": ""}]
    return dict(i, emails=emails, link_safe=safe_link(i["link"]), deadline_text_label=deadline_label(i["deadline"], has_time),
                countdown=countdown_text(i["deadline"]) if i["deadline"] else "", has_time=has_time,
                flags=json.loads(i.get("flags_json") or "[]"), company_label=i["company"] or "unknown company")


def safe_link(link: str | None) -> dict | None:
    """Only an https link is ever offered; it is shown as its host so you can see where it goes."""
    try:
        u = urlsplit(link or "")
    except ValueError:
        return None
    if u.scheme != "https" or not u.hostname:
        return None
    return {"url": link, "host": u.hostname}


def _row(r: dict, thread_count: int, invite: dict | None, profile_sha: str | None = None,
         now: datetime | None = None) -> dict:
    extra = json.loads(r["extra_json"] or "{}")
    dl = r["deadline"]
    return {
        "id": r["id"], "title": r["title"], "company": r["company"], "location": r["location"],
        "source": r["source"], "source_label": SOURCE_LABELS.get(r["source"], r["source"]),
        "status": r["status"], "status_label": STATUS_LABELS[r["status"]],
        "deadline": dl, "deadline_text": deadline_label(dl, r.get("deadline_has_time") == 1), "countdown": countdown_text(dl) if dl else "",
        "overdue": bool(dl and is_overdue(dl)), "app_email": r["app_email"],
        "link": safe_link(r["link"]), "flags": extra.get("flags", []), "extra": extra,
        "experience_min_years": r.get("experience_min_years"), "experience_text": r.get("experience_text") or "",
        "badges": sorted((extra.get("badges") or {}).keys()), "work_mode": extra.get("work_mode", ""),
        "fit": r["fit"], "fit_label": FIT_LABELS.get(r["fit"] or "", ""), "fit_reason": r["fit_reason"] or "",
        "score_status": r.get("score_status") or "", "resume_tags": json.loads(r.get("resume_tags_json") or "[]"),
        "score_stale": bool(profile_sha and r.get("score_status") and r.get("score_profile_sha") != profile_sha),
        "threads": thread_count, "invite": invite, "created_at": r["created_at"],
        "description": r.get("description") or "", "description_email": r.get("description_email"),
        "apply_email": r["app_email"] or r.get("description_email"), "applied_at": r.get("applied_at"),
        "applied_text": (r.get("applied_at") or "")[:10], "follow_up": False,
        **_age(r, now),
    }


def _age(r: dict, now: datetime | None = None) -> dict:
    """How old the listing is: from the alert email that brought it (or, if unknown, when it was imported).
    `now` is read ONCE per page by the caller, so every row is measured against the same instant."""
    from agentco import config
    when = r.get("alert_date") or r.get("created_at")
    d = parse_deadline(when) if when else None
    if d is None:
        return {"age_days": None, "age_text": "", "age_known": False, "stale": False, "seen_at": None}
    delta = (now or datetime.now(timezone.utc).replace(tzinfo=None)) - d
    days = delta.total_seconds() / 86400
    if days < 1:
        text = f"{max(0, int(delta.total_seconds() // 3600))}h ago"
    else:
        text = f"{int(days)}d ago"
    return {"age_days": days, "age_text": text, "age_known": bool(r.get("alert_date")),
            "stale": days > config.JOBS_STALE_DAYS, "seen_at": d}


def follow_up_due(store: Memory, row: dict, days: int | None = None) -> bool:
    """Applied at least N days ago (default 7) and nothing has come back since: no invite, no reply or email you
    linked after the date you applied."""
    from agentco import config
    if row["status"] != "applied" or not row.get("applied_at"):
        return False
    applied = parse_deadline(row["applied_at"])
    if applied is None or datetime.now(timezone.utc).replace(tzinfo=None) - applied < timedelta(days=days or config.FOLLOW_UP_DAYS):
        return False
    since = row["applied_at"]
    news = store.conn.execute(
        "SELECT 1 FROM job_listing_threads WHERE listing_id=? AND role IN ('invite','reply','manual') AND created_at>? "
        "UNION SELECT 1 FROM job_invites WHERE listing_id=? AND created_at>?", (row["id"], since, row["id"], since)).fetchone()
    return news is None


def _sort_key(row: dict):
    """Open first, then fit (High, Medium, Low, not scored), then closeness to your targets (GenAI/LLM/agent titles,
    then ML, then generic AI, then software), then the earliest deadline."""
    from agentco.jobs.scoring import closeness
    closed = row["status"] not in OPEN_STATUSES
    d = parse_deadline(row["deadline"])
    fit_rank = {"high": 0, "medium": 1, "low": 2}.get(row["fit"] or "", 3)
    return (closed, fit_rank, closeness(row["title"]), d is None, d or datetime.max, -row["id"])


FIT_FILTERS = {"high": "High fit", "medium": "Medium fit", "low": "Low fit", "unscored": "Unscored (invalid answer)",
               "none": "Not scored yet"}
SORTS = {"fresh": "Fresh first, then fit, then closeness", "score": "Fit, then closeness (ignore age)",
         "deadline": "Deadline", "newest": "Newest alert first"}


def list_jobs(store: Memory, *, status: str = "open", source: str = "", has_email: bool = False,
              soon: bool = False, q: str = "", fit: str = "", sort: str = "fresh", profile_sha: str | None = None,
              recent: int = 0, now: datetime | None = None) -> dict:
    rows = [dict(r) for r in store.conn.execute("SELECT * FROM job_listings WHERE merged_into IS NULL")]
    counts = {s: 0 for s in STATUSES}
    for r in rows:
        counts[r["status"]] += 1
    tcount = {r["listing_id"]: r["n"] for r in store.conn.execute(
        "SELECT listing_id, count(DISTINCT thread_id) AS n FROM job_listing_threads GROUP BY listing_id")}
    invites = {}
    for i in store.conn.execute("SELECT * FROM job_invites WHERE listing_id IS NOT NULL AND merged_into IS NULL ORDER BY id"):
        invites[i["listing_id"]] = dict(i)                               # the latest invite per listing
    packages = {r["listing_id"]: json.loads(r["data_json"]) for r in store.conn.execute("SELECT * FROM job_packages")}
    out = []
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)          # one clock reading for the whole page
    needle = (q or "").strip().lower()
    for r in rows:
        v = _row(r, tcount.get(r["id"], 0), invites.get(r["id"]), profile_sha, now)
        v["follow_up"] = follow_up_due(store, v)
        v["package"] = packages.get(r["id"])
        if status == "open" and v["status"] not in OPEN_STATUSES:
            continue
        if status in STATUSES and v["status"] != status:
            continue
        if source and v["source"] != source:
            continue
        if has_email and not v["app_email"]:
            continue
        if soon:
            d = parse_deadline(v["deadline"])
            if d is None or not (now <= d <= now + timedelta(days=SOON_DAYS)):
                continue
        if needle and needle not in f"{v['title']} {v['company']} {v['location']}".lower():
            continue
        if fit in ("high", "medium", "low") and v["fit"] != fit:
            continue
        if fit == "unscored" and v["score_status"] != "unscored":
            continue
        if fit == "none" and v["score_status"]:
            continue
        if recent and (v["age_days"] is None or v["age_days"] > recent):
            continue
        out.append(v)
    if sort == "deadline":
        out.sort(key=lambda r: (r["status"] not in OPEN_STATUSES, parse_deadline(r["deadline"]) is None,
                                parse_deadline(r["deadline"]) or datetime.max, -r["id"]))
    elif sort == "newest":
        # by the alert timestamp itself (latest first), then the newest id: no clock involved at all
        out.sort(key=lambda r: (r["seen_at"] is None, -(r["seen_at"].timestamp() if r["seen_at"] else 0), -r["id"]))
    elif sort == "score":
        out.sort(key=_sort_key)
    else:                                   # fresh first (within open / closed), then fit, then closeness
        out.sort(key=lambda r: (r["status"] not in OPEN_STATUSES, r["stale"], *_sort_key(r)[1:]))
    unscored = sum(1 for r in rows if not r.get("score_status"))
    fit_counts = {k: sum(1 for r in rows if r["fit"] == k) for k in ("high", "medium", "low")}
    return {"rows": out, "counts": counts, "open_count": sum(counts[s] for s in OPEN_STATUSES),
            "total": len(rows), "unscored": unscored, "fit_counts": fit_counts}


def pending_invites(store: Memory) -> list[dict]:
    """Invites not yet tied to a listing, newest first (shown on the Jobs page so none is missed)."""
    return [_invite_view(dict(r), store) for r in
            store.conn.execute("SELECT * FROM job_invites WHERE listing_id IS NULL AND merged_into IS NULL "
                               "ORDER BY id DESC LIMIT 30")]


def not_imported(store: Memory, limit: int = 30) -> list[dict]:
    """JOB-ALERT emails the importer looked at that produced no listings (so none is silently lost). Other mail from
    job sites (profile views, posts, newsletters) is not listed: it is not an alert."""
    from agentco.jobs.store import looks_like_job_alert
    reasons = {"unverifiable": "Links are tracking redirects and cannot be verified; this alert is not imported as listings.",
               "unknown": "The layout was not recognised, so no listings were read."}
    out, seen = [], {}
    for r in store.conn.execute("SELECT * FROM job_imports WHERE listings=0 AND kind IN ('unverifiable','unknown') "
                                "ORDER BY created_at DESC, thread_id"):
        f = store.get_fact(f"email:thread:{r['thread_id']}:triage")
        tri = json.loads(f["value"]) if f else {}
        if not looks_like_job_alert(tri.get("subject", ""), tri.get("category", "")):
            continue
        subject = _thread_subject(store, r["thread_id"])
        key = (r["kind"], " ".join(subject.lower().split()))
        if key in seen:                                     # the same alert email arriving again: listed once
            seen[key]["more"].append(r["thread_id"])
            continue
        if len(out) >= limit:
            break
        item = {"thread_id": r["thread_id"], "subject": subject, "kind": r["kind"], "reason": reasons[r["kind"]],
                "when": r["created_at"], "more": []}
        seen[key] = item
        out.append(item)
    return out


def _thread_subject(store: Memory, tid: str) -> str:
    f = store.get_fact(f"email:thread:{tid}:triage")
    return (json.loads(f["value"]).get("subject") if f else "") or "(email)"


def stale_new_listings(store: Memory) -> list[dict]:
    """Listings older than the stale limit that are still at status New (the only ones bulk-close may touch)."""
    rows = [_row(dict(r), 0, None) for r in store.conn.execute(
        "SELECT * FROM job_listings WHERE merged_into IS NULL AND status='new' ORDER BY id")]
    return [r for r in rows if r["stale"]]


def listing_detail(store: Memory, listing_id: int) -> dict | None:
    r = store.conn.execute("SELECT * FROM job_listings WHERE id=?", (listing_id,)).fetchone()
    if r and r["merged_into"]:                               # a merged copy: show the listing it was merged into
        r = store.conn.execute("SELECT * FROM job_listings WHERE id=?", (r["merged_into"],)).fetchone()
        listing_id = r["id"] if r else listing_id
    if not r:
        return None
    tcount = store.conn.execute("SELECT count(DISTINCT thread_id) FROM job_listing_threads WHERE listing_id=?",
                                (listing_id,)).fetchone()[0]
    row = _row(dict(r), tcount, None)
    ROLE = {"alert": "Job alert", "invite": "Invite", "application": "Application", "reply": "Reply", "manual": "Linked by you"}
    threads = [{"thread_id": t["thread_id"], "role": t["role"], "role_label": ROLE[t["role"]],
                "subject": _thread_subject(store, t["thread_id"])}
               for t in store.conn.execute("SELECT * FROM job_listing_threads WHERE listing_id=? ORDER BY created_at",
                                           (listing_id,))]
    invites = [_invite_view(dict(i), store) for i in
               store.conn.execute("SELECT * FROM job_invites WHERE listing_id=? AND merged_into IS NULL ORDER BY id DESC",
                                  (listing_id,))]
    events = [dict(e) for e in store.conn.execute("SELECT * FROM job_events WHERE listing_id=? ORDER BY id DESC LIMIT 50",
                                                  (listing_id,))]
    suggestion = next(({"status": i["suggested_status"], "kind": i["kind"]} for i in invites
                       if i["suggested_status"] in STATUSES and i["suggested_status"] != row["status"]), None)
    row["follow_up"] = follow_up_due(store, row)
    from agentco.jobs import package as pkg_mod
    row["package"] = pkg_mod.get(store, row["id"])
    row["parts"] = pkg_mod.PARTS
    return {**row, "threads_list": threads, "invites": invites, "events": events, "suggestion": suggestion,
            "statuses": [(s, STATUS_LABELS[s]) for s in STATUSES]}
