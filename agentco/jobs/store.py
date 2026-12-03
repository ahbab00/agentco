"""Database side of the job assistant: save parsed listings/invites, link threads, record events.

Nothing here changes a listing's STATUS: only the owner does, through a form (see ui/routes_jobs.py).
Re-importing a thread is idempotent.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from agentco.jobs.model import STATUSES, ParseResult
from agentco.jobs.parsers import parse_email
from agentco.memory.store import Memory


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def event(store: Memory, listing_id: int | None, kind: str, old: str | None = None, new: str | None = None,
          note: str = "") -> None:
    store.conn.execute("INSERT INTO job_events(listing_id,kind,old,new,note,at) VALUES (?,?,?,?,?,?)",
                       (listing_id, kind, old, new, note[:300], _now()))
    store.conn.commit()


def link_thread(store: Memory, listing_id: int, thread_id: str, role: str) -> None:
    store.conn.execute("INSERT OR IGNORE INTO job_listing_threads(listing_id,thread_id,role,created_at) VALUES (?,?,?,?)",
                       (listing_id, thread_id, role, _now()))
    store.conn.commit()


_LEGAL = re.compile(r"\b(?:private|pvt|limited|ltd|llp|llc|inc|incorporated|corp|corporation|co|gmbh|plc)\b")
_PLACE_ALIASES = {"bangalore": "bengaluru", "gurgaon": "gurugram", "bombay": "mumbai", "new delhi": "delhi",
                  "work from home": "remote", "wfh": "remote", "calcutta": "kolkata", "madras": "chennai"}
_PLACE_NOISE = {"india", "hybrid", "onsite", "on", "site", "office", "in"}


def norm_company(c: str) -> str:
    return " ".join(_LEGAL.sub(" ", _norm(c)).split())


def norm_location(loc: str) -> str:
    s = " " + _norm(loc) + " "
    for a, b in _PLACE_ALIASES.items():
        s = s.replace(f" {a} ", f" {b} ")
    words = s.split()
    kept = [w for w in words if w not in _PLACE_NOISE and w != "remote"]
    if not kept:
        return "remote" if "remote" in words else ""
    return " ".join(kept)                          # "Pune, India" == "Pune"; "Bengaluru (Hybrid)" == "Bangalore"


def dedupe_key(company: str, title: str, location: str) -> str | None:
    """Normalised company + title + location. None when the company or title is unknown: those never merge."""
    c, t = norm_company(company), _norm(title)
    if not c or not t:
        return None
    return f"{c}|{t}|{norm_location(location)}"


def _backfill_keys(store: Memory) -> None:
    rows = store.conn.execute("SELECT id, company, title, location FROM job_listings WHERE dedupe_key IS NULL").fetchall()
    for r in rows:
        store.conn.execute("UPDATE job_listings SET dedupe_key=? WHERE id=?",
                           (dedupe_key(r["company"], r["title"], r["location"]) or "", r["id"]))
    if rows:
        store.conn.commit()


def _remember_source(store: Memory, listing_id: int, l, thread_id: str) -> None:
    store.conn.execute("INSERT OR IGNORE INTO job_listing_sources(source,source_job_id,listing_id,link,thread_id,created_at)"
                       " VALUES (?,?,?,?,?,?)", (l.source, l.source_job_id, listing_id, l.link or "", thread_id, _now()))
    store.conn.commit()


def email_date(value: str) -> str | None:
    """'Sat, 21 Nov 2026 03:26:12 +0000' -> '2026-11-21T03:26:12+00:00' (UTC). None if it cannot be read."""
    from email.utils import parsedate_to_datetime
    try:
        d = parsedate_to_datetime(value or "")
    except (TypeError, ValueError, IndexError):
        return None
    if d is None:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc).isoformat(timespec="seconds")


def _set_alert_date(store: Memory, listing_id: int, when: str | None) -> None:
    """Keep the EARLIEST alert date: the day the listing first reached you."""
    if when:
        store.conn.execute("UPDATE job_listings SET alert_date=? WHERE id=? AND (alert_date IS NULL OR alert_date>?)",
                           (when, listing_id, when))
        store.conn.commit()


def upsert_listing(store: Memory, l, thread_id: str, alert_date: str | None = None) -> tuple[int, bool, bool]:
    """-> (listing id, created, merged). The same job seen again (same source id, an id already merged, or the same
    normalised company + title + location from another alert or site) is ONE listing: its new alert is linked and
    only EMPTY fields are filled in. Status, fit and anything you changed are never overwritten."""
    row = store.conn.execute("SELECT * FROM job_listings WHERE source=? AND source_job_id=?",
                             (l.source, l.source_job_id)).fetchone()
    if row and row["merged_into"]:                     # this copy was merged: everything goes to the kept listing
        row = store.conn.execute("SELECT * FROM job_listings WHERE id=?", (row["merged_into"],)).fetchone()
    merged = False
    if not row:
        alias = store.conn.execute("SELECT listing_id FROM job_listing_sources WHERE source=? AND source_job_id=?",
                                   (l.source, l.source_job_id)).fetchone()
        if alias:
            row = store.conn.execute("SELECT * FROM job_listings WHERE id=?", (alias["listing_id"],)).fetchone()
    if not row:
        key = dedupe_key(l.company, l.title, l.location)
        if key:
            row = store.conn.execute("SELECT * FROM job_listings WHERE dedupe_key=? AND merged_into IS NULL "
                                     "ORDER BY id LIMIT 1", (key,)).fetchone()
            if row:
                merged = True
                event(store, row["id"], "duplicate_merged", None, None,
                      f"same job from {l.source} ({l.source_job_id}) in thread {thread_id}")
    now = _now()
    if row:
        fill = {"company": l.company, "location": l.location, "link": l.link, "app_email": l.app_email,
                "deadline": l.deadline, "posted_at": l.posted_at, "experience_text": l.experience_text}
        if l.deadline and row["deadline_has_time"] is None and not row["deadline"]:
            fill["deadline_has_time"] = int(l.deadline_has_time)
        if l.experience_min_years is not None and row["experience_min_years"] is None:
            fill["experience_min_years"] = l.experience_min_years
        sets = {k: v for k, v in fill.items() if (v or v == 0) and row[k] in (None, "")}
        if sets:
            store.conn.execute(f"UPDATE job_listings SET {', '.join(k + '=?' for k in sets)}, updated_at=? WHERE id=?",
                               (*sets.values(), now, row["id"]))
        store.conn.commit()
        link_thread(store, row["id"], thread_id, "alert")
        _remember_source(store, row["id"], l, thread_id)
        _set_alert_date(store, row["id"], alert_date)
        return row["id"], False, merged
    cur = store.conn.execute(
        "INSERT INTO job_listings(source,source_job_id,title,company,location,link,app_email,posted_at,deadline,"
        "extra_json,experience_min_years,experience_text,deadline_has_time,dedupe_key,snippet,created_at,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (l.source, l.source_job_id, l.title, l.company, l.location, l.link, l.app_email, l.posted_at, l.deadline,
         json.dumps(l.extra), l.experience_min_years, l.experience_text or None,
         int(l.deadline_has_time) if l.deadline else None, dedupe_key(l.company, l.title, l.location) or "",
         getattr(l, "snippet", "") or None, now, now))
    store.conn.commit()
    link_thread(store, cur.lastrowid, thread_id, "alert")
    _remember_source(store, cur.lastrowid, l, thread_id)
    _set_alert_date(store, cur.lastrowid, alert_date)
    event(store, cur.lastrowid, "imported", None, "new", f"from thread {thread_id}")
    return cur.lastrowid, True, False


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def match_listing(store: Memory, company: str, title: str) -> int | None:
    """A listing the invite is probably about: same company (normalised) and a title that contains, or is
    contained in, the invite's role. Only a hint: it links the threads, it never changes a status."""
    c, t = _norm(company), _norm(title)
    if not c:
        return None
    for r in store.conn.execute("SELECT id, company, title FROM job_listings WHERE merged_into IS NULL ORDER BY id DESC"):
        if _norm(r["company"]) != c:
            continue
        rt = _norm(r["title"])
        if not t or t in rt or rt in t:
            return r["id"]
    return None


