"""Parsers for job-alert emails (LinkedIn, Unstop, Internshala) and Internshala's assessment / interview
invites. Plain code: no model, no network. All input is untrusted; the output is validated and capped.

A listing is only produced from a link that passes `safe_https_link` (https, allow-listed host, no query
string), so a tracking redirector or a lookalike domain never becomes a listing. Layouts change: when
nothing can be recognised the result says so ("could not parse") instead of returning guesses.
"""
from __future__ import annotations

import html as htmllib
import re
from datetime import date
from email.utils import parseaddr

from agentco.jobs import htmltree
from agentco.jobs.model import (LIMITS, TRACKING_NOTE, MAX_LISTINGS_PER_EMAIL, ParseResult, RawInvite, RawListing, clean_text,
                                badge_line, find_application_email, find_deadline_ex, find_experience,
                                job_id_from_slug, risk_flags, safe_https_link, source_of_host,
                                split_experience_from_title, strip_badges, unwrap_tracking, work_mode)

CTA = re.compile(r"^(apply( now)?|apply on [\w .]+|view( job| jobs| details| internship| all)?|easy apply|"
                 r"see (all )?(jobs|details|more)|save( job)?|share|unsubscribe|learn more|more details)$", re.I)
_LABEL = re.compile(r"^(location|city|stipend|salary|ctc|duration|apply by|last date|company|posted|experience|"
                    r"start date|openings?|work type)\b", re.I)
_REMOTE = re.compile(r"^(work from home|remote|hybrid|wfh|in[- ]office|on[- ]?site)\b", re.I)
_MONEY = re.compile(r"(₹|\brs\.?\s*\d|\binr\b|\$|\busd\b|\blpa\b|\bctc\b|\bstipend\b|\bsalary\b|/\s*(month|year|yr|mo)\b)", re.I)


# ---- input normalisation ------------------------------------------------------------------------------------
def text_to_html(text: str) -> str:
    """Plain-text alert -> minimal HTML with https URLs turned into anchors (so one code path parses both)."""
    out = []
    for line in (text or "").splitlines():
        esc = htmllib.escape(line)
        esc = re.sub(r"(https://[^\s<>\"')]+)", lambda m: f'<a href="{m.group(1)}">{m.group(1)}</a>', esc)
        out.append(f"<div>{esc}</div>")
    return "".join(out)


def detect_source(sender: str, root: htmltree.Node) -> str | None:
    """From the sender's domain first, else the host most of the links point to. (The From header can be
    forged, which is why links are checked against the source's own host allow-list anyway.)"""
    domain = parseaddr(sender or "")[1].rsplit("@", 1)[-1].lower()
    src = source_of_host(domain)
    if src:
        return src
    counts: dict[str, int] = {}
    for a in htmltree.anchors(root):
        try:
            from urllib.parse import urlsplit
            s = source_of_host(urlsplit(a.attrs["href"]).hostname or "")
        except ValueError:
            s = None
        if s:
            counts[s] = counts.get(s, 0) + 1
    return max(counts, key=counts.get) if counts else None


# ---- listings ---------------------------------------------------------------------------------------------------
def _job_anchors(root: htmltree.Node, source: str) -> dict[str, list[htmltree.Node]]:
    groups: dict[str, list[htmltree.Node]] = {}
    for a in htmltree.anchors(root):
        r = safe_https_link(a.attrs["href"], source)
        if r:
            groups.setdefault(job_id_from_slug(source, r[1]), []).append(a)
    return groups


def _container(anchor: htmltree.Node, ident: str, groups: dict[str, list[htmltree.Node]]) -> htmltree.Node:
    """The largest ancestor that holds this job's links and no other job's, and not too much text."""
    others = {id(a) for k, v in groups.items() if k != ident for a in v}
    best, node = anchor, anchor.parent
    while node is not None and node.tag not in ("body", "html", "root"):
        if any(id(n) in others for n in node.iter()):
            break
        if len(node.text()) > 1200:
            break
        best, node = node, node.parent
    return best


