"""Outreach memory: the people YOU added for a listing, the messages written to them, and an append-only history.
Pure database logic: no Gmail, no model, no sending. Lives only in the local database (data/ is gitignored).

Rules enforced here (in code, whatever the page or the writer says):
  * "Contacted" = a message that was really sent: status sent_by_me (or later replied / no_reply), with its sent_at.
    An email counts as sent ONLY when its approval ended in 'sent'; a dry run, a failure, a block, a cancel or a
    discarded draft is not a send.
  * FIRST messages: never to someone contacted less than AGENTCO_OUTREACH_GAP_DAYS days ago (day 7 is allowed).
  * FOLLOW-UP: at most one per contact, allowed once AGENTCO_FOLLOW_UP_DAYS have passed since the first message
    was sent with no reply (the gap rule does not apply to it).
  * At most AGENTCO_OUTREACH_MAX_PER_DAY outreach email drafts in 24 hours.
  * do_not_contact blocks writing, drafting and marking anything as sent.
"""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr

from agentco import config
from agentco.memory.store import Memory

NAME_MAX, FIELD_MAX, EMAIL_MAX, BODY_MAX, SUBJECT_MAX, LINKEDIN_MAX = 80, 100, 254, 2000, 120, 300
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?"
                      r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?)+$")
LINKEDIN_RE = re.compile(r"^https://(?:[a-z]{2,3}\.)?linkedin\.com/in/[A-Za-z0-9\-_%]{2,100}/?$")
SENT_STATUSES = ("sent_by_me", "replied", "no_reply")
STATUS_LABELS = {"draft": "Draft", "queued": "Gmail draft created", "sent_by_me": "Sent", "replied": "Replied",
                 "no_reply": "No reply", "discarded": "Discarded"}
_LEGAL = re.compile(r"\b(?:pvt|private|ltd|limited|inc|llc|llp|corp|corporation|co|gmbh|plc)\b\.?", re.I)


