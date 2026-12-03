"""Shared types and strict cleaning for parsed job data. Everything here is untrusted input."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from urllib.parse import unquote, urlsplit

from agentco.drafts import EMAIL_RE, is_noreply

MAX_LISTINGS_PER_EMAIL = 50
LIMITS = {"title": 140, "company": 100, "location": 100, "stipend": 60, "duration": 40, "details": 300}

# host allow-list per source: a link is only ever kept if its host is one of these (or a subdomain)
SOURCE_HOSTS = {
    "internshala": ("internshala.com",),
    "unstop": ("unstop.com",),
    "linkedin": ("linkedin.com",),
}
SOURCE_LABELS = {"internshala": "Internshala", "unstop": "Unstop", "linkedin": "LinkedIn"}
STATUSES = ("new", "reviewing", "applied", "interview", "rejected", "closed")

_PATHS = {
    "internshala": re.compile(r"^/(?:internship|job)/detail/([A-Za-z0-9-]{4,200})/?$"),
    "unstop": re.compile(r"^/(?:internships|jobs|o)/([A-Za-z0-9-]{4,200})/?$"),
    "linkedin": re.compile(r"^/(?:comm/)?jobs/view/(?:[A-Za-z0-9-]*-)?(\d{6,})/?$"),
}
_SAFE_PATH = re.compile(r"^[A-Za-z0-9._~%/-]*$")


@dataclass
class RawListing:
    source: str
    source_job_id: str
    title: str
    company: str = ""
    location: str = ""
    link: str = ""
    app_email: str | None = None
    posted_at: str | None = None
    deadline: str | None = None
    deadline_has_time: bool = False                       # False: only a date was stated ("date only")
    extra: dict = field(default_factory=dict)             # stipend, duration, work_mode, flags (scam wording), badges
    experience_min_years: int | None = None               # None when the listing does not say
    experience_text: str = ""                             # the phrase it came from, e.g. "4+ yrs", "3-5 years", "fresher"
    snippet: str = ""                                     # the rest of the listing's own text, capped (untrusted)


@dataclass
class RawInvite:
    source: str
    kind: str                                  # "assessment" | "interview"
    company: str = ""
    title: str = ""
    deadline: str | None = None
    deadline_text: str = ""                    # the raw text, kept even when it could not be parsed
    deadline_has_time: bool = False
    link: str = ""
    suggested_status: str = ""                 # a suggestion shown to the owner; never applied automatically
    details: str = ""
    flags: list = field(default_factory=list)  # "unknown company", "deadline unclear", "kind unclear"


@dataclass
class ParseResult:
    source: str = "unknown"
    kind: str = "unknown"                      # listings | assessment | interview | unknown
    listings: list = field(default_factory=list)
    invites: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    skipped: int = 0
    unverifiable: bool = False                 # every link is a tracking redirect: nothing is imported, nothing is followed


TRACKING_NOTE = "Links are tracking redirects and cannot be verified; this alert is not imported as listings."


def clean_text(value: object, limit: int) -> str:
    s = "".join(ch if ch.isprintable() else " " for ch in str(value or ""))
    return " ".join(s.split())[:limit]


# ---- links -----------------------------------------------------------------------------------------------
def host_ok(host: str, source: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in SOURCE_HOSTS.get(source, ()))


def source_of_host(host: str) -> str | None:
    for src in SOURCE_HOSTS:
        if host_ok(host, src):
            return src
    return None


def safe_https_link(url: str, source: str, *, any_path: bool = False) -> tuple[str, str] | None:
    """-> (clean link, path-derived id) or None. https only, allow-listed host, no credentials, no port,
    no query string or fragment (that is where tracking tokens live), conservative path characters.
    A link through an unknown redirector is simply not accepted."""
    try:
        u = urlsplit((url or "").strip())
    except ValueError:
        return None
    if u.scheme != "https" or not u.hostname or u.username or u.password or u.port not in (None, 443):
        return None
    if not host_ok(u.hostname, source) or not _SAFE_PATH.match(u.path or "") or len(u.path) > 300:
        return None
    path = u.path
    if source == "linkedin":
        path = re.sub(r"^/comm/", "/", path)
    m = _PATHS[source].match(u.path)
    if not m and not any_path:
        return None
    return f"https://{u.hostname.lower()}{path}", (m.group(1) if m else "")


def job_id_from_slug(source: str, ident: str) -> str:
    """Internshala/Unstop slugs end in a numeric id; use it when present, else the whole slug."""
    if source in ("internshala", "unstop"):
        m = re.search(r"(\d{5,})$", ident)
        return m.group(1) if m else ident
    return ident


# ---- e-mail addresses ----------------------------------------------------------------------------------------
_EMAIL_FIND = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}")


def find_application_email(text: str, source: str) -> str | None:
    """The first plausible application address INSIDE this listing's own text: syntactically valid, not
    a no-reply address, and not an address of the job site itself."""
    for m in _EMAIL_FIND.findall(text or ""):
        addr = m.lower().strip(".")
        if not EMAIL_RE.match(addr) or is_noreply(addr):
            continue
        domain = addr.rsplit("@", 1)[1]
        if any(domain == d or domain.endswith("." + d) for hosts in SOURCE_HOSTS.values() for d in hosts):
            continue
        return addr
    return None


# ---- dates -------------------------------------------------------------------------------------------------------
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_D_MON = re.compile(r"(\d{1,2})(?:st|nd|rd|th)?[\s,.-]*([A-Za-z]{3,9})\.?[\s,'’.-]*(\d{4}|\d{2})?(?![\d:])")
_MON_D = re.compile(r"([A-Za-z]{3,9})\.?\s+(\d{1,2})(?!\d)(?:st|nd|rd|th)?(?:,?\s*['’]?(\d{4}|\d{2}))?(?![\d:])")
_ISO = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
RISK_RE = re.compile(
    r"registration\s+fee|processing\s+fee|security\s+deposit|refundable\s+deposit|pay\s+(?:a\s+)?(?:\w+\s+){0,3}fee|"
    r"bank\s+(?:details|account)|aadhaar|aadhar|\bpan\s+card|passport\s+(?:copy|number)|whatsapp\s+(?:us|only)|"
    r"telegram|work\s+from\s+home.{0,40}(?:earn|daily)", re.I)


def risk_flags(text: str) -> list[str]:
    """Scam-style wording inside a listing. Informational: shown next to the listing, never acted on."""
    found = []
    for m in RISK_RE.finditer(text or ""):
        w = " ".join(m.group(0).lower().split())
        if w not in found:
            found.append(w)
    return found[:5]


DEADLINE_RE = re.compile(
    r"(?:(?:complete|attempt|confirm|submit|respond|reply|finish)[^.\n]{0,40}?\b(?:by|before)|apply\s+by|apply\s+before|"
    r"last\s+date(?:\s+to\s+apply)?|deadline|closes?\s+(?:on|by)|valid\s+(?:till|until)|expires?\s+(?:on)?)"
    r"\s*[:\-]?\s*([^\n|]{3,60})", re.I)


def _mk(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


_MONTH_NAMES = {"january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
                "november", "december", "sept"}
DEFAULT_TZ = "+05:30"                                              # Asia/Kolkata unless the text names another zone
_TZ = {"ist": "+05:30", "utc": "+00:00", "gmt": "+00:00", "est": "-05:00", "edt": "-04:00", "cst": "-06:00",
       "pst": "-08:00", "pdt": "-07:00", "cet": "+01:00", "bst": "+01:00", "sgt": "+08:00"}
_TZ_RE = re.compile(r"\b(ist|utc|gmt|est|edt|cst|pst|pdt|cet|bst|sgt)\b|(?<![\d])([+-])(\d{2}):?(\d{2})\b", re.I)
_TIME_AMPM = re.compile(r"(?<![\d:.])(\d{1,2})(?:[:.](\d{2}))?\s*([ap])\.?\s*m\b\.?", re.I)
_TIME_24 = re.compile(r"(?<![\d:.])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])(?!\s*[ap]\.?\s*m)", re.I)


def _find_date(text: str, today: date) -> date | None:
    d: date | None = None
    m = _ISO.search(text)
    if m:
        d = _mk(int(m[1]), int(m[2]), int(m[3]))
    else:
        for rx, order in ((_D_MON, "dm"), (_MON_D, "md")):
            for m in rx.finditer(text):
                day, mon = (m[1], m[2]) if order == "dm" else (m[2], m[1])
                mnum = _MONTHS.get(mon[:3].lower())
                if not mnum or not (mon.lower() in _MONTH_NAMES or len(mon) == 3):
                    continue
                yr = m[3]
                year = (int(yr) + (2000 if len(yr) == 2 else 0)) if yr else today.year
                d = _mk(year, mnum, int(day))
                if d and not yr and d < today - timedelta(days=60):
                    d = _mk(year + 1, mnum, int(day))
                if d:
                    break
            if d:
                break
    if not d or not (today - timedelta(days=366) <= d <= today + timedelta(days=800)):
        return None
    return d


def parse_when(text: str, today: date | None = None) -> tuple[str | None, bool]:
    """A date (and time) written in an email -> (ISO timestamp with offset, has_time).

    "22nd Nov '26, 08:56 a.m." -> ("2026-11-22T08:56+05:30", True). Handles ordinals (22nd), apostrophe years
    ('26), a.m./p.m. with or without dots, 12-hour and 24-hour times ("12:00 a.m." is midnight). The time zone
    is Asia/Kolkata (+05:30) unless the text names one (IST, UTC, PST, +0530 ...). With a date and NO time the
    result is the end of that day and has_time is False ("date only"). No date at all -> (None, False)."""
    text = text or ""
    d = _find_date(text, today or date.today())
    if d is None:
        return None, False
    hh = mm = None
    m = _TIME_AMPM.search(text)
    if m:
        h, mi = int(m[1]), int(m[2] or 0)
        if 1 <= h <= 12 and mi < 60:
            hh, mm = h % 12 + (12 if m[3].lower() == "p" else 0), mi
    else:
        m = _TIME_24.search(text)
        if m:
            hh, mm = int(m[1]), int(m[2])
    tz = DEFAULT_TZ
    t = _TZ_RE.search(text)
    if t:
        tz = _TZ[t[1].lower()] if t[1] else f"{t[2]}{t[3]}:{t[4]}"
    has_time = hh is not None
    if not has_time:
        hh, mm = 23, 59
    return f"{d:%Y-%m-%d}T{hh:02d}:{mm:02d}{tz}", has_time


def parse_date(text: str, today: date | None = None) -> str | None:
    return parse_when(text, today)[0]


@dataclass
class Deadline:
    iso: str | None = None          # ISO timestamp with offset, or None
    has_time: bool = False          # False: only a date was given, the time is a placeholder (end of day)
    phrase: str = ""                # the raw text it came from, kept even when it could not be parsed
    unclear: bool = False           # a deadline was mentioned but cannot be read: never guessed


_LOOKS_LIKE_WHEN = re.compile(
    r"\d|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b|today|tomorrow|tonight|soon|asap|immediately|"
    r"midnight|\beod\b|end of (?:the )?(?:day|week|month)|\bwithin\b|\bnext\b", re.I)


def find_deadline_ex(text: str, today: date | None = None) -> Deadline:
    first_raw = ""
    for m in DEADLINE_RE.finditer(text or ""):
        iso, has_time = parse_when(m.group(1), today)
        if iso:
            return Deadline(iso, has_time, clean_text(m.group(0), 80), False)
        if not first_raw and _LOOKS_LIKE_WHEN.search(m.group(1)):       # a real (if unreadable) deadline, not a sentence
            first_raw = clean_text(m.group(0), 80)                       # that merely contains the word "deadline"
    return Deadline(None, False, first_raw, bool(first_raw))


def find_deadline(text: str, today: date | None = None) -> tuple[str | None, str]:
    """-> (iso timestamp or None, the matched phrase); the phrase is empty when no deadline was read."""
    d = find_deadline_ex(text, today)
    return d.iso, (d.phrase if d.iso else "")


def unwrap_tracking(url: str) -> str:
    """Internshala mails wrap links as https://et.internshala.com/CL0/<percent-encoded target>/<token>. The target
    (still checked by safe_https_link, query string dropped) is what we want, never the tracker."""
    try:
        u = urlsplit((url or "").strip())
    except ValueError:
        return url
    if (u.hostname or "").lower().endswith("internshala.com") and u.path.startswith("/CL0/"):
        inner = unquote(u.path[len("/CL0/"):].split("/", 1)[0])
        if inner.startswith("https://"):
            return inner
    return url


# ---- badges: marketing labels that are not part of a title ---------------------------------------------------------
BADGES = {
    "easy_apply": re.compile(r"easy\s+apply", re.I),
    "actively_recruiting": re.compile(r"actively\s+(?:recruiting|hiring)", re.I),
    "promoted": re.compile(r"promoted", re.I),
    "early_applicant": re.compile(r"be\s+an\s+early\s+applicant", re.I),
    "reposted": re.compile(r"reposted(?:\s+\d+\s+\w+\s+ago)?", re.I),
    "verified": re.compile(r"verified", re.I),
    "new": re.compile(r"New"),                                     # case-sensitive on purpose; only ever a WHOLE line or a trailing word
}


def badge_line(line: str) -> list[str] | None:
    """If the whole line is made of badge words ("Easy Apply", "New", "Promoted · Easy Apply") -> their keys."""
    parts = [p.strip() for p in re.split(r"\s+[·|•]\s+", line or "") if p.strip()]
    keys = []
    for p in parts:
        for k, rx in BADGES.items():
            if rx.fullmatch(p):
                keys.append(k)
                break
        else:
            return None
    return keys or None


def strip_badges(title: str) -> tuple[str, dict]:
    """'Data Analyst Easy Apply' -> ('Data Analyst', {'easy_apply': True}). Only leading / trailing badge words go."""
    flags: dict = {}
    title = " ".join((title or "").split())
    changed = True
    while changed and title:
        changed = False
        for k, rx in BADGES.items():
            m = re.search(rf"(?:^|\s)({rx.pattern})$", title, rx.flags)
            if not m and k not in ("new", "verified"):                  # a leading "New ..." / "Verified ..." may be part of the role
                m = re.match(rf"^({rx.pattern})(?:\s|$)", title, rx.flags)
            if m and m.group(1).strip() != title:
                flags[k] = True
                title = (title[: m.start(1)] if m.end(1) == len(title) else title[m.end(1):]).strip(" -–|·,")
                changed = True
                break
    return title, flags


# ---- required experience ---------------------------------------------------------------------------------------------
_YR = r"(?:yrs?|years?)"
_EXP_RANGE = re.compile(rf"(\d{{1,2}})\s*(?:-|–|—|to)\s*(\d{{1,2}})\s*\+?\s*{_YR}\b", re.I)
_EXP_PLUS = re.compile(rf"(\d{{1,2}})\s*\+\s*{_YR}\b", re.I)
_EXP_WORDED = re.compile(rf"(?:min(?:imum)?\.?|at\s+least)?\s*(\d{{1,2}})\s*{_YR}\b(?:\s+of)?\s+(?:[a-z]+\s+){{0,2}}(?:experience|exp)\b", re.I)
_EXP_PLAIN = re.compile(rf"(?<![\d.])(\d{{1,2}})\s*{_YR}\b", re.I)
_EXP_FRESHER = re.compile(r"\b(?:freshers?|entry[- ]level|no\s+experience)\b", re.I)
_EXP_INTERN = re.compile(r"\binterns?(?:hip)?s?\b", re.I)
_NOT_EXP = re.compile(r"\b(?:ago|posted|applicants?|followers|employees|old|since|founded|established)\b", re.I)


def find_experience(texts: list[str]) -> tuple[int | None, str]:
    """The required-experience hint in a title / listing lines -> (minimum years or None, the phrase).
    '4+ yrs' -> (4, '4+ yrs'); '3-5 years' -> (3, '3-5 years'); 'fresher' / 'intern' -> (0, ...). Lines about
    when a job was posted or how many applicants it has are ignored."""
    cand = [t for t in texts if t and len(t) <= 160 and not _NOT_EXP.search(t)]
    for rx in (_EXP_RANGE, _EXP_PLUS, _EXP_WORDED, _EXP_PLAIN):
        for t in cand:
            m = rx.search(t)
            if m:
                return int(m.group(1)), clean_text(m.group(0), 40)
    for rx in (_EXP_FRESHER, _EXP_INTERN):
        for t in [x for x in cand if len(x) <= 80]:
            m = rx.search(t)
            if m:
                return 0, clean_text(m.group(0), 40)
    return None, ""


def split_experience_from_title(title: str) -> str:
    """Remove ONLY a trailing experience note from a role, with the separator in front of it:
    'Data Analyst (4+ yrs)' -> 'Data Analyst'; 'Analyst - 3-5 years' -> 'Analyst';
    'Consultant – Supply Chain & Manufacturing_4+yrs' -> 'Consultant – Supply Chain & Manufacturing'.
    Dash-separated parts of the role itself stay. 'Intern' stays too: it is the role."""
    t = " ".join((title or "").split())
    for rx in (_EXP_RANGE, _EXP_PLUS, _EXP_WORDED, _EXP_PLAIN, _EXP_FRESHER):
        last = None
        for last in rx.finditer(t):
            pass
        if last and not t[last.end():].strip(" )]"):
            head = t[: last.start()].rstrip(" _-–—|,([")
            if head:
                return head
    return t


def work_mode(location: str) -> str:
    low = (location or "").lower()
    for word, mode in (("remote", "remote"), ("work from home", "remote"), ("hybrid", "hybrid"), ("on-site", "on-site"),
                       ("onsite", "on-site"), ("in-office", "on-site")):
        if word in low:
            return mode
    return ""
