"""Internshala invites: the deadline's real time of day, the company, and assessment-vs-interview. Synthetic
fixtures reproduce the real layouts; real samples stay in tests/fixtures_private/ (gitignored)."""
import json
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from agentco import cli
from agentco.jobs import model, store as jobs
from agentco.jobs.parsers import classify_invite_ex, parse_email
from agentco.memory import Memory
from tests.test_jobs_parsers import FIX, TODAY, FakeGmailHtml, load, parse, rows

T = date(2026, 11, 23)


def invite(name):
    (i,) = parse(name).invites
    return i


# ---- 1. deadlines keep their time of day ------------------------------------------------------------------------------------
@pytest.mark.parametrize("text,iso,has_time", [
    ("22nd Nov '26, 08:56 a.m.", "2026-11-22T08:56+05:30", True),            # the real text
    ("22nd Nov ’26, 08:56 a.m.", "2026-11-22T08:56+05:30", True),            # curly apostrophe
    ("22 Nov 2026, 8:56 AM", "2026-11-22T08:56+05:30", True),
    ("22 Nov 2026, 08:56 am", "2026-11-22T08:56+05:30", True),
    ("22 Nov 2026 08:56 A.M.", "2026-11-22T08:56+05:30", True),
    ("22 Nov 2026, 11:30 p.m.", "2026-11-22T23:30+05:30", True),
    ("22 Nov 2026, 11:30 PM", "2026-11-22T23:30+05:30", True),
    ("22 Nov 2026, 12:00 a.m.", "2026-11-22T00:00+05:30", True),             # midnight
    ("22 Nov 2026, 12:00 p.m.", "2026-11-22T12:00+05:30", True),             # noon
    ("22 Nov 2026, 12:30 a.m.", "2026-11-22T00:30+05:30", True),
    ("22 Nov 2026, 5 PM", "2026-11-22T17:00+05:30", True),
    ("22 Nov 2026, 20:30", "2026-11-22T20:30+05:30", True),                   # 24-hour
    ("Nov 22, 2026 8:56 AM", "2026-11-22T08:56+05:30", True),
    ("22 Nov, 08:56 a.m.", "2026-11-22T08:56+05:30", True),                   # no year: the time is not read as a year
    ("08:56 a.m. on 22 Nov 2026", "2026-11-22T08:56+05:30", True),            # time before the date
    ("1st Dec 2026, 9:05 a.m.", "2026-12-01T09:05+05:30", True),
    ("2nd Dec 2026", "2026-12-02T23:59+05:30", False),
    ("3rd Dec 2026", "2026-12-03T23:59+05:30", False),
    ("4th Dec 2026", "2026-12-04T23:59+05:30", False),
    ("31st Dec '26", "2026-12-31T23:59+05:30", False),
    ("28 Nov 2026", "2026-11-28T23:59+05:30", False),                         # date only: end of day, marked date only
    ("2026-11-28", "2026-11-28T23:59+05:30", False),
    ("22 Nov 2026, 13:00 pm", "2026-11-22T23:59+05:30", False),               # an impossible 12-hour time is not trusted
])
def test_parse_when(text, iso, has_time):
    assert model.parse_when(text, T) == (iso, has_time)


@pytest.mark.parametrize("text,offset", [
    ("22 Nov 2026, 08:56 a.m. IST", "+05:30"), ("22 Nov 2026, 08:56 a.m. UTC", "+00:00"),
    ("22 Nov 2026, 08:56 a.m. GMT", "+00:00"), ("22 Nov 2026, 08:56 a.m. PST", "-08:00"),
    ("22 Nov 2026 10:00 +0200", "+02:00"), ("22 Nov 2026 10:00", "+05:30"),    # none named: Asia/Kolkata
])
def test_time_zone_defaults_to_kolkata_unless_the_text_names_one(text, offset):
    iso, has_time = model.parse_when(text, T)
    assert iso.endswith(offset) and has_time


@pytest.mark.parametrize("text", ["", "soon", "08:56 a.m.", "the 32nd of Nevember", "31 Feb 2026, 8 AM", "tomorrow at 5 pm"])
def test_no_date_means_no_deadline(text):
    assert model.parse_when(text, T) == (None, False)


def test_unparseable_deadline_is_kept_as_raw_text_and_flagged_not_guessed():
    d = model.find_deadline_ex("Please act now.\nDeadline: as soon as possible\nThanks", T)
    assert d.iso is None and d.has_time is False and d.unclear is True and d.phrase == "Deadline: as soon as possible"
    none = model.find_deadline_ex("No deadline is mentioned here at all.", T)
    assert (none.iso, none.unclear, none.phrase) == (None, False, "")           # absent is not "unclear"


