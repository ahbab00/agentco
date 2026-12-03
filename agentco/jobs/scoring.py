"""Backend of job scoring: profile loading, validation of the model's answer, caching, rescoring.

Scores are SUGGESTIONS only. This module writes the fit fields of a listing and nothing else: never its status
(tests assert that). An answer that does not validate is stored as "unscored", never guessed or repaired.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timezone

from agentco import config
from agentco.memory.store import Memory

log = logging.getLogger("agentco.jobs.scoring")
FITS = ("high", "medium", "low")
MAX_REASON = 160
ROLE_MATCH = ("genai", "ml", "ai", "software", "other")
TARGET_ROLES = ("genai", "ml", "ai", "software")
LEVELS = ("entry", "unknown", "experienced")
LOCATION_OK = ("yes", "no", "unknown")
STACK_OK = ("yes", "no", "unknown")
# Bump when the rubric changes: every cached score then counts as stale and is redone on the next "Score listings".
RUBRIC_VERSION = "5"

SENIOR_RE = re.compile(r"\b(?:senior|sr|lead|manager|principal|head|director|staff|vp|architect)\b", re.I)
NOT_SENIOR_RE = re.compile(r"\blead\s+generation\b", re.I)
ENTRY_RE = re.compile(r"\b(?:interns?(?:hip)?|fresher|freshers|entry[- ]level|entry|graduate|grad|new grad|trainee|apprentice|"
                      r"20(?:25|26|27)\s*(?:batch|grads?|graduates|pass[- ]?outs?)|batch\s*(?:of\s*)?20(?:25|26|27))\b", re.I)
# entry-level job grades: L1, SDE-1 / SDE-I, Associate, Graduate Engineer Trainee and its abbreviation GET (case-sensitive)
ENTRY_GRADE_RE = re.compile(r"\b(?:L-?1|SDE\s*-?\s*(?:1|I)|associate|graduate engineer trainee)\b(?!\s*-?\s*I)", re.I)
GET_RE = re.compile(r"\bGET\b")
# how close a title is to the owner's targets: GenAI/LLM/agent first, then ML, then generic AI, then software
CLOSENESS = (
    (0, re.compile(r"gen\s*ai|generative|\bllms?\b|large language|\brag\b|\bagents?\b|agentic|\bnlp\b|prompt", re.I)),
    (1, re.compile(r"machine learning|\bml\b|deep learning|computer vision|\bcv\b|data scien", re.I)),
    (2, re.compile(r"\bai\b|artificial intelligence", re.I)),
    (3, re.compile(r"software|\bsde\b|developer|backend|back-end|python|engineer", re.I)),
)


class ProfileMissing(Exception):
    pass


# ---- the profile -----------------------------------------------------------------------------------------------
def load_profile(path=None) -> dict:
    """-> {'text', 'sha', 'max_years', 'path'}. Raises ProfileMissing when there is no profile file."""
    p = path or config.PROFILE_FILE
    try:
        text = p.read_text("utf-8")
    except OSError:
        raise ProfileMissing(f"No job profile found. Copy profile.example.md to {p.name} and fill it in.") from None
    if not text.strip():
        raise ProfileMissing(f"{p.name} is empty. Fill it in (see profile.example.md).")
    sha = hashlib.sha256((text + "\n#rubric:" + RUBRIC_VERSION).encode("utf-8")).hexdigest()
    return {"text": text, "sha": sha, "max_years": max_years(text), "path": p}


def closeness(title: str) -> int:
    """0 = GenAI/LLM/agent title, 1 = ML, 2 = generic AI, 3 = software, 4 = anything else (used to order Medium)."""
    for rank, rx in CLOSENESS:
        if rx.search(title or ""):
            return rank
    return 4


def is_senior_title(title: str) -> bool:
    t = NOT_SENIOR_RE.sub(" ", title or "")
    return bool(SENIOR_RE.search(t.replace(".", " "))) and not re.search(r"\bintern", t, re.I)


def entry_signal(row: dict) -> bool:
    """The listing itself clearly says entry level: in the title or the experience tag (intern, fresher, entry,
    graduate, trainee, 2026/27 batch, or 0 years)."""
    if row.get("experience_min_years") == 0:
        return True
    for text in (row.get("title") or "", row.get("experience_text") or ""):
        if ENTRY_RE.search(text) or ENTRY_GRADE_RE.search(text) or GET_RE.search(text):
            return True
    return False


def max_years(text: str) -> int | None:
    """From the profile's 'Score LOW' section: 'Requires 2+ years of experience' -> 2 (a hard rule applied in code)."""
    m = re.search(r"(?ims)^#+\s*score\s+low.*?(?=^#+\s|\Z)", text)
    sect = m.group(0) if m else ""
    m = re.search(r"(?i)\b(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b", sect)
    return int(m.group(1)) if m else None