def save_result(store: Memory, res: ParseResult, thread_id: str, message_id: str, alert_date: str | None = None) -> dict:
    new = total = merged = 0
    for l in res.listings:
        _id, created, was_merged = upsert_listing(store, l, thread_id, alert_date)
        total += 1
        new += int(created)
        merged += int(was_merged)
    invites_merged = 0
    for inv in res.invites:
        listing_id = match_listing(store, inv.company, inv.title)
        same = _same_invite(store, inv.company, inv.kind)
        if same is not None:                    # the same company + kind again: link this email to the existing invite
            _link_invite_message(store, same["id"], thread_id, message_id)
            if listing_id and not same["listing_id"]:
                store.conn.execute("UPDATE job_invites SET listing_id=? WHERE id=?", (listing_id, same["id"]))
            if not same["deadline"] and inv.deadline:          # the earlier email had none: use this email's own
                store.conn.execute("UPDATE job_invites SET deadline=?, deadline_text=?, deadline_has_time=? WHERE id=?",
                                   (inv.deadline, inv.deadline_text, int(inv.deadline_has_time), same["id"]))
            store.conn.commit()
            if listing_id:
                link_thread(store, listing_id, thread_id, "invite")
            invites_merged += 1
            total += 1
            continue
        cur = store.conn.execute(
            "INSERT OR IGNORE INTO job_invites(source,kind,company,title,deadline,deadline_text,deadline_has_time,"
            "flags_json,link,suggested_status,details,thread_id,message_id,listing_id,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (inv.source, inv.kind, inv.company, inv.title, inv.deadline, inv.deadline_text,
             int(inv.deadline_has_time) if inv.deadline else None, json.dumps(inv.flags), inv.link,
             inv.suggested_status, inv.details, thread_id, message_id, listing_id, _now()))
        store.conn.commit()
        if cur.rowcount:
            _link_invite_message(store, cur.lastrowid, thread_id, message_id)
            total += 1
            new += 1
            if listing_id:
                link_thread(store, listing_id, thread_id, "invite")
                event(store, listing_id, f"invite_{inv.kind}", None, inv.suggested_status,
                      f"{inv.kind} invite; suggested status: {inv.suggested_status} (not applied)")
    return {"listings": total, "new": new, "merged": merged, "invites_merged": invites_merged}


