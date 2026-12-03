"""LinkedIn 'card' layout: role-only titles, separate company/location, badges stored as labels, and the
required-experience hint. Synthetic fixture (tests/fixtures/jobs/linkedin_cards.eml); real alerts stay in
tests/fixtures_private/ (gitignored) and are only checked for shape, never copied."""
import json
import sqlite3
from pathlib import Path

import pytest

from agentco.jobs import model, store as jobs
from agentco.jobs.parsers import parse_email
from agentco.memory import Memory
from tests.test_jobs_parsers import TODAY, FakeGmailHtml, load, parse, rows

BADGE_WORDS = ("Easy Apply", "Actively recruiting", "Promoted", "Be an early applicant", " · ")


def cards():
    return {l.source_job_id: l for l in parse("linkedin_cards.eml").listings}


# ---- 1. title is only the role; company and location are their own fields -------------------------------------------------
def test_titles_are_only_the_role():
    c = cards()
    assert len(c) == 6
    assert [c[k].title for k in sorted(c)] == ["Data Analyst", "Senior ML Engineer", "Junior Software Engineer",
                                               "Machine Learning Intern", "Graduate Trainee", "Backend Developer"]
    for l in c.values():
        assert not any(w in l.title for w in BADGE_WORDS), l.title
        assert l.company not in l.title and l.location not in l.title


def test_company_and_location_are_separate_fields():
    c = cards()
    assert (c["3900000101"].company, c["3900000101"].location) == ("Fictional Analytics Co", "Gotham City (Remote)")
    assert (c["3900000102"].company, c["3900000102"].location) == ("Orbit Labs", "Metropolis")
    assert (c["3900000103"].company, c["3900000103"].location) == ("Brightwater Systems", "Springfield (Hybrid)")
    assert (c["3900000104"].company, c["3900000104"].location) == ("Quill Works", "Remote")
    assert (c["3900000106"].company, c["3900000106"].location) == ("Plain Co", "Shelbyville")


def test_work_mode_is_taken_from_the_location_text():
    c = cards()
    assert c["3900000101"].extra["work_mode"] == "remote" and c["3900000103"].extra["work_mode"] == "hybrid"
    assert "work_mode" not in c["3900000102"].extra


def test_badges_are_stored_as_labels_not_in_the_title():
    c = cards()
    assert c["3900000101"].extra["badges"] == {"easy_apply": True}
    assert c["3900000102"].extra["badges"] == {"actively_recruiting": True, "promoted": True}
    assert c["3900000103"].extra["badges"] == {"new": True} and c["3900000104"].extra["badges"] == {"new": True}
    assert c["3900000105"].extra["badges"] == {"easy_apply": True}
    assert "badges" not in c["3900000106"].extra                              # none shown: nothing invented


def test_badge_lines_never_become_company_or_location():
    for l in cards().values():
        for w in ("Easy Apply", "New", "Promoted", "Actively recruiting"):
            assert l.company != w and l.location != w


def test_a_place_called_new_delhi_is_not_a_badge():
    html = ('<table><tr><td><a href="https://www.linkedin.com/comm/jobs/view/3900000201"><div>Data Analyst</div>'
            '<div>Fictional Co · New Delhi (Remote)</div><div>Easy Apply</div></a></td></tr></table>')
    (l,) = parse_email("LinkedIn <fixture-sender@linkedin.com>", "s", html, today=TODAY).listings
    assert (l.title, l.company, l.location) == ("Data Analyst", "Fictional Co", "New Delhi (Remote)")
    assert l.extra["badges"] == {"easy_apply": True}


def test_when_the_only_link_wraps_the_whole_card_the_title_is_cut_back_to_the_role():
    html = ('<table><tr><td><a href="https://www.linkedin.com/comm/jobs/view/3900000202"><div>Data Analyst</div>'
            '<div>Fictional Co · Gotham City (Remote)</div><div>Easy Apply</div></a></td></tr></table>')
    (l,) = parse_email("LinkedIn <fixture-sender@linkedin.com>", "s", html, today=TODAY).listings
    assert l.title == "Data Analyst" and l.company == "Fictional Co" and l.location == "Gotham City (Remote)"