def resume_tags(store: Memory) -> list[str]:
    """The labels of the files in your attachment library (read-only)."""
    return [r["label"] for r in store.conn.execute("SELECT label FROM attachment_library ORDER BY id")]


# ---- the listing as the scorer sees it -----------------------------------------------------------------------------
def listing_view(row: dict) -> dict:
    extra = json.loads(row.get("extra_json") or "{}")
    return {"title": row["title"], "company": row["company"], "location": row["location"], "source": row["source"],
            "experience_text": row.get("experience_text") or "", "stipend": extra.get("stipend", ""),
            "duration": extra.get("duration", ""), "work_mode": extra.get("work_mode", ""),
            "badges": sorted((extra.get("badges") or {}).keys()), "deadline": (row.get("deadline") or "")[:10],
            "snippet": row.get("snippet") or "", "description": (row.get("description") or "")[:4000]}


def rule_score(row: dict, profile: dict) -> dict | None:
    """Hard rules applied in code (no model call): a senior title, or more years than the profile accepts."""
    if is_senior_title(row.get("title", "")):
        return {"fit": "low", "reason": "Senior / lead / manager title: above your entry level.", "resume_tags": [],
                "matched": [], "missing": ["seniority"], "by_rule": True}
    need, limit = row.get("experience_min_years"), profile.get("max_years")
    if need is not None and limit is not None and need >= limit:
        phrase = row.get("experience_text") or f"{need}+ years"
        return {"fit": "low", "reason": f"Asks for {phrase} of experience; your profile scores {limit}+ years Low.",
                "resume_tags": [], "matched": [], "missing": [f"{phrase} experience"], "by_rule": True}
    return None


# ---- validation: invalid = unscored, never guessed ---------------------------------------------------------------
def validate(out, tags: list[str]) -> dict | None:
    if not isinstance(out, dict) or set(out) - {"fit", "reason", "resume_tags", "matched", "missing", "role_match",
                                                 "level", "location_ok", "stack_ok"}:
        return None
    fit, reason = out.get("fit"), out.get("reason")
    if fit not in FITS or not isinstance(reason, str):
        return None
    if out.get("role_match") not in ROLE_MATCH or out.get("level") not in LEVELS or out.get("location_ok") not in LOCATION_OK \
            or out.get("stack_ok") not in STACK_OK:
        return None
    reason = " ".join(reason.split())
    if not reason or len(reason) > MAX_REASON or "\0" in reason:
        return None
    by_lower = {t.lower(): t for t in tags}
    chosen = out.get("resume_tags", [])
    if not isinstance(chosen, list) or not all(isinstance(t, str) for t in chosen):
        return None
    picked = []
    for t in chosen:
        real = by_lower.get(t.strip().lower())
        if real is None:                 # a tag that is not in your library: the answer is not trusted
            return None
        if real not in picked:
            picked.append(real)
    def short_list(v):
        if v is None:
            return []
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise ValueError
        return [" ".join(x.split())[:60] for x in v if x.strip()][:5]
    try:
        matched, missing = short_list(out.get("matched")), short_list(out.get("missing"))
    except ValueError:
        return None
    return {"fit": fit, "reason": reason, "resume_tags": picked[:3], "matched": matched, "missing": missing,
            "role_match": out["role_match"], "level": out["level"], "location_ok": out["location_ok"],
            "stack_ok": out["stack_ok"]}