def _norm_invite_company(c: str) -> str:
    return norm_company(c)


def _same_invite(store: Memory, company: str, kind: str):
    """An existing (not merged) invite from the same company with the same kind. Unknown company: never matched."""
    key = _norm_invite_company(company)
    if not key:
        return None
    for r in store.conn.execute("SELECT * FROM job_invites WHERE kind=? AND merged_into IS NULL ORDER BY id", (kind,)):
        if _norm_invite_company(r["company"]) == key:
            return r
    return None


def _link_invite_message(store: Memory, invite_id: int, thread_id: str, message_id: str) -> None:
    store.conn.execute("INSERT OR IGNORE INTO job_invite_messages(invite_id,thread_id,message_id,created_at) VALUES (?,?,?,?)",
                       (invite_id, thread_id, message_id or "", _now()))
    store.conn.commit()


def dedupe_invites(store: Memory) -> int:
    """Fold invites saved before invite dedupe existed: same company + same kind = one invite, all emails linked.
    Invites carry nothing you changed, so this is always safe. Idempotent. Returns how many were folded in."""
    rows = [dict(r) for r in store.conn.execute("SELECT * FROM job_invites ORDER BY id")]
    for r in rows:                                             # every invite's own email is linked to it
        _link_invite_message(store, r["merged_into"] or r["id"], r["thread_id"], r["message_id"])
    keep: dict[tuple, dict] = {}
    folded = 0
    for r in rows:
        if r["merged_into"]:
            continue
        key = (r["kind"], _norm_invite_company(r["company"]))
        if not key[1]:
            continue
        k = keep.get(key)
        if k is None:
            keep[key] = r
            continue
        store.conn.execute("UPDATE job_invites SET merged_into=? WHERE id=?", (k["id"], r["id"]))
        store.conn.execute("UPDATE job_invite_messages SET invite_id=? WHERE invite_id=?", (k["id"], r["id"]))
        if r["listing_id"] and not k["listing_id"]:
            store.conn.execute("UPDATE job_invites SET listing_id=? WHERE id=?", (r["listing_id"], k["id"]))
            k["listing_id"] = r["listing_id"]
        if not k["deadline"] and r["deadline"]:
            store.conn.execute("UPDATE job_invites SET deadline=?, deadline_text=?, deadline_has_time=? WHERE id=?",
                               (r["deadline"], r["deadline_text"], r["deadline_has_time"], k["id"]))
            k["deadline"] = r["deadline"]
        folded += 1
    store.conn.commit()
    if folded:
        store.audit("jobs", "invites.dedupe", {"folded": folded}, f"{folded} duplicate invite(s) folded into one per company + kind")
    return folded


