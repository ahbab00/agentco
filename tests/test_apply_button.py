"""The Apply button (link + copy + side panel + "Did you submit?"), and two scoring fixes: pay above your range never
lowers a score; L1 / SDE-1 / Associate / Graduate Engineer Trainee / GET are entry level."""
import json
import re
from pathlib import Path

import pytest

import agentco
from agentco.jobs import package as pkg_mod
from agentco.jobs import scoring, store as jobs
from agentco.jobs.model import ParseResult, RawListing
from agentco.memory import Memory
from tests.ui_helpers import FakeGmail, make_client

PKG = Path(agentco.__file__).parent
ROOT = PKG.parent
PACKAGE = {"resume_tag": "", "cover_note": "My cover note text.", "why_role": "Because of RAG.", "why_hire": "I ship.",
           "linkedin_note": "Hello <recruiter> & team", "claims": []}


def csrf(sec):
    return {"csrf": sec.csrf_token()}


def env(tmp_path):
    client, sec, store = make_client(tmp_path, gmail=FakeGmail())
    return client, sec, store


def add(store, title, link="", app_email=None, package=False, status="new"):
    l = RawListing(source="internshala", source_job_id=str(abs(hash(title)) % 10**9), title=title, company="Acme",
                   location="Remote", link=link, app_email=app_email)
    jobs.save_result(store, ParseResult(source="internshala", kind="listings", listings=[l]), "t", "m")
    lid = store.conn.execute("SELECT max(id) FROM job_listings").fetchone()[0]
    if package:
        pkg_mod.save(store, lid, dict(PACKAGE))
    if status != "new":
        store.conn.execute("UPDATE job_listings SET status=? WHERE id=?", (status, lid))
        store.conn.commit()
    return lid


LINK = "https://internshala.com/internship/detail/genai-intern-acme1700000001"


def test_with_a_link_and_a_package_apply_is_a_plain_new_tab_link_with_the_panel_ready(tmp_path):
    client, sec, store = env(tmp_path)
    lid = add(store, "GenAI Intern", link=LINK, package=True)
    for page in (client.get("/jobs").text, client.get(f"/jobs/{lid}").text):
        a = re.search(r'<a class="btn primary apply-btn"[^>]*>Apply</a>', page).group(0)
        assert f'href="{LINK}"' in a and 'target="_blank"' in a and 'rel="noopener noreferrer nofollow"' in a
        assert f'data-apply="{lid}"' in a
        tpl = page.split(f'<template id="apply-tpl-{lid}">')[1].split("</template>")[0]
        for label in ("Cover note", "Why this role?", "Why should we hire you?", "LinkedIn note to a recruiter"):
            assert label in tpl
        assert tpl.count("data-copy=") == 4 and "data-cover" in tpl and "My cover note text." in tpl
        assert "Hello &lt;recruiter&gt; &amp; team" in tpl                                    # escaped
        assert "Did you submit the application?" in tpl
        assert f'action="/jobs/{lid}/applied"' in tpl and "Yes, mark Applied" in tpl
        assert '<button type="button" class="btn" data-apply-close>Not yet</button>' in tpl    # Not yet sends nothing
        assert '<aside id="apply-panel"' in page


def test_without_a_package_the_button_generates_it_first(tmp_path):
    client, sec, store = env(tmp_path)
    lid = add(store, "GenAI Intern", link=LINK)
    page = client.get("/jobs").text
    form = re.search(rf'<form method="post" action="/jobs/{lid}/package"[^>]*>.*?</form>', page, re.S).group(0)
    assert "Generate package &amp; apply" in form and "data-apply" not in page


def test_with_an_application_email_apply_uses_the_draft_email_flow(tmp_path):
    client, sec, store = env(tmp_path)
    lid = add(store, "GenAI Intern", link=LINK, app_email="jobs@fictional-labs.example", package=True)
    page = client.get("/jobs").text
    form = re.search(rf'<form method="post" action="/jobs/{lid}/apply-email"[^>]*>.*?</form>', page, re.S).group(0)
    assert ">Apply</button>" in form and f'data-apply="{lid}"' not in page