_REMOTE = re.compile(r"\b(?:remote|work from home|wfh|anywhere)\b", re.I)
_FIT_WORD = r"(high|medium|low)"
# clauses in which the model states a fit level ("so medium until ...", "rated high", "medium fit for now")
_FIT_CLAUSES = (
    re.compile(r"\b(?:so|thus|hence|therefore|which makes it|making it|rated|rate it|scored?|keep(?:s|ing)?|kept|stays?|"
               r"leave|left|treat(?:ed)?\s+as|counts?\s+as|marked)\s+(?:it\s+)?(?:as\s+)?" + _FIT_WORD + r"\b[^;,.]*", re.I),
    re.compile(r"\b" + _FIT_WORD + r"\s+(?:fit|until|for now|score|rating|priority|overall)\b[^;,.]*", re.I),
)


def listing_is_remote(row: dict) -> bool:
    extra = row.get("extra_json")
    mode = (json.loads(extra).get("work_mode", "") if isinstance(extra, str) and extra else "") or ""
    return mode == "remote" or bool(_REMOTE.search(row.get("location") or ""))


def _clean_reason(reason: str, final: str) -> str:
    """Drop the model's own statements of a DIFFERENT fit level, so the reason never contradicts the badge."""
    out = reason
    for rx in _FIT_CLAUSES:
        out = rx.sub(lambda m: "" if m.group(1).lower() != final else m.group(0), out)
    out = re.sub(r"\s*([;,])\s*(?=[;,.]|$)", "", out)           # tidy the separators a removal leaves behind
    out = re.sub(r"\s{2,}", " ", out).strip(" ;,")
    return out


def _with_note(reason: str, note: str) -> str:
    keep = MAX_REASON - len(note) - 2
    body = reason if len(reason) <= keep else reason[: max(0, keep - 1)].rstrip() + "\u2026"
    return f"{body}; {note}" if body else note[0].upper() + note[1:]


def foreign_stack_in_title(row: dict, profile_text: str | None) -> str | None:
    """A technology named in the TITLE that is not in your profile's skills (e.g. "Java Developer Intern")."""
    if not profile_text:
        return None
    from agentco.jobs.package import SKILL_TERMS, _term_rx, skills_text
    skills = skills_text(profile_text)
    for term in SKILL_TERMS:
        if _term_rx(term).search(row.get("title") or "") and not _term_rx(term).search(skills):
            return term
    return None


def apply_rubric(v: dict, row: dict, profile_text: str | None = None) -> dict:
    """The owner's rubric, in code, on top of a VALID model answer, in this order:
      1. location not accepted (and the listing is not remote) -> Low, always;
      2. the model says Low (something in your "Score LOW" list) -> Low;
      3. a target role (GenAI / ML / AI / software) in an accepted location whose level the listing CLEARLY states as
         entry (intern, fresher, entry, graduate, trainee, 2026/27 batch, 0 years) -> High;
      4. everything else -> Medium (an unknown level stays Medium, even if the model said High).
    When the rubric changes the model's fit, the reason says so ("raised to High: intern level in title") and any
    wording in it that names a different fit is removed, so the reason always matches the badge."""
    model_fit = v["fit"]
    entry = entry_signal(row)
    if v["location_ok"] == "no" and not listing_is_remote(row):
        fit, why = "low", "location not accepted"
    elif model_fit == "low":
        fit, why = "low", ""
    elif v["role_match"] in TARGET_ROLES and (v["location_ok"] == "yes" or listing_is_remote(row)) and entry \
            and v.get("stack_ok") != "no" and not foreign_stack_in_title(row, profile_text):
        fit = "high"
        why = "intern level in title" if re.search(r"\bintern", row.get("title") or "", re.I) else "entry level stated in the listing"
    else:
        fit = "medium"
        if v["role_match"] not in TARGET_ROLES:
            why = "not one of your target roles"
        elif v.get("stack_ok") == "no" or foreign_stack_in_title(row, profile_text):
            why = "main stack is not in your skills"
        elif not entry:
            why = "level not stated"
        else:
            why = "location not confirmed"
    reason = v["reason"]
    if fit != model_fit:
        verb = "raised" if ("high", "medium", "low").index(fit) < ("high", "medium", "low").index(model_fit) else "lowered"
        reason = _with_note(_clean_reason(reason, fit), f"{verb} to {fit.capitalize()}: {why}")
    return {**v, "fit": fit, "model_fit": model_fit, "reason": reason}