def import_thread(store: Memory, gmail, thread_id: str, *, force: bool = False, dry_run: bool = False) -> dict:
    """Parse every message of one thread and save what is found. Idempotent per thread unless `force`."""
    done = store.conn.execute("SELECT * FROM job_imports WHERE thread_id=?", (thread_id,)).fetchone()
    if done and not force and not dry_run:
        return {"thread_id": thread_id, "skipped": True, "kind": done["kind"], "listings": done["listings"], "new": 0,
                "merged": 0, "note": done["note"]}
    msgs = gmail.get_thread_html(thread_id)
    if not dry_run:
        _backfill_keys(store)
        dedupe_invites(store)
    kinds, notes, listings, new, merged = [], [], 0, 0, 0
    parsed: list[ParseResult] = []
    for m in msgs:
        res = parse_email(m.get("from", ""), m.get("subject", ""), m.get("html", ""), m.get("text", ""))
        parsed.append(res)
        kinds.append(res.kind)
        notes += res.notes
        if not dry_run:
            r = save_result(store, res, thread_id, m.get("id", ""), email_date(m.get("date", "")))
            listings += r["listings"]
            new += r["new"]
            merged += r["merged"] + r.get("invites_merged", 0)
        else:
            listings += len(res.listings) + len(res.invites)
    kind = next((k for k in kinds if k != "unknown"), "unknown")
    if kind == "unknown" and any(p.unverifiable for p in parsed):
        kind = "unverifiable"                                   # nothing imported: every link was a tracking redirect
    note = "; ".join(dict.fromkeys(notes))[:300]
    if not dry_run:
        store.conn.execute("INSERT OR REPLACE INTO job_imports(thread_id,kind,listings,new_count,note,created_at) VALUES (?,?,?,?,?,?)",
                           (thread_id, kind, listings, new, note, _now()))
        store.conn.commit()
        store.audit("jobs", "import", {"thread_id": thread_id}, f"{kind}: {listings} found, {new} new, {merged} duplicate(s) merged" + (f" ({note})" if note else ""))
    return {"thread_id": thread_id, "skipped": False, "kind": kind, "listings": listings, "new": new, "merged": merged,
            "note": note,
            "parsed": parsed if dry_run else None}


_JOBBY = re.compile(r"\b(?:jobs?|internships?|interns?|opportunit(?:y|ies)|hiring|openings?|vacanc(?:y|ies)|roles?|"
                    r"positions?|careers?|recommended for you|apply|applications?|matching your|new (?:jobs|roles)|walk-?in)\b", re.I)
_NOT_JOB = re.compile(r"viewed your profile|who viewed|profile views?|appeared in .*search|your post|posted|commented|"
                      r"reacted|mentioned you|connection|invitation to connect|wants to connect|newsletter|weekly roundup|"
                      r"followers?|endorse|congratulat|birthday|work anniversary|trending|top stories|digest|"
                      r"how .* beat|webinar|you applied|applied for|feedback on your|job applies|shared a post|"
                      r"building .{0,40}skills|^update:|earn (?:inr|rs|₹)|about to lose|hours (?:are )?left|"
                      r"confirm your (?:application|spot|sp)", re.I)


def looks_like_job_alert(subject: str, category: str = "") -> bool:
    """Only these are listed under "Alerts not imported"; everything else from a job site (profile views, posts,
    newsletters) is ignored silently."""
    if category == "job_alert":
        return not _NOT_JOB.search(subject or "")
    return bool(_JOBBY.search(subject or "")) and not _NOT_JOB.search(subject or "")


def pending_threads(store: Memory, limit: int = 20) -> list[str]:
    """Triaged threads that look like job alerts / invites (category job_alert, or sent by LinkedIn, Unstop
    or Internshala) and have not been imported yet. Oldest first, at most `limit`."""
    from email.utils import parseaddr
    from agentco.jobs.model import source_of_host
    done = {r["thread_id"] for r in store.conn.execute("SELECT thread_id FROM job_imports")}
    out = []
    for f in store.list_facts("email:thread:"):
        if not f["key"].endswith(":triage"):
            continue
        tid = f["key"].split(":")[2]
        if tid in done:
            continue
        v = json.loads(f["value"])
        if v.get("category") == "job_alert" or source_of_host(parseaddr(v.get("from", ""))[1].rsplit("@", 1)[-1]):
            out.append(tid)
    return out[:limit]