def test_a_later_readable_deadline_beats_an_earlier_unreadable_phrase():
    text = "Failure to complete this task before deadline may lead to rejection.\nDeadline:22nd Nov '26, 08:56 a.m."
    d = model.find_deadline_ex(text, T)
    assert (d.iso, d.has_time, d.unclear) == ("2026-11-22T08:56+05:30", True, False)
    assert d.phrase == "Deadline:22nd Nov '26, 08:56 a.m."


def test_the_deadline_is_stored_and_counted_down_in_kolkata_time():
    from agentco.digest import parse_deadline
    iso, _ = model.parse_when("22nd Nov '26, 08:56 a.m.", T)
    assert parse_deadline(iso).isoformat() == "2026-11-22T03:26:00"             # 08:56 IST = 03:26 UTC


# ---- the real layout (synthetic): an AI video assessment whose subject says "Interview Invite" -----------------------------------
def test_ai_video_assessment_is_an_assessment_even_though_the_subject_says_interview():
    i = invite("internshala_ai_assessment.eml")
    assert load("internshala_ai_assessment.eml")["subject"].startswith("Interview Invite")
    assert (i.kind, i.suggested_status) == ("assessment", "reviewing")
    assert (i.company, i.title) == ("Fictional Works", "Machine Learning Internship")
    assert i.deadline == "2026-11-22T08:56+05:30" and i.deadline_has_time is True
    assert i.deadline_text == "Deadline:22nd Nov '26, 08:56 a.m."                 # the raw text is kept
    assert i.flags == []


def test_the_tracking_wrapper_is_unwrapped_and_the_query_string_never_kept():
    i = invite("internshala_ai_assessment.eml")
    assert i.link == "https://internshala.com/student/screening_interview/1700000099"
    assert model.unwrap_tracking("https://et.internshala.com/CL0/https:%2F%2Finternshala.com%2Fx%2F1%3Futm%3Dabc/1/zz") \
        == "https://internshala.com/x/1?utm=abc"
    assert model.safe_https_link(model.unwrap_tracking(
        "https://et.internshala.com/CL0/https:%2F%2Finternshala.com%2Fx%2F1%3Futm%3Dabc/1/zz"), "internshala", any_path=True)[0] \
        == "https://internshala.com/x/1"
    # a wrapper that points anywhere else is refused
    evil = "https://et.internshala.com/CL0/https:%2F%2Fevil.example%2Fstudent%2F1/1/zz"
    assert model.safe_https_link(model.unwrap_tracking(evil), "internshala", any_path=True) is None
    assert model.unwrap_tracking("https://example.com/CL0/https:%2F%2Finternshala.com%2Fx") == "https://example.com/CL0/https:%2F%2Finternshala.com%2Fx"


# ---- 3. kind -----------------------------------------------------------------------------------------------------------------------------
def test_a_live_interview_with_a_slot_and_a_meeting_link_is_an_interview():
    i = invite("internshala_live_interview.eml")
    assert (i.kind, i.suggested_status, i.company, i.title) == ("interview", "interview", "Fictional Works", "Data Science Internship")
    assert i.deadline == "2026-11-23T18:00+05:30" and i.deadline_has_time is True       # "confirm your slot by 23 Nov 2026, 6 PM"
    assert i.link == "https://internshala.com/student/interviews/1700000098"           # the meeting link is not the stored link
    assert i.flags == []


@pytest.mark.parametrize("subject,body,hosts,kind,flags", [
    ("Interview Invite from Acme for ML Intern", "Complete a 10-minute assessment to continue.", (), "assessment", []),
    ("Interview Invite from Acme for ML Intern", "Take the video skills assessment. Camera and Microphone required.", (), "assessment", []),
    ("Interview Invite from Acme for ML Intern", "This assessment is an AI-powered video interview. Complete it by 22 Nov.", (), "assessment", []),
    ("Interview Invite from Acme for ML Intern", "You need to complete an online assessment. Duration: 10 Minutes", (), "assessment", []),
    ("Assessment invite from Acme", "Complete your assessment by 28 Nov 2026.", (), "assessment", []),
    ("Interview Invite from Acme", "Your interview is scheduled for 24 Nov at 3 PM.", (), "interview", []),
    ("Interview Invite from Acme", "Please pick a time slot for your interview.", (), "interview", []),
    ("Interview Invite from Acme", "The recruiter will have a phone call with you. You are shortlisted.", (), "interview", []),
    ("Interview Invite from Acme", "Join the meeting using the link below. You are invited.", (), "interview", []),
    ("Interview Invite from Acme", "You are invited to an interview. See the link.", ("meet.google.com",), "interview", []),
    ("Interview Invite from Acme", "You are invited to an interview.", ("zoom.us",), "interview", []),
    ("Interview Invite from Acme", "You are invited to an interview.", ("us02web.zoom.us",), "interview", []),
    ("Interview Invite from Acme", "You have been shortlisted for the interview process.", (), "interview", ["kind unclear"]),
    ("Weekly update", "Nothing here.", (), None, []),
    ("New internships", "Update your profile.", (), None, []),
])
def test_classify_invite(subject, body, hosts, kind, flags):
    assert classify_invite_ex(subject, body, hosts) == (kind, flags)


