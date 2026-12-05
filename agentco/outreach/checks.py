"""Checks on every outreach message the writer returns, in code (the writer is not trusted). Nothing that fails is shown
as if it were fine: the writer gets one more try with the failed checks, then the problems are reported.

  * exactly the expected fields; a one-line subject (no line breaks: header injection) of 1-120 characters;
  * email body 60-90 words, LinkedIn note 1-300 characters;
  * honesty (shared with the apply package, agentco/jobs/honesty.py): no skill, tool or "N years" that is not in
    your profile;
  * every item in "claims" is verified whole-word against your profile, and at least one of them (the proof point)
    really appears in the email;
  * the role and the company are mentioned;
  * no flattery, no "perfect fit", no generic openers;
  * no claim of having applied unless the listing's status says you did;
  * no link and no email address that is not in your profile (an injected listing could ask for one).
"""
from __future__ import annotations

import re

from agentco.jobs import honesty

KEYS = {"email_subject", "email_body", "linkedin_note", "claims"}
SUBJECT_MAX = 120
BODY_WORDS = (60, 90)
LINKEDIN_MAX = 300

BANNED = [
    "perfect fit", "perfect match", "ideal candidate", "dream company", "dream job", "dream role", "huge fan", "big fan",
    "amazing", "incredible", "esteemed", "world-class", "world class", "visionary", "rockstar", "ninja",
    "I hope this email finds you well", "I hope this message finds you well", "I hope you are doing well",
    "I hope you're doing well", "I came across your profile", "I stumbled upon your profile",
    "I am writing to express my interest", "I'm writing to express my interest", "I am reaching out to express",
    "To whom it may concern",
]


def _phrase_rx(p: str) -> re.Pattern:
    body = re.escape(p).replace(r"\ ", r"\s+").replace("'", "['’]")
    return re.compile(r"(?<!\w)" + body + r"(?!\w)", re.I)


_BANNED_RX = [(p, _phrase_rx(p)) for p in BANNED]
APPLIED_RX = re.compile(r"\b(?:I(?:'ve|’ve| have)?\s+(?:already\s+|recently\s+|just\s+)?applied|"
                        r"my\s+(?:recent\s+)?application|I\s+(?:have\s+)?submitted)\b", re.I)
LINK_RX = re.compile(r"(?:https?://|www\.)\S+|[\w.+-]+@[\w-]+(?:\.[\w-]+)+", re.I)
_LEGAL = re.compile(r"\b(?:pvt|private|ltd|limited|inc|llc|llp|corp|corporation|co|gmbh|plc)\b\.?", re.I)
_STOP = {"and", "the", "for", "with", "of", "in", "at", "to", "a", "an", "or"}


def _norm(s: str) -> str:
    return " ".join(re.sub(r"[^\w+#]+", " ", (s or "").lower()).split())


def _has_phrase(needle: str, hay: str) -> bool:
    n = _norm(needle)
    return bool(n) and re.search(r"(?<![\w+#])" + re.escape(n) + r"(?![\w+#])", _norm(hay)) is not None


def role_core(title: str) -> str:
    """'Machine Learning Engineer - GenAI (Remote)' -> 'Machine Learning Engineer'."""
    core = re.split(r"\s+[-–—|]\s+|[(\[,/|]", title or "", maxsplit=1)[0]
    return core.strip() or (title or "")


def company_core(company: str) -> str:
    return " ".join(_LEGAL.sub(" ", company or "").split())


def mentions_role(title: str, text: str) -> bool:
    core = role_core(title)
    if _has_phrase(core, text):
        return True
    words = [w for w in _norm(core).split() if w not in _STOP]
    hay = set(_norm(text).split())
    return bool(words) and all(w in hay or w.rstrip("s") in hay for w in words)


def _claim_in_text(claim: str, text: str) -> bool:
    pieces = [p.strip(" ()") for p in re.split(r"\s*(?:/|,|\band\b|&|\+(?=\s))\s*", claim) if p.strip(" ()")]
    return bool(pieces) and all(_has_phrase(p, text) for p in pieces)