def test_badge_words_glued_to_the_title_text_are_stripped():
    html = ('<table><tr><td><a href="https://www.linkedin.com/comm/jobs/view/3900000203">Data Analyst Easy Apply</a>'
            '<div>Fictional Co · Gotham City</div></td></tr></table>')
    (l,) = parse_email("LinkedIn <fixture-sender@linkedin.com>", "s", html, today=TODAY).listings
    assert l.title == "Data Analyst" and l.extra["badges"] == {"easy_apply": True} and l.company == "Fictional Co"


@pytest.mark.parametrize("raw,title,flags", [
    ("Data Analyst Easy Apply", "Data Analyst", {"easy_apply": True}),
    ("Data Analyst Actively recruiting", "Data Analyst", {"actively_recruiting": True}),
    ("Data Analyst Promoted Easy Apply", "Data Analyst", {"promoted": True, "easy_apply": True}),
    ("Data Analyst New", "Data Analyst", {"new": True}),
    ("Easy Apply Data Analyst", "Data Analyst", {"easy_apply": True}),
    ("New Data Analyst", "New Data Analyst", {}),                     # a leading "New" can be part of the role
    ("Analyst, New Delhi", "Analyst, New Delhi", {}),
    ("Data Analyst", "Data Analyst", {}),
])
def test_strip_badges(raw, title, flags):
    assert model.strip_badges(raw) == (title, flags)


# ---- 2. required experience --------------------------------------------------------------------------------------------------
def test_experience_hint_comes_from_the_title_or_the_listing_text():
    c = cards()
    assert (c["3900000102"].experience_min_years, c["3900000102"].experience_text) == (4, "4+ yrs")       # from the title
    assert (c["3900000103"].experience_min_years, c["3900000103"].experience_text) == (3, "3-5 years")    # from a listing line
    assert (c["3900000104"].experience_min_years, c["3900000104"].experience_text) == (0, "Intern")
    assert (c["3900000105"].experience_min_years, c["3900000105"].experience_text) == (0, "Fresher")


def test_experience_is_null_when_absent():
    c = cards()
    for k in ("3900000101", "3900000106"):                                      # 106 says "Posted 5 years ago": not experience
        assert c[k].experience_min_years is None and c[k].experience_text == ""


def test_experience_phrases_are_removed_from_the_title_but_intern_stays():
    c = cards()
    assert c["3900000102"].title == "Senior ML Engineer" and c["3900000105"].title == "Graduate Trainee"
    assert c["3900000104"].title == "Machine Learning Intern"
    assert model.split_experience_from_title("Analyst - 3-5 years") == "Analyst"
    assert model.split_experience_from_title("Engineer (Backend)") == "Engineer (Backend)"
    assert model.split_experience_from_title("Developer - Remote") == "Developer - Remote"


@pytest.mark.parametrize("texts,expected", [
    (["Senior ML Engineer (4+ yrs)"], (4, "4+ yrs")),
    (["3-5 years of experience required"], (3, "3-5 years")),
    (["3 – 5 yrs"], (3, "3 – 5 yrs")),
    (["0-1 years"], (0, "0-1 years")),
    (["Minimum 2 years of relevant experience"], (2, "Minimum 2 years of relevant experience")),
    (["7 years"], (7, "7 years")),
    (["Fresher"], (0, "Fresher")), (["Freshers welcome"], (0, "Freshers")), (["Entry-level role"], (0, "Entry-level")),
    (["Machine Learning Intern"], (0, "Intern")), (["Summer Internship"], (0, "Internship")),
    (["Posted 5 years ago"], (None, "")), (["Company founded 12 years ago"], (None, "")),
    (["2000 applicants"], (None, "")), (["Internal Tools Engineer"], (None, "")),
    (["Data Analyst"], (None, "")), ([""], (None, "")), ([], (None, "")),
    (["x" * 400 + " 5 years"], (None, "")),
])
def test_find_experience(texts, expected):
    assert model.find_experience(texts) == expected


def test_a_number_beats_a_fresher_word_and_the_title_is_checked_first():
    assert model.find_experience(["Analyst", "fresher or 2+ years"])[0] == 2
    assert model.find_experience(["Engineer (5+ yrs)", "3+ yrs preferred"]) == (5, "5+ yrs")