class OutreachError(Exception):
    """A request that breaks a rule or is not valid. The message is safe to show (the page escapes it)."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(d: datetime) -> str:
    return d.isoformat(timespec="seconds")


def _parse(s: str | None) -> datetime | None:
    if not s:
        return None
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


# ---- validation -------------------------------------------------------------------------------------------------
def _one_line(value, limit: int, label: str, *, required: bool = False) -> str:
    """Untrusted single-line text: no line breaks, NUL or other control characters (header injection), capped."""
    value = value if isinstance(value, str) else ""
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") and ch != " " for ch in value):
        raise OutreachError(f"The {label} must be plain text on one line.")
    value = " ".join(value.split())
    if required and not value:
        raise OutreachError(f"Enter the {label}.")
    if len(value) > limit:
        raise OutreachError(f"The {label} is too long (max {limit} characters).")
    return value


def clean_email(raw) -> str | None:
    raw = raw if isinstance(raw, str) else ""
    if any(ch in raw for ch in "\r\n\0") or any(ord(ch) < 32 for ch in raw):
        raise OutreachError("The email address must be one plain address on one line.")
    raw = raw.strip()
    if not raw:
        return None
    if len(raw) > EMAIL_MAX or not EMAIL_RE.match(raw):
        raise OutreachError("That is not a valid email address (one plain address, like name@company.com).")
    return raw.lower()


def clean_linkedin(raw) -> str | None:
    raw = (raw if isinstance(raw, str) else "").strip()
    if not raw:
        return None
    if not LINKEDIN_RE.match(raw):
        raise OutreachError("The LinkedIn link must look like https://www.linkedin.com/in/their-name.")
    return raw


def norm(s: str) -> str:
    return " ".join(re.sub(r"[^\w]+", " ", (s or "").lower()).split())


def norm_company(s: str) -> str:
    return norm(_LEGAL.sub(" ", s or ""))


# ---- events (append-only) -----------------------------------------------------------------------------------------
def event(store: Memory, kind: str, *, contact_id: int | None = None, message_id: int | None = None, note: str = "") -> None:
    store.conn.execute("INSERT INTO outreach_events(contact_id,message_id,kind,note,at) VALUES (?,?,?,?,?)",
                       (contact_id, message_id, kind, note[:300], _iso(_now())))
    store.conn.commit()


def events(store: Memory, contact_id: int, limit: int = 20) -> list[dict]:
    return [dict(r) for r in store.conn.execute(
        "SELECT * FROM outreach_events WHERE contact_id=? ORDER BY id DESC LIMIT ?", (contact_id, limit))]


# ---- contacts -----------------------------------------------------------------------------------------------------
def add_contact(store: Memory, listing_id: int | None, *, name, title="", company="", email="", linkedin_url="") -> int:
    name = _one_line(name, NAME_MAX, "name", required=True)
    title = _one_line(title, FIELD_MAX, "title")
    company = _one_line(company, FIELD_MAX, "company")
    addr = clean_email(email)
    url = clean_linkedin(linkedin_url)
    if listing_id is not None and not company:
        row = store.conn.execute("SELECT company FROM job_listings WHERE id=?", (listing_id,)).fetchone()
        company = (row["company"] if row else "") or ""
    dup = find_duplicate(store, name=name, company=company, email=addr)
    if dup:
        raise OutreachError(f"{dup['name']} is already in your contacts" +
                            (f" (added for listing #{dup['listing_id']})." if dup["listing_id"] else "."))
    cur = store.conn.execute(
        "INSERT INTO outreach_contacts(listing_id,name,title,company,email,linkedin_url,do_not_contact,source,created_at)"
        " VALUES (?,?,?,?,?,?,0,'manual',?)", (listing_id, name, title, company, addr, url, _iso(_now())))
    store.conn.commit()
    cid = cur.lastrowid
    event(store, "contact_added", contact_id=cid, note="added by you")
    store.audit("user", "outreach.contact_added", {"contact_id": cid, "listing_id": listing_id}, "contact saved locally")
    return cid


def find_duplicate(store: Memory, *, name: str, company: str, email: str | None) -> dict | None:
    if email:
        r = store.conn.execute("SELECT * FROM outreach_contacts WHERE email=?", (email,)).fetchone()
        if r:
            return dict(r)
    key = (norm(name), norm_company(company))
    for r in store.conn.execute("SELECT * FROM outreach_contacts"):
        if (norm(r["name"]), norm_company(r["company"])) == key:
            return dict(r)
    return None


def get_contact(store: Memory, cid: int) -> dict | None:
    r = store.conn.execute("SELECT * FROM outreach_contacts WHERE id=?", (cid,)).fetchone()
    return dict(r) if r else None


def contacts_for_listing(store: Memory, listing_id: int) -> list[dict]:
    """People added for this listing, people already written to about it, and people at the same company."""
    row = store.conn.execute("SELECT company FROM job_listings WHERE id=?", (listing_id,)).fetchone()
    company = norm_company(row["company"]) if row and row["company"] else ""
    out = []
    for r in store.conn.execute("SELECT * FROM outreach_contacts ORDER BY id"):
        mine = r["listing_id"] == listing_id or store.conn.execute(
            "SELECT 1 FROM outreach_messages WHERE contact_id=? AND listing_id=?", (r["id"], listing_id)).fetchone()
        if mine or (company and norm_company(r["company"]) == company):
            out.append(dict(r))
    return out


def set_do_not_contact(store: Memory, cid: int, value: bool) -> None:
    store.conn.execute("UPDATE outreach_contacts SET do_not_contact=? WHERE id=?", (1 if value else 0, cid))
    store.conn.commit()
    event(store, "do_not_contact" if value else "contact_allowed", contact_id=cid, note="set by you")
    store.audit("user", "outreach.do_not_contact", {"contact_id": cid, "value": bool(value)}, "updated")


# ---- messages -----------------------------------------------------------------------------------------------------
def get_message(store: Memory, mid: int) -> dict | None:
    r = store.conn.execute("SELECT * FROM outreach_messages WHERE id=?", (mid,)).fetchone()
    return dict(r) if r else None


def messages_for(store: Memory, cid: int) -> list[dict]:
    return [dict(r) for r in store.conn.execute(
        "SELECT * FROM outreach_messages WHERE contact_id=? ORDER BY id DESC", (cid,))]


def save_generated(store: Memory, cid: int, listing_id: int, kind: str, out: dict) -> list[int]:
    """Store a checked pair (email + LinkedIn note) as two drafts. Older unsent drafts of the same kind are discarded."""
    stale = [r["id"] for r in store.conn.execute(
        "SELECT id FROM outreach_messages WHERE contact_id=? AND listing_id=? AND kind=? AND status='draft'",
        (cid, listing_id, kind))]
    for mid in stale:
        _set(store, mid, "discarded", note="replaced by a newer draft")
    now = _iso(_now())
    ids = []
    for channel, subject, body in (("email", out["subject"], out["body"]), ("linkedin", "", out["linkedin_note"])):
        cur = store.conn.execute(
            "INSERT INTO outreach_messages(contact_id,listing_id,channel,kind,subject,body,status,created_at)"
            " VALUES (?,?,?,?,?,?,'draft',?)", (cid, listing_id, channel, kind, subject, body, now))
        ids.append(cur.lastrowid)
    store.conn.commit()
    event(store, "generated", contact_id=cid, message_id=ids[0], note=f"{kind} written (email + LinkedIn note); not sent")
    store.audit("outreach", "outreach.generated", {"contact_id": cid, "listing_id": listing_id, "kind": kind},
                "outreach written (not sent anywhere)")
    return ids


def save_edit(store: Memory, mid: int, subject, body) -> dict:
    """Your edit of a draft. Shape is enforced (one-line subject, lengths); content is yours."""
    m = get_message(store, mid)
    if not m:
        raise OutreachError("That message no longer exists.")
    if m["status"] != "draft":
        raise OutreachError("Only a draft can be edited here (a created Gmail draft is edited in Compose).")
    body = (body if isinstance(body, str) else "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if "\0" in body or not body:
        raise OutreachError("The message is empty.")
    if m["channel"] == "email":
        subject = _one_line(subject, SUBJECT_MAX, "subject", required=True)
        if len(body) > BODY_MAX:
            raise OutreachError(f"The email is too long (max {BODY_MAX} characters).")
    else:
        subject = ""
        if len(body) > LINKEDIN_MAX:
            raise OutreachError(f"The LinkedIn note is too long ({len(body)} characters; LinkedIn allows {LINKEDIN_MAX}).")
    store.conn.execute("UPDATE outreach_messages SET subject=?, body=? WHERE id=?", (subject, body, mid))
    store.conn.commit()
    event(store, "edited", contact_id=m["contact_id"], message_id=mid, note="edited by you")
    return get_message(store, mid)


def _set(store: Memory, mid: int, status: str, *, note: str | None = None, **cols) -> None:
    sets, args = ["status=?"], [status]
    if note is not None:
        sets.append("status_note=?")
        args.append(note)
    for k, v in cols.items():
        assert k in ("sent_at", "follow_up_due", "thread_id")
        sets.append(f"{k}=?")
        args.append(v)
    store.conn.execute(f"UPDATE outreach_messages SET {', '.join(sets)} WHERE id=?", (*args, mid))
    store.conn.commit()


def discard(store: Memory, mid: int) -> None:
    m = get_message(store, mid)
    if not m or m["status"] != "draft":
        raise OutreachError("Only a draft can be discarded here.")
    _set(store, mid, "discarded", note="discarded by you")
    event(store, "discarded", contact_id=m["contact_id"], message_id=mid, note="discarded by you")


# ---- the rules ----------------------------------------------------------------------------------------------------
def last_sent_at(store: Memory, cid: int, *, exclude: int | None = None) -> datetime | None:
    q = ",".join("?" for _ in SENT_STATUSES)
    rows = store.conn.execute(f"SELECT id, sent_at FROM outreach_messages WHERE contact_id=? AND status IN ({q}) "
                              "AND sent_at IS NOT NULL", (cid, *SENT_STATUSES)).fetchall()
    times = [_parse(r["sent_at"]) for r in rows if r["id"] != exclude]
    return max(times) if times else None


def first_sent(store: Memory, cid: int) -> dict | None:
    """The latest FIRST message that was really sent to this person."""
    q = ",".join("?" for _ in SENT_STATUSES)
    r = store.conn.execute(f"SELECT * FROM outreach_messages WHERE contact_id=? AND kind='first' AND status IN ({q}) "
                           "AND sent_at IS NOT NULL ORDER BY sent_at DESC LIMIT 1", (cid, *SENT_STATUSES)).fetchone()
    return dict(r) if r else None


def has_reply(store: Memory, cid: int) -> bool:
    return store.conn.execute("SELECT 1 FROM outreach_messages WHERE contact_id=? AND status='replied'",
                              (cid,)).fetchone() is not None


def first_block_reason(store: Memory, contact: dict, listing_id: int, *, exclude: int | None = None) -> str | None:
    """Why a FIRST message to this person cannot be written / sent now (None = allowed)."""
    if contact["do_not_contact"]:
        return "You marked this person Do not contact."
    q = ",".join("?" for _ in SENT_STATUSES)
    if store.conn.execute(f"SELECT 1 FROM outreach_messages WHERE contact_id=? AND listing_id=? AND kind='first' "
                          f"AND status IN ({q}) AND id IS NOT ?", (contact["id"], listing_id, *SENT_STATUSES, exclude)).fetchone():
        return "You already contacted this person about this listing. A follow-up is offered later if there is no reply."
    last = last_sent_at(store, contact["id"], exclude=exclude)
    if last is not None:
        ready = last + timedelta(days=config.OUTREACH_GAP_DAYS)
        if _now() < ready:
            return (f"You contacted this person on {last:%d %b %Y}. To avoid contacting someone twice within "
                    f"{config.OUTREACH_GAP_DAYS} days, a new first message is possible from {ready:%d %b %Y}.")
    return None


def follow_up_block_reason(store: Memory, contact: dict, *, exclude: int | None = None) -> str | None:
    """Why a FOLLOW-UP cannot be written / sent now (None = allowed). The gap rule does NOT apply here."""
    if contact["do_not_contact"]:
        return "You marked this person Do not contact."
    first = first_sent(store, contact["id"])
    if not first:
        return "A follow-up needs a first message that was really sent."
    if has_reply(store, contact["id"]):
        return "This person replied: no follow-up needed."
    q = ",".join("?" for _ in ("queued", *SENT_STATUSES))
    if store.conn.execute(f"SELECT 1 FROM outreach_messages WHERE contact_id=? AND kind='follow_up' AND status IN ({q}) "
                          "AND id IS NOT ?", (contact["id"], "queued", *SENT_STATUSES, exclude)).fetchone():
        return "You already followed up once with this person (one follow-up at most)."
    due = _parse(first["sent_at"]) + timedelta(days=config.FOLLOW_UP_DAYS)
    if _now() < due:
        return f"A follow-up is possible from {due:%d %b %Y} ({config.FOLLOW_UP_DAYS} days after your message) if there is no reply."
    return None


def block_reason(store: Memory, contact: dict, listing_id: int, kind: str, *, exclude: int | None = None) -> str | None:
    if kind == "follow_up":
        return follow_up_block_reason(store, contact, exclude=exclude)
    return first_block_reason(store, contact, listing_id, exclude=exclude)


def next_kind(store: Memory, contact: dict, listing_id: int) -> str:
    """What the Generate button writes for this person and listing: a follow-up once a first message about it was sent."""
    q = ",".join("?" for _ in SENT_STATUSES)
    sent_here = store.conn.execute(f"SELECT 1 FROM outreach_messages WHERE contact_id=? AND listing_id=? AND kind='first' "
                                   f"AND status IN ({q})", (contact["id"], listing_id, *SENT_STATUSES)).fetchone()
    return "follow_up" if sent_here else "first"


def emails_drafted_last_day(store: Memory) -> int:
    since = _iso(_now() - timedelta(days=1))
    return store.conn.execute("SELECT count(*) FROM outreach_events WHERE kind='email_draft' AND at >= ?",
                              (since,)).fetchone()[0]


def check_daily_cap(store: Memory) -> None:
    if emails_drafted_last_day(store) >= config.OUTREACH_MAX_PER_DAY:
        raise OutreachError(f"Daily outreach limit reached ({config.OUTREACH_MAX_PER_DAY} emails in 24 hours). "
                            "Try again tomorrow.")


# ---- state changes from your actions and from the approval pipeline ------------------------------------------------
def _mark_sent(store: Memory, m: dict, sent_at: datetime, how: str) -> None:
    due = _iso(sent_at + timedelta(days=config.FOLLOW_UP_DAYS))
    _set(store, m["id"], "sent_by_me", note=how, sent_at=_iso(sent_at), follow_up_due=due)
    event(store, "sent", contact_id=m["contact_id"], message_id=m["id"], note=how)
    # the other channel's unsent draft of the same message is not needed any more (never contact someone twice)
    for r in store.conn.execute("SELECT id FROM outreach_messages WHERE contact_id=? AND listing_id IS ? AND kind=? "
                                "AND status='draft' AND id!=?", (m["contact_id"], m["listing_id"], m["kind"], m["id"])):
        _set(store, r["id"], "discarded", note="not needed: you reached this person through the other channel")


def mark_linkedin_sent(store: Memory, mid: int) -> None:
    """'I sent it' on a LinkedIn note: you sent it yourself on LinkedIn (the app never does)."""
    m = get_message(store, mid)
    if not m or m["channel"] != "linkedin" or m["status"] != "draft":
        raise OutreachError("Only an unsent LinkedIn note can be marked as sent.")
    contact = get_contact(store, m["contact_id"])
    reason = block_reason(store, contact, m["listing_id"], m["kind"], exclude=mid)
    if reason:
        raise OutreachError(reason)
    if store.conn.execute("SELECT 1 FROM outreach_messages WHERE contact_id=? AND listing_id IS ? AND kind=? "
                          "AND status='queued'", (m["contact_id"], m["listing_id"], m["kind"])).fetchone():
        raise OutreachError("An email to this person is already waiting in Gmail. Discard it first, so this person "
                            "is not contacted twice.")
    _mark_sent(store, m, _now(), "sent by you on LinkedIn")
    store.audit("user", "outreach.linkedin_sent", {"message_id": mid}, "marked sent by you (LinkedIn; the app sends nothing)")


def mark_queued(store: Memory, mid: int, thread_id: str) -> None:
    m = get_message(store, mid)
    _set(store, mid, "queued", note="", thread_id=thread_id)
    event(store, "email_draft", contact_id=m["contact_id"], message_id=mid, note=f"Gmail draft created (thread {thread_id}); not sent")


def mark_replied(store: Memory, mid: int) -> None:
    m = get_message(store, mid)
    if not m or m["status"] not in ("sent_by_me", "no_reply"):
        raise OutreachError("Only a sent message can be marked as replied.")
    _set(store, mid, "replied", note="you confirmed a reply")
    event(store, "replied", contact_id=m["contact_id"], message_id=mid, note="confirmed by you")


def mark_no_reply(store: Memory, mid: int) -> None:
    m = get_message(store, mid)
    if not m or m["status"] != "sent_by_me":
        raise OutreachError("Only a sent message can be marked as having no reply.")
    _set(store, mid, "no_reply", note="marked by you")
    event(store, "no_reply", contact_id=m["contact_id"], message_id=mid, note="marked by you")


APPROVAL_NOTES = {
    "pending": "Approved: it will be sent when the countdown ends, unless you Undo it.",
    "sending": "Sending now.",
    "dryrun": "Dry run only: sending was off, so nothing was sent. Turn sending on and approve it again to send it.",
    "failed": "Sending failed, so nothing is recorded as sent{err}. Check your Gmail Sent folder before trying again.",
    "blocked": "Sending was blocked{err}. Nothing was sent.",
    "cancelled": "The send was cancelled{err}. Nothing was sent.",
    "rejected": "You rejected the draft. Nothing was sent.",
}


def sync(store: Memory, mid: int) -> dict:
    """Bring a queued email up to date with the approval pipeline. ONLY an approval that ended in 'sent' makes it
    sent_by_me (with that time). Dry run / failed / blocked / cancelled keep it queued with the reason; a discarded
    Gmail draft returns it to draft."""
    m = get_message(store, mid)
    if not m or m["status"] != "queued" or not m["thread_id"]:
        return m
    sent = store.conn.execute("SELECT resolved_at FROM approvals WHERE thread_id=? AND status='sent' "
                              "ORDER BY id LIMIT 1", (m["thread_id"],)).fetchone()
    if sent:
        _mark_sent(store, m, _parse(sent["resolved_at"]) or _now(), "sent from the app after your approval")
        return get_message(store, mid)
    last = store.conn.execute("SELECT status, error FROM approvals WHERE thread_id=? ORDER BY id DESC LIMIT 1",
                              (m["thread_id"],)).fetchone()
    meta = store.get_fact(f"compose:{m['thread_id']}")
    if meta and json.loads(meta["value"]).get("status") == "discarded" and not (last and last["status"] in ("pending", "sending")):
        _set(store, mid, "draft", note="You discarded the Gmail draft; nothing was sent. It is a draft here again.", thread_id=None)
        event(store, "back_to_draft", contact_id=m["contact_id"], message_id=mid, note="Gmail draft discarded; not sent")
        return get_message(store, mid)
    if last:
        err = f" ({' '.join((last['error'] or '').split())[:160]})" if last["error"] else ""
        note = APPROVAL_NOTES.get(last["status"], "").format(err=err)
    else:
        note = "Gmail draft created, not sent. Open it, check it, then Review & approve (you type the address to confirm it)."
    if note != m["status_note"]:
        _set(store, mid, "queued", note=note)
    return get_message(store, mid)


def detect_replies(store: Memory, cid: int) -> list[dict]:
    """Emails that Check mail saw FROM this contact's address after you wrote to them. Only a suggestion: you confirm."""
    c = get_contact(store, cid)
    if not c or not c["email"]:
        return []
    msgs = [m for m in messages_for(store, cid) if m["status"] == "sent_by_me" and m["sent_at"]]
    if not msgs:
        return []
    since = min(_parse(m["sent_at"]) for m in msgs)
    found = []
    for f in store.list_facts("email:thread:"):
        if not f["key"].endswith(":triage"):
            continue
        try:
            sender = parseaddr(json.loads(f["value"]).get("from", ""))[1].lower()
        except (ValueError, AttributeError):
            continue
        if sender == c["email"] and (_parse(f["updated_at"]) or since) >= since:
            tid = f["key"].split(":")[2]
            found.append({"thread_id": tid, "message_id": msgs[0]["id"]})
            if not store.conn.execute("SELECT 1 FROM outreach_events WHERE contact_id=? AND kind='reply_suggested' "
                                      "AND note=?", (cid, f"thread {tid}")).fetchone():
                event(store, "reply_suggested", contact_id=cid, message_id=msgs[0]["id"], note=f"thread {tid}")
    return found
