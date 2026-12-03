"""Hygiene scan for COMMITTED test fixtures: they must be synthetic or fully redacted.

Real alert emails belong in tests/fixtures_private/ (gitignored). `scan_text` returns a list of problems:
  * an email address that is not obviously synthetic (example.* / *.test / *.invalid, or a local part that
    starts with "fixture-"),
  * a personal name or identifier of the owner (git user name / e-mail local part, AGENTCO_OWNER_NAME,
    anything listed in tests/fixtures_private/forbidden_terms.txt, or the owner's profile text verbatim),
  * a tracking token or long query string in a URL, or any long random-looking token.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
URL = re.compile(r"https?://[^\s\"'<>)]+", re.I)
TOKEN = re.compile(r"[A-Za-z0-9_]{24,}")
SAFE_DOMAINS = {"example.com", "example.org", "example.net"}
SAFE_SUFFIXES = (".test", ".invalid", ".example", ".localhost")
TRACKING_PARAMS = re.compile(r"(?:^|[?&;])(?:trackingid|tracking|refid|ref|trk|utm_\w+|eid|mid|token|sig|signature|hash|"
                             r"uid|userid|user_id|session|sid|auth|key|click|cid|campaign|lipi|midtoken|otptoken)=", re.I)


def owner_terms() -> set[str]:
    """Identifying strings that must never appear in a committed fixture (all lower-case, >= 3 chars)."""
    terms: set[str] = set()

    def add(value: str | None) -> None:
        for part in re.split(r"[\s@._+-]+", (value or "").lower()):
            if len(part) >= 4:
                terms.add(part)

    for key in ("name", "email"):
        try:
            out = subprocess.run(["git", "config", f"user.{key}"], capture_output=True, text=True, timeout=5, cwd=ROOT)
            add(out.stdout.strip())
        except Exception:
            pass
    add(os.getenv("AGENTCO_OWNER_NAME"))
    extra = ROOT / "tests" / "fixtures_private" / "forbidden_terms.txt"
    if extra.exists():
        for line in extra.read_text("utf-8").splitlines():
            if line.strip() and not line.startswith("#"):
                terms.add(line.strip().lower())
    return terms - {"gmail", "com", "support", "admin", "info", "mail", "user", "test"}


def profile_text() -> str:
    try:
        from agentco import config
        return " ".join(config.PROFILE.lower().split())
    except Exception:
        return ""


def scan_text(text: str, *, terms: set[str] | None = None) -> list[str]:
    problems: list[str] = []
    for m in EMAIL.finditer(text):
        addr, domain = m.group(0), m.group(1).lower()
        local = addr.split("@")[0].lower()
        if domain in SAFE_DOMAINS or domain.endswith(SAFE_SUFFIXES) or local.startswith("fixture-"):
            continue
        problems.append(f"real-looking email address: {addr}")
    low = text.lower()
    for t in (owner_terms() if terms is None else terms):
        if re.search(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", low):
            problems.append(f"personal identifier from the owner's profile: {t!r}")
    prof = profile_text()
    if len(prof) >= 25 and prof in " ".join(low.split()):
        problems.append("the owner's AGENTCO_PROFILE text appears verbatim")
    for m in URL.finditer(text):
        url = m.group(0)
        _, _, query = url.partition("?")
        if query and (len(query) > 20 or TRACKING_PARAMS.search("?" + query)):
            problems.append(f"tracking token / long query string in a URL: {url[:60]}...")
    for m in TOKEN.finditer(text):
        tok = m.group(0)
        if len(re.findall(r"\d", tok)) >= 2 and len(re.findall(r"[A-Za-z]", tok)) >= 2 or re.fullmatch(r"[0-9a-fA-F]{32,}", tok):
            problems.append(f"long random-looking token: {tok[:30]}...")
    return list(dict.fromkeys(problems))


def committed_fixture_files() -> list[Path]:
    return sorted(p for p in FIXTURES.rglob("*") if p.is_file())