# ---- the database ------------------------------------------------------------------------------------------------------------------
def test_experience_and_labels_are_saved_and_never_overwritten(tmp_path):
    store = Memory(tmp_path / "x.db")
    g = FakeGmailHtml("linkedin_cards.eml")
    jobs.import_thread(store, g, "t0")
    r = {x["title"]: x for x in rows(store)}
    assert (r["Senior ML Engineer"]["experience_min_years"], r["Senior ML Engineer"]["experience_text"]) == (4, "4+ yrs")
    assert (r["Machine Learning Intern"]["experience_min_years"], r["Machine Learning Intern"]["experience_text"]) == (0, "Intern")
    assert r["Data Analyst"]["experience_min_years"] is None and r["Data Analyst"]["experience_text"] is None
    assert json.loads(r["Data Analyst"]["extra_json"])["badges"] == {"easy_apply": True}
    store.conn.execute("UPDATE job_listings SET experience_min_years=9 WHERE title='Senior ML Engineer'")
    store.conn.commit()
    jobs.import_thread(store, g, "t0", force=True)
    assert {x["title"]: x for x in rows(store)}["Senior ML Engineer"]["experience_min_years"] == 9


def test_a_zero_minimum_is_stored_as_zero_not_null(tmp_path):
    store = Memory(tmp_path / "x.db")
    jobs.import_thread(store, FakeGmailHtml("linkedin_cards.eml"), "t0")
    zero = [x for x in rows(store) if x["title"] == "Graduate Trainee"][0]
    assert zero["experience_min_years"] == 0


def test_existing_databases_get_the_new_columns(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE job_listings (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, source_job_id TEXT NOT NULL, "
                "title TEXT NOT NULL, company TEXT NOT NULL DEFAULT '', location TEXT NOT NULL DEFAULT '', link TEXT NOT NULL DEFAULT '', "
                "app_email TEXT, posted_at TEXT, deadline TEXT, extra_json TEXT NOT NULL DEFAULT '{}', "
                "status TEXT NOT NULL DEFAULT 'new', fit TEXT, fit_reason TEXT, fit_json TEXT, resume_sha256 TEXT, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE (source, source_job_id))")
    con.execute("INSERT INTO job_listings(source,source_job_id,title,created_at,updated_at) VALUES ('linkedin','1','Old','t','t')")
    con.commit()
    con.close()
    store = Memory(path)
    cols = {r["name"] for r in store.conn.execute("PRAGMA table_info(job_listings)")}
    assert {"experience_min_years", "experience_text"} <= cols
    assert store.conn.execute("SELECT title, experience_min_years FROM job_listings").fetchone()[0] == "Old"


# ---- the pages -------------------------------------------------------------------------------------------------------------------------
def test_jobs_pages_show_experience_and_labels(tmp_path):
    from tests.test_jobs_ui import csrf, env
    client, sec, store, g = env(tmp_path)
    g.html_threads["aa000001"] = [load("linkedin_cards.eml")]
    client.post("/jobs/import", data=csrf(sec))
    page = client.get("/jobs").text
    assert "4+ yrs" in page and "Senior ML Engineer" in page and "Actively recruiting" not in page
    lid = [r for r in rows(store) if r["title"] == "Senior ML Engineer"][0]["id"]
    d = client.get(f"/jobs/{lid}").text
    assert "4+ yrs" in d and "minimum 4 years" in d and "actively recruiting" in d and "promoted" in d
    lid0 = [r for r in rows(store) if r["title"] == "Data Analyst"][0]["id"]
    d0 = client.get(f"/jobs/{lid0}").text
    assert "<dt>Experience</dt><dd>not stated</dd>" in d0 and "work mode" in d0.lower() and "easy apply" in d0


# ---- real alerts (private): shape only, nothing from them is copied anywhere ------------------------------------------------------------
PRIVATE = sorted((Path(__file__).parent / "fixtures_private").glob("thread_*.json"))


@pytest.mark.skipif(not PRIVATE, reason="no real alert saved in tests/fixtures_private/")
@pytest.mark.parametrize("path", PRIVATE, ids=lambda p: p.name)
def test_real_linkedin_titles_are_clean(path):
    for m in json.loads(path.read_text("utf-8")):
        r = parse_email(m["from"], m["subject"], m.get("html", ""), m.get("text", ""))
        for l in r.listings:
            assert not any(w in l.title for w in BADGE_WORDS), "badge / company text leaked into a title"
            assert l.title and (not l.company or l.company not in l.title)
            assert l.experience_min_years is None or l.experience_min_years >= 0