def test_no_link_and_no_email_means_no_apply_button(tmp_path):
    client, sec, store = env(tmp_path)
    add(store, "GenAI Intern", package=True)
    assert "apply-btn" not in client.get("/jobs").text


def test_yes_marks_applied_and_records_the_date(tmp_path):
    client, sec, store = env(tmp_path)
    lid = add(store, "GenAI Intern", link=LINK, package=True)
    assert client.post(f"/jobs/{lid}/applied").status_code == 403                             # CSRF
    r = client.post(f"/jobs/{lid}/applied", data={**csrf(sec), "next": "/jobs"})
    assert r.status_code == 303 and "n=job_applied" in r.headers["location"]
    row = dict(store.conn.execute("SELECT * FROM job_listings WHERE id=?", (lid,)).fetchone())
    assert row["status"] == "applied" and row["applied_at"]
    assert client.post("/jobs/9999/applied", data=csrf(sec)).status_code == 404


@pytest.mark.parametrize("status", ["interview", "rejected", "closed", "applied"])
def test_yes_never_moves_a_listing_backwards(tmp_path, status):
    client, sec, store = env(tmp_path)
    lid = add(store, "GenAI Intern", link=LINK, package=True, status=status)
    r = client.post(f"/jobs/{lid}/applied", data=csrf(sec))
    assert "n=job_status_same" in r.headers["location"]
    assert store.conn.execute("SELECT status FROM job_listings WHERE id=?", (lid,)).fetchone()[0] == status


def test_the_apply_script_never_fetches_or_blocks_the_link():
    js = (PKG / "ui" / "static" / "app.js").read_text("utf-8")
    block = js.split("/* Apply:")[1]
    assert "fetch(" not in block and "XMLHttpRequest" not in block and "preventDefault" not in block
    assert "navigator.clipboard.writeText(cover.innerText)" in block and "data-apply-close" in block


# ---- scoring fixes -------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("title,entry", [
    ("AI Engineer L1", True), ("AI Engineer L-1", True), ("SDE-1", True), ("SDE 1 Backend", True), ("SDE I", True),
    ("Associate Software Engineer", True), ("Graduate Engineer Trainee", True), ("GET - AI/ML", True),
    ("SDE-II", False), ("SDE 2", False), ("AI Engineer", False), ("Get hired fast", False), ("L2 Support Engineer", False),
])
def test_entry_grades(title, entry):
    assert scoring.entry_signal({"title": title}) is entry


def test_an_l1_target_role_in_an_accepted_place_is_high():
    v = {"fit": "medium", "reason": "AI engineer at Wipro-like services firm", "resume_tags": [], "matched": [], "missing": [],
         "role_match": "ai", "level": "unknown", "location_ok": "yes", "stack_ok": "yes"}
    out = scoring.apply_rubric(v, {"title": "AI Engineer L1", "location": "City A"})
    assert out["fit"] == "high" and "level not stated" not in out["reason"]


def test_senior_associate_is_still_low():
    assert scoring.is_senior_title("Senior Associate")


def test_pay_above_the_range_is_never_a_reason_to_lower_the_score():
    prompt = (PKG / "agents" / "jobs" / "score_prompt.md").read_text("utf-8")
    assert "Pay ABOVE the owner's range is never a reason to lower the fit" in prompt
    assert "Only pay below the owner's minimum, or an unpaid" in prompt
    assert "L1, SDE-1 / SDE-I, Associate, Graduate Engineer Trainee (GET)" in prompt
    data = json.loads((ROOT / "eval" / "job_scoring_cases.json").read_text("utf-8"))
    req = {c["id"]: c for c in data["cases"] if c.get("required")}
    assert req["genai-intern-pay-above-range"]["expected"] == "high" and req["ai-engineer-l1"]["expected"] == "high"


def test_the_rubric_change_makes_existing_scores_stale():
    assert scoring.RUBRIC_VERSION == "5"