def backfill_alert_dates(store: Memory, gmail, limit_threads: int = 40) -> dict:
    """Listings saved before alert dates were kept: read their alert emails (read-only) and store the earliest date."""
    rows = store.conn.execute(
        "SELECT DISTINCT t.thread_id FROM job_listing_threads t JOIN job_listings l ON l.id=t.listing_id "
        "WHERE l.alert_date IS NULL AND t.role='alert' LIMIT ?", (limit_threads,)).fetchall()
    filled = failed = 0
    for r in rows:
        try:
            dates = [d for d in (email_date(m.get("date", "")) for m in gmail.get_thread_html(r["thread_id"])) if d]
        except Exception:
            failed += 1
            continue
        if not dates:
            continue
        for l in store.conn.execute("SELECT listing_id FROM job_listing_threads WHERE thread_id=? AND role='alert'",
                                    (r["thread_id"],)).fetchall():
            before = store.conn.execute("SELECT alert_date FROM job_listings WHERE id=?", (l["listing_id"],)).fetchone()[0]
            _set_alert_date(store, l["listing_id"], min(dates))
            filled += int(before is None)
    if rows:
        store.audit("jobs", "backfill_dates", {"threads": len(rows)}, f"{filled} listing date(s) filled, {failed} thread(s) unreadable")
    return {"threads": len(rows), "filled": filled, "failed": failed}


def import_pending(store: Memory, gmail, limit: int = 20) -> dict:
    """Import up to `limit` not-yet-imported alert threads. One unreadable thread never stops the rest."""
    threads = listings = new = failed = merged = 0
    for tid in pending_threads(store, limit):
        try:
            r = import_thread(store, gmail, tid)
        except Exception as e:
            failed += 1
            store.audit("jobs", "import", {"thread_id": tid}, f"failed: {type(e).__name__}", ok=False)
            continue
        threads += 1
        listings += r["listings"]
        new += r["new"]
        merged += r.get("merged", 0)
    try:
        backfill_alert_dates(store, gmail)
    except Exception:
        log_failed = True  # noqa: F841  (dates are a convenience; an import never fails because of them)
    return {"threads": threads, "listings": listings, "new": new, "failed": failed, "merged": merged}


# ---- merging duplicates that were imported before automatic dedupe existed --------------------------------
OWNER_EVENTS = ("status", "linked")          # things only YOU do to a listing
_FILL = ("company", "location", "link", "app_email", "deadline", "deadline_has_time", "posted_at",
         "experience_min_years", "experience_text", "snippet")


def duplicate_groups(store: Memory) -> list[dict]:
    """Listings that are the same job (same normalised company + title + location). A group is SAFE to merge only
    if every copy still has the default status and you never changed it; otherwise it needs your decision."""
    _backfill_keys(store)
    by_key: dict[str, list[dict]] = {}
    for r in store.conn.execute("SELECT * FROM job_listings WHERE merged_into IS NULL AND dedupe_key<>'' ORDER BY id"):
        by_key.setdefault(r["dedupe_key"], []).append(dict(r))
    out = []
    for key, rows in by_key.items():
        if len(rows) < 2:
            continue
        reasons = []
        for r in rows:
            if r["status"] != "new":
                reasons.append(f"#{r['id']} has status {r['status']}")
            kinds = {e["kind"] for e in store.conn.execute("SELECT kind FROM job_events WHERE listing_id=?", (r["id"],))}
            if "status" in kinds and r["status"] == "new":
                reasons.append(f"#{r['id']} had its status changed by you")
            if "linked" in kinds:
                reasons.append(f"#{r['id']} has an email you linked")
        out.append({"key": key, "rows": rows, "safe": not reasons, "reasons": reasons})
    return out


