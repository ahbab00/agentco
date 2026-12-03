"""Fixes from real use: invites never borrow a deadline, one invite per company + kind with every email linked, and
only job-alert-looking emails under "Alerts not imported". Synthetic data only."""
import json

import pytest

from agentco.jobs import store as jobs
from agentco.memory import Memory
from tests.test_jobs_ui import csrf, env
from tests.ui_helpers import make_client, seed

SENDER = "Internshala <fixture-sender@internshala.com>"


def invite_msg(mid, company, role="Software Development Internship", deadline_line="Deadline:22nd Nov '26, 08:56 a.m."):
    body = (f"<div>This is an important notification regarding your application for {role} at {company}.</div>"
            "<div>You need to complete an online assessment to move forward. Duration:10 Minutes</div>"
            + (f"<div>{deadline_line}</div>" if deadline_line else "")
            + '<a href="https://internshala.com/student/assessment/1700000001">Start Now</a>')
    return {"id": mid, "from": SENDER, "subject": f"Interview Invite from {company} for {role}", "html": body, "text": ""}


class G:
    def __init__(self, threads):
        self.threads = threads

    def get_thread_html(self, tid):
        return self.threads[tid]


def rows(store, sql):
    return [dict(r) for r in store.conn.execute(sql)]


# ---- 5. a deadline is never borrowed ----------------------------------------------------------------------------------
def test_each_invite_keeps_its_own_deadline_and_none_borrows_one(tmp_path):
    store = Memory(tmp_path / "d.db")
    g = G({"t1": [invite_msg("m1", "Alpha Labs", deadline_line="Deadline:22nd Nov '26, 08:56 a.m.")],
           "t2": [invite_msg("m2", "Beta Works", deadline_line=None)],
           "t3": [invite_msg("m3", "Gamma Co", deadline_line="Deadline:5th Dec '26, 6:30 p.m.")]})
    for t in ("t1", "t2", "t3"):
        jobs.import_thread(store, g, t)
    by = {r["company"]: r for r in rows(store, "SELECT * FROM job_invites")}
    assert by["Alpha Labs"]["deadline"] == "2026-11-22T08:56+05:30"
    assert by["Beta Works"]["deadline"] is None and by["Beta Works"]["deadline_text"] == ""
    assert by["Gamma Co"]["deadline"] == "2026-12-05T18:30+05:30"


def test_an_invite_without_a_deadline_shows_no_deadline(tmp_path):
    client, sec, store, g = env(tmp_path)
    g.html_threads["aa000002"] = [invite_msg("m2", "Beta Works", deadline_line=None)]
    client.post("/jobs/import", data=csrf(sec))
    page = client.get("/jobs").text
    assert "Beta Works" in page and "no deadline" in page and "22 Nov 08:56" not in page


# ---- 6. one invite per company + kind --------------------------------------------------------------------------------
def test_the_same_company_and_kind_is_one_invite_with_every_email_linked(tmp_path):
    store = Memory(tmp_path / "d.db")
    threads = {f"t{i}": [invite_msg(f"m{i}", "NayeFixture Foundation")] for i in range(5)}
    threads["t9"] = [invite_msg("m9", "NayeFixture foundation")]                         # case differences
    g = G(threads)
    merged = sum(jobs.import_thread(store, g, t)["merged"] for t in threads)
    (inv,) = rows(store, "SELECT * FROM job_invites WHERE merged_into IS NULL")
    links = {m["thread_id"] for m in rows(store, f"SELECT * FROM job_invite_messages WHERE invite_id={inv['id']}")}
    assert links == set(threads) and merged == 5


def test_different_kinds_or_unknown_companies_are_not_merged(tmp_path):
    store = Memory(tmp_path / "d.db")
    interview = {"id": "mi", "from": SENDER, "subject": "Interview invitation from Alpha Labs",
                 "html": "<div>Your interview is scheduled for 24 Nov 2026, 3 PM. Please confirm your slot.</div>", "text": ""}
    unknown = {"id": "mu", "from": SENDER, "subject": "Interview Invite",
               "html": "<div>You have been shortlisted. Your interview slot is below.</div>", "text": ""}
    g = G({"a": [invite_msg("ma", "Alpha Labs")], "b": [interview], "c": [unknown], "d": [dict(unknown, id="mu2")]})
    for t in "abcd":
        jobs.import_thread(store, g, t)
    live = rows(store, "SELECT kind, company FROM job_invites WHERE merged_into IS NULL")
    assert sorted((r["kind"], r["company"]) for r in live) == [("assessment", "Alpha Labs"), ("interview", ""),
                                                               ("interview", ""), ("interview", "Alpha Labs")]