def _fields(lines: list[str], titles: set[str], source: str) -> dict:
    rest = [l for l in lines if l not in titles and not CTA.match(l)]
    out: dict = {"company": "", "location": "", "extra": {}}
    leftovers = []
    for l in rest:
        low = l.lower()
        m = re.match(r"^(location|city)\s*[:\-]?\s*(.+)$", l, re.I)
        if m:
            out["location"] = out["location"] or m.group(2)
        elif re.match(r"^company\s*[:\-]\s*(.+)$", l, re.I):
            out["company"] = re.sub(r"^company\s*[:\-]\s*", "", l, flags=re.I)
        elif re.match(r"^(stipend|salary|ctc)\b", low) or (_MONEY.search(l) and len(l) < 60 and not re.search(r"fee|deposit|pay" + chr(92) + "b", low)):
            out["extra"].setdefault("stipend", re.sub(r"^(stipend|salary|ctc)\s*[:\-]?\s*", "", l, flags=re.I))
        elif re.match(r"^duration\b", low):
            out["extra"]["duration"] = re.sub(r"^duration\s*[:\-]?\s*", "", l, flags=re.I)
        elif _REMOTE.match(l):
            out["location"] = out["location"] or l
        elif _LABEL.match(l) or re.search(r"\b(ago|posted|apply by|last date|deadline)\b", low):
            continue
        elif find_experience([l])[0] is not None and re.search(r"\d|fresher|entry", low):
            continue                                    # an experience requirement is not a company or a place
        else:
            leftovers.append(l)
    for l in leftovers:
        if source == "linkedin" and " · " in l and not out["company"]:     # "Company · City, Country"
            c, _, loc = l.partition(" · ")
            out["company"], out["location"] = c.strip(), out["location"] or loc.strip()
        elif not out["company"] and len(l) <= LIMITS["company"]:
            out["company"] = l
        elif not out["location"] and len(l) <= LIMITS["location"] and (", " in l or len(l.split()) <= 3):
            out["location"] = l
    return out


def _pick_title(texts: set, lines: list[str]) -> str:
    """The role. Prefer a link text that is exactly one line of the card (LinkedIn also wraps the whole card,
    'Role Company · Place Easy Apply', in one link, which must not become the title); otherwise the
    longest link text, cut back to the card's first line when that line is a prefix of it."""
    line_set = set(lines)
    usable = [t for t in texts if t and not CTA.match(t) and badge_line(t) is None]
    single = [t for t in usable if t in line_set]
    if single:
        return max(single, key=len)
    best = max(usable, key=len, default="")
    first = next((l for l in lines if not CTA.match(l)), "")
    if best and first and best != first and best.startswith(first) and len(first) >= 3:
        return first
    return best or first


def parse_listings(root: htmltree.Node, source: str, today: date | None = None) -> ParseResult:
    res = ParseResult(source=source, kind="listings")
    groups = _job_anchors(root, source)
    for ident, anchors in groups.items():
        if len(res.listings) >= MAX_LISTINGS_PER_EMAIL:
            res.notes.append(f"stopped at {MAX_LISTINGS_PER_EMAIL} listings in one email")
            break
        box = _container(anchors[0], ident, groups)
        texts = {" ".join(a.text().split()) for a in anchors}
        badges: dict = {}
        lines = []
        for l in box.lines():                           # whole-line badges ("Easy Apply", "New", "Promoted")
            keys = badge_line(l)
            if keys is None:
                lines.append(l)
            else:
                badges.update({k: True for k in keys})
        title = _pick_title(texts, lines)
        title, found = strip_badges(title)              # badge words glued to the title text
        badges.update(found)
        if badge_line(title):
            title = ""
        raw_title = title
        title = clean_text(split_experience_from_title(title), LIMITS["title"])
        link, _ = safe_https_link(anchors[0].attrs["href"], source)
        if not title or not link:
            res.skipped += 1
            continue
        f = _fields(lines, texts | {raw_title, title}, source)
        block_text = "\n".join(lines)
        dl = find_deadline_ex(block_text, today)
        min_years, exp_text = find_experience([raw_title] + lines)
        extra = {k: clean_text(v, LIMITS.get(k, 60)) for k, v in f["extra"].items() if v}
        if work_mode(f["location"]):
            extra["work_mode"] = work_mode(f["location"])
        if dl.unclear:
            extra["deadline_unclear"] = dl.phrase
        if badges:
            extra["badges"] = badges
        if risk_flags(block_text):
            extra["flags"] = risk_flags(block_text)
        res.listings.append(RawListing(
            source=source, source_job_id=ident, title=title,
            company=clean_text(f["company"], LIMITS["company"]), location=clean_text(f["location"], LIMITS["location"]),
            link=link, app_email=find_application_email(block_text, source), deadline=dl.iso,
            deadline_has_time=dl.has_time, extra=extra,
            experience_min_years=min_years, experience_text=exp_text,
            snippet=clean_text(" | ".join(l for l in lines if l not in texts and l != raw_title and not CTA.match(l)), 400)))
    accepted = {id(a) for v in groups.values() for a in v}
    ignored = sum(1 for a in htmltree.anchors(root) if id(a) not in accepted and re.search(
        r"detail/|jobs/view|/internships/|/jobs/|/o/", a.attrs.get("href", "")))
    if ignored:
        res.notes.append(f"{ignored} job link(s) ignored: not https on the official site, or an unsupported format")
    if not res.listings:
        res.kind = "unknown"
        res.notes.append("could not parse: no job links in a recognised format were found")
    return res