def test_an_ai_interview_is_not_a_live_interview_even_with_the_word_video():
    k, _ = classify_invite_ex("Interview Invite", "This is an AI-powered video interview. Complete it within 24 hours. Action required.")
    assert k == "assessment"


def test_an_assessment_invite_with_a_deadline_is_still_an_assessment():
    i = invite("internshala_date_only.eml")
    assert (i.kind, i.suggested_status) == ("assessment", "reviewing")


# ---- 2. company ----------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("subject,body,company,title", [
    ("Interview Invite from Fictional Works for Machine Learning Internship", "", "Fictional Works", "Machine Learning Internship"),
    ("Assessment Invite from Quill & Co. for Data Analyst Role | Internshala", "", "Quill & Co.", "Data Analyst Role"),
    ("Interview Invite from Acme Pvt. Ltd. for Backend Internship", "", "Acme Pvt. Ltd.", "Backend Internship"),
    ("Interview Invite", "This is about your application for ML Internship at Fictional Works. Complete the assessment. Duration: 10 minutes. Action required.",
     "Fictional Works", "ML Internship"),
    ("Interview Invite", "Regarding your application for Backend Internship at Harbor Tech Pvt. Ltd. Your interview slot is below.",
     "Harbor Tech Pvt. Ltd", "Backend Internship"),
])
def test_company_comes_from_the_subject_pattern_or_the_body(subject, body, company, title):
    html = f"<div>{body}</div>" if body else "<div>Your interview slot is below. You are invited.</div>"
    r = parse_email("Internshala <fixture-sender@internshala.com>", subject, html, today=TODAY)
    (i,) = r.invites
    assert i.company.rstrip(".") == company.rstrip(".") and i.title == title
    assert "unknown company" not in i.flags


def test_a_time_of_day_is_never_taken_for_a_company():
    i = invite("internshala_unknown_company.eml")
    assert i.company == ""


def test_unknown_company_is_flagged_never_silently_blank():
    i = invite("internshala_unknown_company.eml")
    assert i.company == "" and "unknown company" in i.flags and "deadline unclear" in i.flags
    assert (i.kind, i.deadline, i.deadline_has_time, i.deadline_text) == ("interview", None, False, "Deadline: as soon as possible")


def test_date_only_deadline_is_marked_date_only():
    i = invite("internshala_date_only.eml")
    assert (i.deadline, i.deadline_has_time) == ("2026-11-28T23:59+05:30", False) and i.flags == []


# ---- listings share the same deadline rules ---------------------------------------------------------------------------------------
def test_listing_deadlines_carry_the_date_only_marker_and_unclear_text():
    r = parse("internshala_alert.eml")
    assert all(l.deadline_has_time is False for l in r.listings if l.deadline)           # "Apply by 15 Dec'26": date only
    html = ('<table><tr><td><a href="https://internshala.com/internship/detail/ml-intern-at-acme1700000061">ML Intern</a>'
            "<div>Acme</div><div>Apply by 15 Dec'26, 5:00 p.m.</div></td></tr></table>")
    (a,) = parse_email("Internshala <fixture-sender@internshala.com>", "s", html, today=TODAY).listings
    assert (a.deadline, a.deadline_has_time) == ("2026-12-15T17:00+05:30", True)
    html2 = html.replace("Apply by 15 Dec'26, 5:00 p.m.", "Apply by as soon as possible")
    (b,) = parse_email("Internshala <fixture-sender@internshala.com>", "s", html2, today=TODAY).listings
    assert b.deadline is None and b.extra["deadline_unclear"] == "Apply by as soon as possible"


# ---- database, pages, command line ----------------------------------------------------------------------------------------------------
def mem(tmp_path):
    return Memory(tmp_path / "i.db")


