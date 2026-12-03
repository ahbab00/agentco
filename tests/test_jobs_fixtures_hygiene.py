"""Committed fixtures must be synthetic. Real alert emails live in tests/fixtures_private/ (gitignored)."""
import json
import subprocess

import pytest

from tests.fixture_scan import FIXTURES, ROOT, committed_fixture_files, scan_text

FILES = committed_fixture_files()


def test_there_are_committed_fixtures_to_scan():
    assert len(FILES) >= 8


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_committed_fixture_is_synthetic(path):
    problems = scan_text(path.read_text("utf-8", errors="replace"))
    assert problems == [], f"{path.name} looks like real data: {problems}"


# ---- the scanner itself must catch what it claims to catch --------------------------------------------------------
@pytest.mark.parametrize("text,needle", [
    ("Contact jane.doe@gmail.com for details", "real-looking email"),
    ("From: Recruiter <hr@acmecorp.in>", "real-looking email"),
    ("see https://www.linkedin.com/comm/jobs/view/3900000001?trackingId=Zr8s1q2W3e4R5t6Y7u8I9o0P", "tracking token"),
    ("https://example.com/job?refId=abc123", "tracking token"),
    ("https://example.com/path?" + "a=b&" * 8, "tracking token"),
    ("link https://example.com/x/Q3J5cHRvZ3JhcGh5SXNIYXJkMTIzNDU2 end", "random-looking token"),
    ("sha " + "a1" * 20, "random-looking token"),
])
def test_scanner_flags_bad_samples(text, needle):
    problems = scan_text(text, terms=set())
    assert any(needle in p for p in problems), problems


def test_scanner_flags_the_owners_personal_identifiers():
    assert scan_text("Hello Priyanka Sharma", terms={"priyanka", "sharma"})
    assert scan_text("Hello priyanka.sharma99@example.com, dear Priyanka", terms={"priyanka"})


def test_scanner_accepts_synthetic_data():
    ok = ("From: Internshala <fixture-sender@internshala.com>\nTo: someone@example.com\n"
          "https://internshala.com/internship/detail/machine-learning-internship-at-acme-robotics1700000001\n"
          "https://example.com/apply?id=7")
    assert scan_text(ok, terms=set()) == []


def test_owner_identity_is_actually_loaded_for_the_scan(monkeypatch):
    from tests import fixture_scan
    monkeypatch.setenv("AGENTCO_OWNER_NAME", "Zebulon Quillfeather")
    assert {"zebulon", "quillfeather"} <= fixture_scan.owner_terms()


def test_private_fixtures_are_gitignored():
    lines = (ROOT / ".gitignore").read_text("utf-8").splitlines()
    assert "tests/fixtures_private/" in lines
    inner = (ROOT / "tests" / "fixtures_private" / ".gitignore").read_text("utf-8").splitlines()
    assert "*" in inner and "!.gitkeep" in inner


def test_git_would_ignore_a_private_fixture_if_this_is_a_git_repo():
    try:
        out = subprocess.run(["git", "check-ignore", "-q", "tests/fixtures_private/thread_x.json"], cwd=ROOT,
                             capture_output=True, timeout=10)
    except Exception:
        pytest.skip("git not available")
    if out.returncode == 128:
        pytest.skip("not a git repository")
    assert out.returncode == 0                      # 0 = ignored


def test_no_private_fixture_content_is_in_the_committed_folder():
    private = ROOT / "tests" / "fixtures_private"
    for p in private.glob("*.json"):
        data = json.loads(p.read_text("utf-8"))
        for m in data:
            snippet = (m.get("text") or "")[:80].strip()
            if len(snippet) > 40:
                for f in FILES:
                    assert snippet not in f.read_text("utf-8", errors="replace"), f"{f.name} contains private text"