# ---- Internshala assessment / interview invites ------------------------------------------------------------------
_INTERVIEW = re.compile(r"interview", re.I)
_ASSESS = re.compile(
    r"assessments?|assignment|online test|aptitude|screening test|coding test|case study|"
    r"video (?:skills? )?(?:assessment|test)|ai[- ]powered video|"
    r"complete (?:a|an|the|your)\s+(?:[\w-]+\s+){0,3}(?:assessment|test|quiz)|"
    r"\d+[- ]?minutes?\s+(?:assessment|test|quiz)|duration\s*:?\s*\d+\s*minutes?|camera and microphone", re.I)
_INVITE = re.compile(r"invit|shortlist|schedul|congratulations|complete|attempt|submit|selected|next (?:round|step)|"
                     r"action required|important notification", re.I)
# an AI / automated / recorded interview is NOT a live one
_AI_STRIP = re.compile(r"(?:ai|automated|recorded|one-way|self-paced)[- ](?:(?:powered|based|driven)[- ])?"
                       r"(?:video )?(?:interview|assessment)", re.I)
_LIVE = re.compile(r"\b(?:time slot|slot|scheduled\s+(?:for|on|at)|schedule\s+(?:an?\s+|your\s+)?interview|video call|"
                   r"phone call|telephonic|call with|meeting link|google meet|zoom|microsoft teams|"
                   r"join (?:the\s+)?(?:meeting|call)|interview\s+(?:is\s+)?(?:on|at)\b)", re.I)
LIVE_HOSTS = ("zoom.us", "meet.google.com", "teams.microsoft.com", "teams.live.com", "whereby.com")
_COMPANY_LABEL = re.compile(r"^(?:company|organi[sz]ation|employer)\s*[:\-]\s*(.{2,80})$", re.I)
_ROLE_LABEL = re.compile(r"^(?:role|profile|position|internship|job|opportunity)\s*[:\-]\s*(.{2,100})$", re.I)
_SUBJECT = re.compile(r"(?i:invite|invitation|invited|assessment|assignment|interview|test|shortlisted)\s+"
                      r"(?i:from|by|at|with)\s+(?P<c>[A-Z0-9][^|:!]{1,70}?)(?=\s+for\s+|\s*[|:!]|\.?\s*$)")
_ROLE_IN_TEXT = re.compile(
    r"\b(?:for|as)\s+(?:the\s+|an?\s+)?((?:[A-Z][\w+/&.-]*\s?){1,6}?(?:Intern(?:ship)?|Engineer|Developer|Analyst|"
    r"Associate|Trainee|Scientist|Designer|Manager))\b")
_ABBR = {"pvt."}              # "Acme Pvt. Ltd." continues after "Pvt."; any other word ending in a dot ends the name


def classify_invite_ex(subject: str, text: str, hosts=(), allow_body: bool = True) -> tuple[str | None, list[str]]:
    """-> (kind, flags). 'interview' ONLY when a live interview with a person is proposed (a time slot, a call, a
    meeting link). Assessments, including AI / video skills assessments and "complete a 10-minute assessment", are
    'assessment' even when the subject says "Interview Invite". An invite that is clearly an interview but names no
    slot, call or link is still 'interview', flagged 'kind unclear'."""
    subject = subject or ""
    whole = subject + ("\n" + (text or "")[:2500] if allow_body else "")
    if not ((_INTERVIEW.search(whole) or _ASSESS.search(whole)) and _INVITE.search(whole)):
        return None, []
    live = bool(_LIVE.search(_AI_STRIP.sub(" ", whole))) or any(
        h == d or h.endswith("." + d) for h in hosts for d in LIVE_HOSTS)
    if live:
        return "interview", []
    if _ASSESS.search(whole):
        return "assessment", []
    return "interview", ["kind unclear"]


def classify_invite(subject: str, text: str, allow_body: bool = True) -> str | None:
    return classify_invite_ex(subject, text, (), allow_body)[0]