def test_invites_are_saved_with_time_flag_and_flags(tmp_path):
    store = mem(tmp_path)
    g = FakeGmailHtml("internshala_ai_assessment.eml", "internshala_unknown_company.eml", "internshala_date_only.eml")
    for t in ("t0", "t1", "t2"):
        jobs.import_thread(store, g, t)
    by = {r["thread_id"]: r for r in rows(store, "job_invites")}
    assert (by["t0"]["kind"], by["t0"]["company"], by["t0"]["deadline"], by["t0"]["deadline_has_time"]) == (
        "assessment", "Fictional Works", "2026-11-22T08:56+05:30", 1)
    assert by["t0"]["deadline_text"] == "Deadline:22nd Nov '26, 08:56 a.m." and json.loads(by["t0"]["flags_json"]) == []
    assert by["t1"]["deadline"] is None and by["t1"]["deadline_has_time"] is None and by["t1"]["deadline_text"] == "Deadline: as soon as possible"
    assert json.loads(by["t1"]["flags_json"]) == ["unknown company", "deadline unclear"]
    # t2 is another "Fictional Works" assessment: same company + kind = folded into t0's invite, its email linked
    assert "t2" not in by
    msgs = {(m["invite_id"], m["thread_id"]) for m in rows(store, "job_invite_messages")}
    assert (by["t0"]["id"], "t2") in msgs and (by["t0"]["id"], "t0") in msgs


def test_existing_databases_get_the_new_invite_and_listing_columns(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE job_invites (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, kind TEXT NOT NULL, "
                "company TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '', deadline TEXT, deadline_text TEXT NOT NULL DEFAULT '', "
                "link TEXT NOT NULL DEFAULT '', suggested_status TEXT NOT NULL DEFAULT '', details TEXT NOT NULL DEFAULT '', "
                "thread_id TEXT NOT NULL, message_id TEXT NOT NULL, listing_id INTEGER, created_at TEXT NOT NULL, UNIQUE (thread_id, message_id))")
    con.commit()
    con.close()
    store = Memory(path)
    cols = {r["name"] for r in store.conn.execute("PRAGMA table_info(job_invites)")}
    assert {"deadline_has_time", "flags_json"} <= cols


def test_jobs_page_shows_times_date_only_unknown_company_and_flags(tmp_path):
    from tests.test_jobs_ui import csrf, env
    client, sec, store, g = env(tmp_path)
    g.html_threads["aa000002"] = [load("internshala_ai_assessment.eml")]
    g.html_threads["aa000003"] = [load("internshala_unknown_company.eml")]
    from tests.ui_helpers import seed
    seed(store, "aa000003", "Interview Invite", sender="Internshala <fixture-sender@internshala.com>", category="needs_you", action_type="attend")
    client.post("/jobs/import", data=csrf(sec))
    page = client.get("/jobs").text
    assert "Fictional Works" in page and "22 Nov 08:56" in page                                  # the time of day is shown
    assert "unknown company" in page and "deadline unclear" in page and "Deadline: as soon as possible" in page
    store.conn.execute("UPDATE job_invites SET deadline='2026-11-28T23:59+05:30', deadline_has_time=0 WHERE company='Fictional Works'")
    store.conn.commit()
    assert "28 Nov (date only)" in client.get("/jobs").text


def test_jobs_parse_file_prints_company_kind_and_deadline_has_time(capsys):
    class Args:
        path = str(FIX / "internshala_ai_assessment.eml")
        sender, subject = "", ""
    assert cli.cmd_jobs_parse_file(Args) == 0
    out = capsys.readouterr().out
    assert "kind=assessment" in out and "company=Fictional Works" in out and "deadline_has_time=True" in out
    assert "deadline=2026-11-22T08:56+05:30" in out and "Deadline:22nd Nov '26, 08:56 a.m." in out
    Args.path = str(FIX / "internshala_unknown_company.eml")
    cli.cmd_jobs_parse_file(Args)
    out = capsys.readouterr().out
    assert "company=unknown company" in out and "deadline_has_time=False" in out and "flags: unknown company, deadline unclear" in out
    Args.path = str(FIX / "internshala_date_only.eml")
    cli.cmd_jobs_parse_file(Args)
    assert "deadline_has_time=False" in capsys.readouterr().out


# ---- real invites (private): shape only --------------------------------------------------------------------------------------------------------
PRIVATE = sorted((Path(__file__).parent / "fixtures_private").glob("thread_*.json"))


@pytest.mark.skipif(not PRIVATE, reason="no real alert saved in tests/fixtures_private/")
@pytest.mark.parametrize("path", PRIVATE, ids=lambda p: p.name)
def test_real_invites_are_never_silently_blank_or_wrongly_dated(path):
    for m in json.loads(path.read_text("utf-8")):
        for i in parse_email(m["from"], m["subject"], m.get("html", ""), m.get("text", "")).invites:
            assert i.company or "unknown company" in i.flags
            assert i.kind in ("assessment", "interview")
            if i.deadline:
                assert i.deadline_text and (i.deadline.endswith("+05:30") or "T" in i.deadline)
            elif i.deadline_text:
                assert "deadline unclear" in i.flags