# ---- storing ---------------------------------------------------------------------------------------------------------
def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def save_score(store: Memory, listing_id: int, result: dict | None, profile_sha: str, raw_text: str = "") -> str:
    """Write the fit fields ONLY (never the status). result None = the answer was invalid -> 'unscored'."""
    if result is None:
        store.conn.execute(
            "UPDATE job_listings SET fit=NULL, fit_reason=?, fit_json=?, resume_tags_json='[]', score_status='unscored', "
            "score_profile_sha=?, scored_at=? WHERE id=?",
            ("Unscored: the scorer's answer was not valid, so no score was guessed.", json.dumps({"raw": raw_text[:500]}),
             profile_sha, _now(), listing_id))
        store.conn.commit()
        return "unscored"
    store.conn.execute(
        "UPDATE job_listings SET fit=?, fit_reason=?, fit_json=?, resume_tags_json=?, score_status='scored', "
        "score_profile_sha=?, scored_at=? WHERE id=?",
        (result["fit"], result["reason"], json.dumps(result), json.dumps(result["resume_tags"]), profile_sha, _now(),
         listing_id))
    store.conn.commit()
    return "scored"


def ids_to_score(store: Memory, profile_sha: str, limit: int) -> list[int]:
    """Not scored yet, or scored against an older profile. Each listing is scored once and cached."""
    return [r["id"] for r in store.conn.execute(
        "SELECT id FROM job_listings WHERE merged_into IS NULL AND (score_status IS NULL OR score_profile_sha IS NOT ?) "
        "ORDER BY id LIMIT ?", (profile_sha, limit))]


def stale_count(store: Memory, profile_sha: str) -> int:
    return store.conn.execute("SELECT count(*) FROM job_listings WHERE merged_into IS NULL AND score_status IS NOT NULL "
                              "AND score_profile_sha IS NOT ?", (profile_sha,)).fetchone()[0]


async def score_ids(store: Memory, scorer, ids: list[int], profile: dict, progress=None) -> dict:
    """Score the given listings one by one. A login or network failure stops the run (raised); any other failure on
    one listing leaves it not scored and the run continues."""
    from agentco import net
    tags = resume_tags(store)
    counts = {"scored": 0, "unscored": 0, "by_rule": 0, "failed": 0}
    for n, lid in enumerate(ids, start=1):
        if progress:
            progress(n, len(ids))
        row = store.conn.execute("SELECT * FROM job_listings WHERE id=?", (lid,)).fetchone()
        if not row:
            continue
        row = dict(row)
        ruled = rule_score(row, profile)
        if ruled:
            save_score(store, lid, ruled, profile["sha"])
            counts["by_rule"] += 1
            continue
        try:
            res = await scorer(profile["text"], listing_view(row), tags)
        except Exception as e:
            if net.error_kind(e):
                raise
            log.warning("scoring listing %s failed: %s", lid, e)
            counts["failed"] += 1
            continue
        result = None if res.get("is_error") else validate(res.get("structured"), tags)
        if result is not None:
            result = apply_rubric(result, row, profile["text"])
        counts[save_score(store, lid, result, profile["sha"], res.get("text") or "")] += 1
    store.audit("jobs", "score", {"listings": len(ids)},
                f"{counts['scored']} scored, {counts['by_rule']} by profile rule, {counts['unscored']} unscored "
                f"(invalid answer), {counts['failed']} failed")
    return counts
