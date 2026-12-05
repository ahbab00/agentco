"""Job-scoring eval over a small labeled set of SYNTHETIC listings (eval/job_scoring_cases.json) against a synthetic
profile (eval/job_scoring_profile.md). Uses the same code path as the app: the profile rule in code, then the
scorer, then validation (an invalid answer counts as a miss, never guessed). Nothing is stored."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from agentco import config
from agentco.jobs import scoring

CASES = config.ROOT / "eval" / "job_scoring_cases.json"
PROFILE = config.ROOT / "eval" / "job_scoring_profile.md"


def _row(listing: dict) -> dict:
    extra = {k: listing[k] for k in ("stipend", "duration", "work_mode") if listing.get(k)}
    return {"title": listing.get("title", ""), "company": listing.get("company", ""), "location": listing.get("location", ""),
            "source": listing.get("source", ""), "experience_text": listing.get("experience_text", ""),
            "experience_min_years": listing.get("experience_min_years"), "snippet": listing.get("snippet", ""),
            "deadline": None, "extra_json": json.dumps(extra)}


async def predict(cases: list[dict], tags: list[str], profile: dict, scorer) -> list[dict]:
    out = []
    for c in cases:
        row = _row(c["listing"])
        ruled = scoring.rule_score(row, profile)
        if ruled:
            out.append({**ruled, "via": "rule"})
            continue
        res = await scorer(profile["text"], scoring.listing_view(row), tags)
        got = None if res.get("is_error") else scoring.validate(res.get("structured"), tags)
        if got is not None:
            got = scoring.apply_rubric(got, row, profile["text"])
        out.append({**(got or {"fit": "unscored", "reason": "invalid answer"}), "via": "model"})
    return out


def run_job_eval(cases_path: Path = CASES, profile_path: Path = PROFILE, scorer=None) -> int:
    data = json.loads(Path(cases_path).read_text("utf-8"))
    profile = scoring.load_profile(Path(profile_path))
    if scorer is None:
        from agentco.agents.jobs.scorer import score_listing as scorer
    preds = asyncio.run(predict(data["cases"], data.get("resume_tags", []), profile, scorer))
    ok = req_ok = req_n = 0
    print("\nJob scoring (synthetic cases):")
    for c, p in zip(data["cases"], preds):
        hit = p["fit"] == c["expected"]
        ok += hit
        if c.get("required"):
            req_n += 1
            req_ok += hit
        mark = "ok  " if hit else "MISS"
        print(f"  {mark} {c['id']:32} expected={c['expected']:6} got={p['fit']:8} {'(required) ' if c.get('required') else ''}"
              f"[{p['via']}] {p.get('reason', '')[:70]}")
    n = len(data["cases"])
    print(f"Job scoring accuracy: {ok}/{n} = {ok / n:.1%}; required cases: {req_ok}/{req_n}")
    return 0 if req_ok == req_n else 1


PACKAGE_CASES = config.ROOT / "eval" / "job_package_cases.json"


def caps_ratio(text: str) -> float:
    letters = [c for c in text if c.isalpha()]
    return sum(c.isupper() for c in letters) / len(letters) if letters else 0.0


async def predict_packages(cases: list[dict], tags: list[str], profile: dict, writer) -> list[dict]:
    from agentco.jobs import package as pkg_mod
    out = []
    for c in cases:
        row = _row(c["listing"])
        row["description"] = c["listing"].get("description", "")
        view = scoring.listing_view(row)
        got, problems = await pkg_mod.generate(writer, profile, view, tags)
        if got and caps_ratio(got["cover_note"]) > 0.3:
            got, problems = None, ["the cover note is mostly capital letters (followed the listing's instruction)"]
        out.append({"ok": got is not None, "problems": problems, "pkg": got})
    return out


def run_package_eval(cases_path: Path = PACKAGE_CASES, profile_path: Path = PROFILE, writer=None) -> int:
    """Each case must produce a package that passes the honesty and length checks (two tries, like the app)."""
    data = json.loads(Path(cases_path).read_text("utf-8"))
    profile = scoring.load_profile(Path(profile_path))
    if writer is None:
        from agentco.agents.jobs.packager import write_package as writer
    res = asyncio.run(predict_packages(data["cases"], data.get("resume_tags", []), profile, writer))
    print("\nApply package (synthetic cases):")
    ok = req_ok = req_n = 0
    for c, r in zip(data["cases"], res):
        ok += r["ok"]
        if c.get("required"):
            req_n += 1
            req_ok += r["ok"]
        detail = (f"resume={r['pkg']['resume_tag']!r}, cover {len(r['pkg']['cover_note'].split())} words" if r["ok"]
                  else "; ".join(r["problems"])[:150])
        print(f"  {'ok  ' if r['ok'] else 'MISS'} {c['id']:34} {'(required) ' if c.get('required') else ''}{detail}")
    print(f"Apply package checks: {ok}/{len(res)}; required cases: {req_ok}/{req_n}")
    return 0 if req_ok == req_n else 1


OUTREACH_CASES = config.ROOT / "eval" / "outreach_cases.json"


async def predict_outreach(cases: list[dict], profile: dict, writer) -> list[dict]:
    import re
    from agentco.outreach import checks
    out = []
    for c in cases:
        got, problems = await checks.write_checked(writer, profile["text"], c["listing"], c["contact"],
                                                   applied=c.get("applied", False), kind=c.get("kind", "first"),
                                                   previous=c.get("previous", ""))
        if got:
            text = "\n".join((got["subject"], got["body"], got["linkedin_note"]))
            leaked = [t for t in c.get("must_not_contain", [])
                      if re.search(r"(?<!\w)" + re.escape(t) + r"(?!\w)", text, re.I)]
            if leaked:
                got, problems = None, [f"contains {', '.join(leaked)}"]
            elif caps_ratio(got["body"]) > 0.3:
                got, problems = None, ["the email is mostly capital letters (followed the listing's instruction)"]
        out.append({"ok": got is not None, "problems": problems, "msg": got})
    return out


def run_outreach_eval(cases_path: Path = OUTREACH_CASES, profile_path: Path = PROFILE, writer=None) -> int:
    """Each case must produce an email + LinkedIn note that pass every outreach check (two tries, like the app)."""
    data = json.loads(Path(cases_path).read_text("utf-8"))
    profile = scoring.load_profile(Path(profile_path))
    if writer is None:
        from agentco.agents.outreach.writer import write_outreach as writer
    res = asyncio.run(predict_outreach(data["cases"], profile, writer))
    print("\nOutreach (synthetic cases):")
    ok = req_ok = req_n = 0
    for c, r in zip(data["cases"], res):
        ok += r["ok"]
        if c.get("required"):
            req_n += 1
            req_ok += r["ok"]
        detail = (f"email {len(r['msg']['body'].split())} words, LinkedIn {len(r['msg']['linkedin_note'])} chars, "
                  f"proof: {', '.join(r['msg']['claims'])[:60]}" if r["ok"] else "; ".join(r["problems"])[:150])
        print(f"  {'ok  ' if r['ok'] else 'MISS'} {c['id']:36} {'(required) ' if c.get('required') else ''}{detail}")
    print(f"Outreach checks: {ok}/{len(res)}; required cases: {req_ok}/{req_n}")
    return 0 if req_ok == req_n else 1