def _company_from_body(lines: list[str]) -> str:
    """'... your application for <Role> at <Company>.' -> Company (capitalised words, stops at a sentence end)."""
    for l in lines:
        if not re.search(r"application|position|internship|role|job|opportunity|hiring", l, re.I):
            continue
        m = re.search(r"\bat\s+([A-Z][^\n]*|\d[^\s:]*[A-Za-z][^\n]*)$", l)
        if not m:
            continue
        words = []
        for tok in m.group(1).split():
            if not (tok[0].isupper() or (tok[0].isdigit() and any(c.isalpha() for c in tok) and ":" not in tok)):
                break                                   # a time of day ("11:30") is never a company name
            words.append(tok)
            if tok[-1] in ".,;:!" and tok.lower() not in _ABBR:
                break
        name = " ".join(words).rstrip(".,;:! ")
        if name:
            return name
    return ""


def _hosts(root: htmltree.Node) -> list[str]:
    from urllib.parse import urlsplit
    out = []
    for a in htmltree.anchors(root):
        for u in (a.attrs["href"], unwrap_tracking(a.attrs["href"])):
            try:
                h = (urlsplit(u).hostname or "").lower()
            except ValueError:
                h = ""
            if h:
                out.append(h)
    return out


def parse_invite(subject: str, root: htmltree.Node, today: date | None = None,
                 allow_body: bool = True) -> ParseResult | None:
    text = root.text()
    kind, kflags = classify_invite_ex(subject, text, _hosts(root), allow_body)
    if not kind:
        return None
    lines = root.lines()
    company = title = ""
    m = _SUBJECT.search(subject or "")
    if m:                                                   # "Interview Invite from <Company> for <Role>"
        company = m.group("c").strip()
        r = re.match(r"\s+for\s+([^|]+?)\s*(?:\|.*)?$", (subject or "")[m.end():])
        title = r.group(1) if r else ""
    for l in lines:
        mm = _COMPANY_LABEL.match(l)
        if mm and not company:
            company = mm.group(1)
        mm = _ROLE_LABEL.match(l)
        if mm and not title:
            title = mm.group(1)
    if not company:
        company = _company_from_body(lines)
    if not title:
        mm = _ROLE_IN_TEXT.search((subject or "") + "\n" + text[:1500])
        title = mm.group(1) if mm else ""
    dl = find_deadline_ex((subject or "") + "\n" + text, today)
    link = ""
    for a in htmltree.anchors(root):
        r = safe_https_link(unwrap_tracking(a.attrs["href"]), "internshala", any_path=True)
        if r:
            link = r[0]
            break
    flags = list(kflags)
    company = clean_text(company, LIMITS["company"])
    if not company:
        flags.append("unknown company")
    if dl.unclear:
        flags.append("deadline unclear")
    inv = RawInvite(
        source="internshala", kind=kind, company=company, title=clean_text(title, LIMITS["title"]),
        deadline=dl.iso, deadline_text=dl.phrase, deadline_has_time=dl.has_time, link=link,
        suggested_status="interview" if kind == "interview" else "reviewing",
        details=clean_text(subject, LIMITS["details"]), flags=flags)
    return ParseResult(source="internshala", kind=kind, invites=[inv])


# ---- entry point -----------------------------------------------------------------------------------------------------
def parse_email(sender: str, subject: str, html: str = "", text: str = "", today: date | None = None) -> ParseResult:
    """Parse one message. Never raises: a failure is reported as an 'unknown' result with a note."""
    try:
        root = htmltree.parse(html or text_to_html(text))
        source = detect_source(sender, root)
        if not source:
            res = ParseResult(notes=["could not parse: the sender and links are not LinkedIn, Unstop or Internshala"])
        else:
            res = None
            if source == "internshala":
                res = parse_invite(subject, root, today, allow_body=not _job_anchors(root, source))
            if res is None:
                res = parse_listings(root, source, today)
        return _mark_unverifiable(root, res)
    except Exception as e:      # malformed input must never break an import
        return ParseResult(notes=[f"could not parse: {type(e).__name__}"])


def _mark_unverifiable(root: htmltree.Node, res: ParseResult) -> ParseResult:
    """An alert that produced nothing and whose links are (nearly) all third-party tracking redirects can never be
    verified: say so plainly. The redirect URLs are never stored, fetched or followed."""
    if res.listings or res.invites:
        return res
    from urllib.parse import urlsplit
    total = foreign = 0
    for a in htmltree.anchors(root):
        try:
            u = urlsplit(a.attrs["href"].strip())
        except ValueError:
            continue
        if u.scheme != "https" or not u.hostname:
            continue
        total += 1
        if source_of_host(u.hostname) is None:
            foreign += 1
    if foreign >= 3 and foreign >= 0.8 * total:
        res.unverifiable = True
        res.notes = [n for n in res.notes if not n.startswith("could not parse")] + [TRACKING_NOTE]
    return res