def _merge(store: Memory, rows: list[dict]) -> int:
    keep, others = rows[0], rows[1:]
    now = _now()
    for o in others:
        fill = {k: o[k] for k in _FILL if o[k] not in (None, "") and keep.get(k) in (None, "")}
        if fill:
            store.conn.execute(f"UPDATE job_listings SET {', '.join(k + '=?' for k in fill)}, updated_at=? WHERE id=?",
                               (*fill.values(), now, keep["id"]))
            keep.update(fill)
        for t in store.conn.execute("SELECT * FROM job_listing_threads WHERE listing_id=?", (o["id"],)).fetchall():
            store.conn.execute("INSERT OR IGNORE INTO job_listing_threads(listing_id,thread_id,role,created_at) VALUES (?,?,?,?)",
                               (keep["id"], t["thread_id"], t["role"], t["created_at"]))
        store.conn.execute("DELETE FROM job_listing_threads WHERE listing_id=?", (o["id"],))
        store.conn.execute("UPDATE job_listing_sources SET listing_id=? WHERE listing_id=?", (keep["id"], o["id"]))
        store.conn.execute("INSERT OR IGNORE INTO job_listing_sources(source,source_job_id,listing_id,link,thread_id,created_at)"
                           " VALUES (?,?,?,?,?,?)", (o["source"], o["source_job_id"], keep["id"], o["link"] or "", "", now))
        store.conn.execute("UPDATE job_invites SET listing_id=? WHERE listing_id=?", (keep["id"], o["id"]))
        store.conn.execute("UPDATE job_listings SET merged_into=?, updated_at=? WHERE id=?", (keep["id"], now, o["id"]))
        store.conn.commit()
        event(store, o["id"], "merged_into", None, str(keep["id"]), f"duplicate of #{keep['id']}; merged")
        event(store, keep["id"], "duplicate_merged", None, None, f"#{o['id']} ({o['source']} {o['source_job_id']}) merged in")
    return len(others)


def merge_safe_duplicates(store: Memory) -> dict:
    """Merge every SAFE group (recomputed now, never taken from the request); leave the others alone."""
    groups = duplicate_groups(store)
    merged = groups_done = 0
    for g in groups:
        if g["safe"]:
            merged += _merge(store, g["rows"])
            groups_done += 1
    left = sum(1 for g in groups if not g["safe"])
    store.audit("user", "jobs.merge_duplicates", {"groups": groups_done, "listings": merged, "needs_decision": left},
                f"{groups_done} group(s) merged ({merged} duplicate listing(s)); {left} group(s) need your decision")
    return {"groups": groups_done, "merged": merged, "needs_decision": left}


def set_status(store: Memory, listing_id: int, status: str) -> bool:
    """The ONLY status change. Called from the owner's form handler; appends to the history."""
    if status not in STATUSES:
        return False
    row = store.conn.execute("SELECT status FROM job_listings WHERE id=?", (listing_id,)).fetchone()
    if not row or row["status"] == status:
        return False
    store.conn.execute("UPDATE job_listings SET status=?, updated_at=? WHERE id=?", (status, _now(), listing_id))
    if status == "applied":                            # remember WHEN you applied (first time only) for the follow-up
        store.conn.execute("UPDATE job_listings SET applied_at=COALESCE(applied_at, ?) WHERE id=?", (_now(), listing_id))
    store.conn.commit()
    event(store, listing_id, "status", row["status"], status, "changed by you")
    return True


MAX_DESCRIPTION = 20_000


def save_description(store: Memory, listing_id: int, text: str) -> dict:
    """Store a job description YOU pasted. Untrusted data: control characters out, capped; never fetched by the app.
    An application address inside it is remembered (you still type it to confirm before anything is sent)."""
    from agentco.jobs.model import find_application_email
    clean = "".join(ch if (ch.isprintable() or ch in "\n\t") else " " for ch in (text or "").replace("\r\n", "\n"))
    clean = clean.strip()[:MAX_DESCRIPTION]
    row = store.conn.execute("SELECT source FROM job_listings WHERE id=?", (listing_id,)).fetchone()
    email = find_application_email(clean, row["source"] if row else "") if clean else None
    store.conn.execute("UPDATE job_listings SET description=?, description_at=?, description_email=?, updated_at=? WHERE id=?",
                       (clean or None, _now() if clean else None, email, _now(), listing_id))
    store.conn.commit()
    event(store, listing_id, "description", None, None,
          f"job description {'pasted' if clean else 'removed'} ({len(clean)} characters)")
    return {"length": len(clean), "email": email}