def check(out, profile_text: str, listing: dict, *, applied: bool) -> tuple[dict | None, list[str]]:
    """-> (clean message, []) or (None, problems)."""
    if not isinstance(out, dict) or set(out) != KEYS:
        return None, ["the answer did not have exactly the expected fields"]
    if not all(isinstance(out[k], str) for k in KEYS - {"claims"}) or not isinstance(out["claims"], list) \
            or not all(isinstance(c, str) for c in out["claims"]):
        return None, ["the answer had fields of the wrong type"]
    raw_subject = out["email_subject"]
    body = out["email_body"].replace("\r\n", "\n").replace("\r", "\n").strip()
    note = out["linkedin_note"].replace("\r\n", "\n").replace("\r", "\n").strip()
    claims = [" ".join(c.split()) for c in out["claims"] if c.strip()]
    problems = []
    if any(ch in raw_subject for ch in "\r\n\0  ") or any(ord(ch) < 32 for ch in raw_subject):
        problems.append("the subject must be a single line")
    subject = " ".join(raw_subject.split())
    if not 1 <= len(subject) <= SUBJECT_MAX:
        problems.append(f"the subject has {len(subject)} characters; it must have 1 to {SUBJECT_MAX}")
    n = honesty.word_count(body)
    if not BODY_WORDS[0] <= n <= BODY_WORDS[1]:
        problems.append(f"the email has {n} words; it must have {BODY_WORDS[0]} to {BODY_WORDS[1]}")
    if not note or len(note) > LINKEDIN_MAX:
        problems.append(f"the LinkedIn note has {len(note)} characters; it must have 1 to {LINKEDIN_MAX}")
    if "\0" in body or "\0" in note:
        problems.append("the text contains invalid characters")
    text = "\n".join((subject, body, note))
    problems += honesty.problems(text, claims, profile_text)
    if not claims:
        problems.append("no proof point from your profile was given")
    elif not any(_claim_in_text(c, body) for c in claims):
        problems.append("the email does not contain any of the proof points it claims")
    whole = subject + "\n" + body
    if listing.get("company") and not _has_phrase(company_core(listing["company"]), whole):
        problems.append(f"the email does not mention the company ({company_core(listing['company'])})")
    if listing.get("title") and not mentions_role(listing["title"], whole):
        problems.append(f"the email does not mention the role ({role_core(listing['title'])})")
    for phrase, rx in _BANNED_RX:
        if rx.search(text):
            problems.append(f"uses the phrase {phrase!r}")
    if not applied and APPLIED_RX.search(text):
        problems.append("says you applied, but this listing's status does not say you did")
    low_profile = profile_text.lower()
    for m in set(LINK_RX.findall(text)):
        if m.lower().rstrip(".,;:)") not in low_profile:
            problems.append(f"contains a link or address that is not in your profile ({m[:40]})")
    if problems:
        return None, sorted(set(problems))
    return {"subject": subject, "body": body, "linkedin_note": note, "claims": claims}, []


async def write_checked(writer, profile_text: str, listing: dict, contact: dict, *, applied: bool, kind: str = "first",
                        previous: str = "", tries: int = 2) -> tuple[dict | None, list[str]]:
    """Ask the writer; on failed checks ask once more, telling it what failed. `contact` must carry name / title /
    company only (never an address). Login / network errors are raised to the caller."""
    person = {k: contact.get(k, "") for k in ("name", "title", "company")}
    feedback: list[str] | None = None
    problems: list[str] = []
    for _ in range(tries):
        res = await writer(profile_text, listing, person, applied=applied, kind=kind, previous=previous, feedback=feedback)
        if res.get("is_error") or not res.get("structured"):
            problems = ["the writer did not return a usable answer"]
        else:
            got, problems = check(res["structured"], profile_text, listing, applied=applied)
            if got:
                return got, []
        feedback = problems
    return None, problems


def edit_warnings(subject: str, body: str, profile_text: str) -> list[str]:
    """Your own edits are yours, but the honesty check still tells you what it would have caught."""
    return honesty.problems(f"{subject}\n{body}", [], profile_text)
