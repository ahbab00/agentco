"""Draft snapshots and the content hash that approvals are bound to. No Gmail, no sending."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from email.utils import getaddresses
from typing import NamedTuple

# ---- attachments (limits shared by the library, the review screen and the sender) ---------------
ALLOWED_EXT = {"pdf": "application/pdf", "doc": "application/msword", "txt": "text/plain",
               "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
               "png": "image/png", "jpg": "image/jpeg"}
MAX_ATTACH_FILE = 10 * 1024 * 1024        # bytes per file
MAX_ATTACH_TOTAL = 20 * 1024 * 1024       # bytes per email


class Att(NamedTuple):
    """One attachment of a Gmail draft as the app sees it: name, type, size and the SHA-256 of its bytes."""
    filename: str
    mime: str
    size: int
    sha256: str


@dataclass(frozen=True)
class AttachmentData:
    """An attachment WITH its bytes, as handed to the Gmail client to build a multipart draft."""
    filename: str
    mime: str
    data: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


def ext_of(filename: str) -> str:
    return filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


def attachment_problems(atts) -> list[str]:
    """Why this attachment list may not be sent (type not allowed, too big). Empty list = fine."""
    out, total = [], 0
    for a in atts:
        total += a.size
        if ext_of(a.filename) not in ALLOWED_EXT and ext_of(a.filename) != "jpeg":
            out.append(f"{a.filename}: this file type is not allowed")
        if a.size > MAX_ATTACH_FILE:
            out.append(f"{a.filename}: larger than {MAX_ATTACH_FILE // (1024 * 1024)} MB")
    if total > MAX_ATTACH_TOTAL:
        out.append(f"attachments total more than {MAX_ATTACH_TOTAL // (1024 * 1024)} MB")
    return out


def parse_addresses(value: str) -> list[str]:
    """'A <a@x.com>, b@y.com' -> ['a@x.com', 'b@y.com'] (lowercased, de-duplicated, sorted)."""
    return sorted({a.strip().lower() for _, a in getaddresses([value or ""]) if a.strip()})


def compute_hash(thread_id: str, to: str, cc: str, bcc: str, subject: str, body: str,
                 attachments=()) -> str:
    """SHA-256 over (thread_id, to, cc, bcc, subject, body, attachment names + SHA-256s), canonicalised
    so that harmless differences (address order/case, CRLF vs LF, trailing whitespace, attachment order)
    don't change it. With no attachments the hash is exactly what it was before attachments existed."""
    canon = {
        "thread_id": thread_id,
        "to": parse_addresses(to), "cc": parse_addresses(cc), "bcc": parse_addresses(bcc),
        "subject": (subject or "").strip(),
        "body": (body or "").replace("\r\n", "\n").rstrip(),
    }
    if attachments:
        canon["attachments"] = sorted([a[0], a[3]] for a in attachments)      # (filename, sha256)
    blob = json.dumps(canon, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DraftSnapshot:
    draft_id: str
    thread_id: str
    to: str
    cc: str
    bcc: str
    subject: str
    body: str
    attachments: tuple = ()

    @classmethod
    def from_gmail(cls, d: dict) -> "DraftSnapshot":
        atts = tuple(Att(a["filename"], a.get("mime", ""), int(a.get("size", 0)), a["sha256"])
                     for a in d.get("attachments") or [])
        return cls(draft_id=d["id"], thread_id=d["thread_id"], to=d["to"], cc=d["cc"], bcc=d["bcc"],
                   subject=d["subject"], body=d["body"], attachments=atts)

    @property
    def content_hash(self) -> str:
        return compute_hash(self.thread_id, self.to, self.cc, self.bcc, self.subject, self.body,
                            self.attachments)

    @property
    def attachment_dicts(self) -> list[dict]:
        return [a._asdict() for a in self.attachments]

    @property
    def recipients(self) -> list[str]:
        return sorted(set(parse_addresses(self.to) + parse_addresses(self.cc) + parse_addresses(self.bcc)))


# ---- recipient review (shared by the approve screen and the sender; pure, no Gmail) ------------

NOREPLY_RE = re.compile(r"(^|[._+-])(no[._-]?reply|do[._-]?not[._-]?reply|donotreply|noreply)([._+0-9-]|$)", re.I)


def is_noreply(addr: str) -> bool:
    """noreply@, no-reply@, do-not-reply@, donotreply@, ... (local part only)."""
    return bool(NOREPLY_RE.search(addr.split("@")[0]))


def thread_participants(thread: dict) -> set[str]:
    """Every address in From/To/Cc of the thread's messages. (Reply-To is deliberately NOT included.)"""
    out: set[str] = set()
    for m in thread.get("messages", []):
        for key in ("from", "to", "cc"):
            out.update(parse_addresses(m.get(key, "") or ""))
    return out


REASON_OLD = "not a participant in this thread"
REASON_NOT_ENTERED = "this address was not entered in the app (it was added or changed outside it, for example in Gmail)"


def review_recipients(snap: "DraftSnapshot", participants: set[str], me: str, max_recipients: int, *,
                      entered: dict | None = None, strict: bool = False, sent_before: set[str] | None = None) -> dict:
    """What has to be confirmed before this draft may go out, and how each recipient is vouched for.

    A recipient needs NO typing if it is you, OR (unless `strict`) it appears in the same field of the
    app-entered list `entered`, OR it is in `participants` (thread participants for a reply, confirmed
    contacts for a composed email). Everything else must be typed. With no stored list (`entered` is
    None) or in strict mode this is the old rule. The no-reply rule is separate and always applies.
    """
    me = me.lower()
    use_entered = entered is not None and not strict
    rows, new, reasons = [], [], {}
    for field in ("to", "cc", "bcc"):
        for a in parse_addresses(getattr(snap, field)):
            if a == me:
                trust = "you"
            elif use_entered and a in entered.get(field, []):
                trust = "entered"
            elif a in participants:
                trust = "participant"
            else:
                trust = "unconfirmed"
                if a not in reasons:
                    new.append(a)
                    reasons[a] = REASON_NOT_ENTERED if use_entered else REASON_OLD
            rows.append({"field": field, "address": a, "trust": trust, "noreply": is_noreply(a),
                         "new_recipient": sent_before is not None and a != me and a not in sent_before})
    recipients = snap.recipients
    return {
        "recipients": recipients,
        "count": len(recipients),
        "too_many": len(recipients) > max_recipients,
        "new": new,                                                           # addresses that must be typed
        "reasons": reasons,
        "noreply": [a for a in recipients if is_noreply(a)],                    # no-reply style (always confirmed)
        "rows": rows,
        "entered_known": use_entered,
    }


def required_confirmations(review: dict) -> dict[str, str]:
    """{address: why it must be typed to confirm}."""
    need: dict[str, str] = {}
    for a in review["new"]:
        need[a] = review.get("reasons", {}).get(a, REASON_OLD)
    for a in review["noreply"]:
        need[a] = (need[a] + "; " if a in need else "") + "no-reply style address"
    return need


# ---- placeholders the drafting agent leaves for things only the owner knows ----------------------
PLACEHOLDER_RE = re.compile(r"\[(?:CONFIRM\b[^\]\n]{0,60}|[A-Z][A-Z0-9 _/&'.,:-]{2,60})\]")


def find_placeholders(*texts: str) -> list[str]:
    """['[YOUR AVAILABILITY]', ...] in order of appearance, de-duplicated. Review/approve is blocked
    while any remain."""
    seen: list[str] = []
    for t in texts:
        for m in PLACEHOLDER_RE.findall(t or ""):
            if m not in seen:
                seen.append(m)
    return seen


MAX_INSTRUCTION = 500


def clean_instruction(text: str) -> str:
    """The owner's free-text guidance: control characters out, whitespace collapsed, length capped."""
    text = "".join(ch if (ch.isprintable() or ch == " ") else " " for ch in (text or ""))
    return " ".join(text.split())[:MAX_INSTRUCTION]


# ---- composing a NEW email from a topic + description --------------------------------------------
MAX_TOPIC = 120
MAX_DESCRIPTION = 4000
MAX_SUBJECT = 150
MAX_COMPOSE_BODY = 5000
EMAIL_RE = re.compile(r"^[^@\s,;<>\"']+@[^@\s,;<>\"']+\.[^@\s,;<>\"']+$")


def parse_to_field(raw: str, max_recipients: int) -> list[str]:
    """The To box -> bare, lowercased, de-duplicated addresses. Raises ValueError with a message
    that is safe to show. No line breaks, no semicolons, only plain addresses (a 'Name <a@b.c>'
    form is reduced to the address)."""
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("Enter at least one recipient.")
    if any(ch in raw for ch in "\r\n\0;"):
        raise ValueError("Recipients must be separated by commas, on one line.")
    parts = [p for p in raw.split(",") if p.strip()]
    found = [a for _, a in getaddresses(parts)]
    if len(found) != len(parts) or not all(EMAIL_RE.match(a) for a in found):
        raise ValueError("One of the recipients is not a valid email address.")
    out = sorted({a.lower() for a in found})
    if len(out) > max_recipients:
        raise ValueError(f"At most {max_recipients} recipients per email.")
    return out


def validate_composed(subject: object, body: object) -> tuple[str, str]:
    """Validate what the compose agent returned BEFORE it goes anywhere near Gmail."""
    if not isinstance(subject, str) or not isinstance(body, str):
        raise ValueError("the agent did not return a subject and a body")
    if any(ch in subject for ch in "\r\n\0\u2028\u2029") or any(ord(c) < 32 for c in subject):
        raise ValueError("the generated subject must be a single line")       # header injection
    subject = " ".join(subject.split())
    if not subject:
        raise ValueError("the generated subject is empty")
    if len(subject) > MAX_SUBJECT:
        raise ValueError(f"the generated subject is longer than {MAX_SUBJECT} characters")
    body = body.replace("\r\n", "\n").replace("\r", "\n").strip()
    if "\0" in body:
        raise ValueError("the generated body contains invalid characters")
    if not body:
        raise ValueError("the generated body is empty")
    if len(body) > MAX_COMPOSE_BODY:
        raise ValueError(f"the generated body is longer than {MAX_COMPOSE_BODY} characters")
    return subject, body


def clean_text_field(text: str, limit: int, *, multiline: bool) -> str:
    """Topic / description: drop control characters (keep newlines in the description), trim, cap."""
    keep = "\n" if multiline else ""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(ch if (ch.isprintable() or ch in keep) else " " for ch in text)
    if not multiline:
        text = " ".join(text.split())
    return text.strip()[:limit]