def legacy_invite(store, company, kind, tid, deadline=None):
    store.conn.execute("INSERT INTO job_invites(source,kind,company,title,deadline,deadline_text,link,suggested_status,details,"
                       "thread_id,message_id,created_at) VALUES ('internshala',?,?,'',?,'','','reviewing','',?,?,'t')",
                       (kind, company, deadline, tid, "m-" + tid))
    store.conn.commit()


def test_existing_duplicate_invites_are_folded_once_and_idempotently(tmp_path):
    store = Memory(tmp_path / "d.db")
    for i in range(4):
        legacy_invite(store, "QueensFixture Of Change", "assessment", f"q{i}", deadline="2026-11-22T08:56+05:30" if i else None)
    legacy_invite(store, "Solo Co", "assessment", "s0")
    assert jobs.dedupe_invites(store) == 3
    assert jobs.dedupe_invites(store) == 0
    live = rows(store, "SELECT * FROM job_invites WHERE merged_into IS NULL")
    q = next(r for r in live if r["company"].startswith("Queens"))
    assert len(live) == 2 and q["deadline"] == "2026-11-22T08:56+05:30"          # the first had none: taken from its own copy
    assert {m["thread_id"] for m in rows(store, f"SELECT * FROM job_invite_messages WHERE invite_id={q['id']}")} == {"q0", "q1", "q2", "q3"}


def test_app_start_folds_existing_duplicates_and_the_page_shows_one_with_all_emails(tmp_path):
    store = Memory(tmp_path / "t.db")
    for i in range(3):
        legacy_invite(store, "NayeFixture Foundation", "assessment", f"aa00000{i}")
    client, sec, store2 = make_client(tmp_path)
    page = client.get("/jobs").text
    assert page.count("NayeFixture Foundation") == 1 and "3 emails:" in page
    for i in range(3):
        assert f'href="/thread/aa00000{i}"' in page


# ---- 7. only job-alert emails under "Alerts not imported" ----------------------------------------------------------------
@pytest.mark.parametrize("subject,category,listed", [
    ("12 new internships matching your profile", "job_alert", True),
    ("Machine Learning Engineer: 3 new jobs", "", True),
    ("Top opportunities for you", "", True),
    ("Fixture, 5 people viewed your profile", "", False),
    ("Fixture, you appeared in 9 searches this week", "job_alert", False),
    ("Someone commented on your post", "", False),
    ("How Guinea beat the tsetse fly", "", False),
    ("Your weekly newsletter", "newsletter_noise", False),
    ("Invitation to connect", "", False),
    ("You applied for 1 job on 27 Nov", "", False),                     # application confirmations / reminders
    ("Feedback on your job applies done since last week", "", False),
    ("Update: Fixture, only 48 hours are left | Confirm your application", "", False),
    ("Acme shared a post: We're #hiring a new intern", "", False),
    ("Earn INR 1,00,000 per month!", "", False),
    ("15+ new internships for Digital Marketing profile", "", True),
    ("Software Engineer Intern: Fixture AI", "", True),
    ("Based on your profile, here are some recommended roles!", "", True),
])
def test_looks_like_job_alert(subject, category, listed):
    assert jobs.looks_like_job_alert(subject, category) is listed


def test_non_job_mail_from_job_sites_is_ignored_silently(tmp_path):
    client, sec, store, g = env(tmp_path)
    seed(store, "aa000010", "Fixture, 5 people viewed your profile", sender="LinkedIn <fixture-sender@linkedin.com>",
         category="fyi", action_type="none")
    seed(store, "aa000011", "How Guinea beat the tsetse fly", sender="LinkedIn <fixture-sender@linkedin.com>",
         category="newsletter_noise", action_type="none")
    seed(store, "aa000012", "Data Analyst: 4 new jobs", sender="LinkedIn <fixture-sender@linkedin.com>",
         category="job_alert", action_type="none")
    blank = [{"id": "x", "from": "LinkedIn <fixture-sender@linkedin.com>", "subject": "s", "html": "<p>nothing</p>", "text": ""}]
    for t in ("aa000010", "aa000011", "aa000012"):
        g.html_threads[t] = blank
    client.post("/jobs/import", data=csrf(sec))
    page = client.get("/jobs").text
    section = page.split("Alerts not imported <span")[1].split("</section>")[0]
    assert "Data Analyst: 4 new jobs" in section and "layout not recognised" in section
    assert "viewed your profile" not in page and "tsetse" not in page
    assert "(unverifiable links)" not in page                                                       # renamed
    imported = {r["thread_id"] for r in rows(store, "SELECT thread_id FROM job_imports")}
    assert {"aa000010", "aa000011", "aa000012"} <= imported                                           # still parsed, just not listed
