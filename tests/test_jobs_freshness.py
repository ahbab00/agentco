"""Freshness first: the alert date of each listing, "Nd ago", stale marking, fresh-first sort, the Last 3 days filter,
bulk-closing stale listings (preview + confirm, status New only), the stack rule, and repeated alert emails listed once."""
import re
from datetime import datetime, timedelta, timezone

import pytest

from agentco import config
from agentco.jobs import scoring, store as jobs
from agentco.jobs.model import ParseResult, RawListing
from agentco.memory import Memory
from tests.test_jobs_ui import csrf, env
from tests.ui_helpers import seed


def iso_days_ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def rfc_days_ago(days):
    from email.utils import format_datetime
    return format_datetime(datetime.now(timezone.utc) - timedelta(days=days))


def add(store, title, days=None, fit=None, status="new", company="Acme", thread="t1", alert_date=None):
    l = RawListing(source="internshala", source_job_id=str(abs(hash((title, company))) % 10**9), title=title,
                   company=company, location="Remote", link="")
    jobs.save_result(store, ParseResult(source="internshala", kind="listings", listings=[l]), thread, "m",
                     alert_date or (iso_days_ago(days) if days is not None else None))
    lid = store.conn.execute("SELECT max(id) FROM job_listings").fetchone()[0]
    if fit:
        store.conn.execute("UPDATE job_listings SET fit=?, score_status='scored' WHERE id=?", (fit, lid))
    if status != "new":
        store.conn.execute("UPDATE job_listings SET status=? WHERE id=?", (status, lid))
    store.conn.commit()
    return lid


def row(store, lid):
    return dict(store.conn.execute("SELECT * FROM job_listings WHERE id=?", (lid,)).fetchone())


def titles(client, q=""):
    return re.findall(r'<a href="/jobs/\d+"><strong>(.*?)</strong>', client.get("/jobs" + q).text)


# ---- 1. the alert date -------------------------------------------------------------------------------------------------
def test_email_date_parsing():
    assert jobs.email_date("Sat, 21 Nov 2026 03:26:12 +0000") == "2026-11-21T03:26:12+00:00"
    assert jobs.email_date("Sat, 21 Nov 2026 08:56:12 +0530") == "2026-11-21T03:26:12+00:00"
    assert jobs.email_date("") is None and jobs.email_date("not a date") is None


def test_import_keeps_the_date_of_the_first_alert_that_brought_the_listing(tmp_path):
    store = Memory(tmp_path / "f.db")

    class G:
        def __init__(self, date):
            self.date = date

        def get_thread_html(self, tid):
            return [{"id": "m", "from": "LinkedIn <fixture-sender@linkedin.com>", "subject": "jobs", "date": self.date, "text": "",
                     "html": '<table><tr><td><a href="https://www.linkedin.com/comm/jobs/view/3900000901"><div>ML Intern</div>'
                             "<div>Acme · Remote</div></a></td></tr></table>"}]
    jobs.import_thread(store, G("Mon, 23 Nov 2026 10:00:00 +0000"), "aa000001")
    jobs.import_thread(store, G("Fri, 27 Nov 2026 10:00:00 +0000"), "aa000002")           # the same job again, later
    jobs.import_thread(store, G("Sat, 21 Nov 2026 10:00:00 +0000"), "aa000003")           # an older alert seen afterwards
    (r,) = [dict(x) for x in store.conn.execute("SELECT * FROM job_listings")]
    assert r["alert_date"] == "2026-11-21T10:00:00+00:00"


def test_backfill_fills_missing_dates_from_the_linked_alert_emails_read_only(tmp_path):
    store = Memory(tmp_path / "f.db")
    a = add(store, "ML Intern", thread="aa000011")
    b = add(store, "GenAI Intern", thread="aa000012", alert_date=iso_days_ago(1))
    calls = []

    class G:
        def get_thread_html(self, tid):
            calls.append(tid)
            return [{"id": "m1", "date": "Tue, 24 Nov 2026 09:00:00 +0000"}, {"id": "m2", "date": "Wed, 25 Nov 2026 09:00:00 +0000"}]
    r = jobs.backfill_alert_dates(store, G())
    assert r == {"threads": 1, "filled": 1, "failed": 0} and calls == ["aa000011"]           # only listings without a date
    assert row(store, a)["alert_date"] == "2026-11-24T09:00:00+00:00" and row(store, b)["alert_date"] != row(store, a)["alert_date"]
    assert jobs.backfill_alert_dates(store, G())["threads"] == 0


# ---- 2 + 3. age, stale, sort, filter --------------------------------------------------------------------------------------
def test_rows_show_their_age_and_stale_ones_say_may_be_closed(tmp_path):
    client, sec, store, g = env(tmp_path)
    add(store, "Fresh Intern", days=2)
    add(store, "Old Intern", days=9, company="Beta")
    page = client.get("/jobs").text
    assert "2d ago" in page and "9d ago, may be closed" in page and page.count("may be closed") == 1
    assert {r["status"] for r in store.conn.execute("SELECT status FROM job_listings")} == {"new"}     # never changed


def test_the_stale_limit_is_configurable(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "JOBS_STALE_DAYS", 3)
    client, sec, store, g = env(tmp_path)
    add(store, "Mid Intern", days=4)
    assert "may be closed" in client.get("/jobs").text


def test_fresh_first_then_fit_then_closeness_is_the_default(tmp_path):
    client, sec, store, g = env(tmp_path)
    add(store, "Old High GenAI Intern", days=10, fit="high", company="A")
    add(store, "Fresh Medium Software Intern", days=1, fit="medium", company="B")
    add(store, "Fresh High ML Intern", days=2, fit="high", company="C")
    add(store, "Fresh Medium GenAI Intern", days=3, fit="medium", company="D")
    assert titles(client) == ["Fresh High ML Intern", "Fresh Medium GenAI Intern", "Fresh Medium Software Intern",
                              "Old High GenAI Intern"]
    assert titles(client, "?sort=score")[0] == "Old High GenAI Intern"                     # the old order is still available
    assert titles(client, "?sort=newest")[0] == "Fresh Medium Software Intern"


def test_last_three_days_filter(tmp_path):
    client, sec, store, g = env(tmp_path)
    add(store, "Today Intern", days=0.2)
    add(store, "Two Days Intern", days=2, company="B")
    add(store, "Five Days Intern", days=5, company="C")
    assert set(titles(client, "?recent=3")) == {"Today Intern", "Two Days Intern"}
    assert len(titles(client, "?recent=7")) == 3                                            # only 3 is a filter


# ---- 4. bulk close stale --------------------------------------------------------------------------------------------------
def test_bulk_close_shows_a_preview_and_closes_only_stale_listings_still_at_new(tmp_path):
    client, sec, store, g = env(tmp_path)
    stale_new = add(store, "Old New Intern", days=10, company="A")
    stale_applied = add(store, "Old Applied Intern", days=10, status="applied", company="B")
    fresh_new = add(store, "Fresh New Intern", days=1, company="C")
    page = client.get("/jobs").text
    assert "1 listing(s) still at New are older than 7 days" in page
    preview = client.get("/jobs/stale-close").text
    assert "Old New Intern" in preview and "Old Applied Intern" not in preview and "Fresh New Intern" not in preview
    assert row(store, stale_new)["status"] == "new"                                         # the preview changes nothing
    assert client.post("/jobs/stale-close", data={"confirm": "yes"}).status_code == 403     # CSRF
    assert "n=bad_request" in client.post("/jobs/stale-close", data=csrf(sec)).headers["location"]   # no confirm field
    assert row(store, stale_new)["status"] == "new"
    r = client.post("/jobs/stale-close", data={**csrf(sec), "confirm": "yes", "ids": [str(stale_new)]})
    assert r.status_code == 303 and "Marked 1 of 1 previewed listing(s) Closed." in client.get("/jobs").text
    assert (row(store, stale_new)["status"], row(store, stale_applied)["status"], row(store, fresh_new)["status"]) == (
        "closed", "applied", "new")
    ev = [dict(e) for e in store.conn.execute("SELECT * FROM job_events WHERE listing_id=? AND kind='status'", (stale_new,))]
    assert ev[-1]["new"] == "closed" and ev[-1]["note"] == "changed by you"
    assert any(a["tool"] == "jobs.close_stale" for a in store.list_audit(10))


# ---- 5a. the stack rule ------------------------------------------------------------------------------------------------------
PROFILE = open(__import__("pathlib").Path(__file__).parent.parent / "eval" / "job_scoring_profile.md", encoding="utf-8").read()


def V(**kw):
    return {"fit": "medium", "reason": "Software intern", "resume_tags": [], "matched": [], "missing": [],
            "role_match": "software", "level": "entry", "location_ok": "yes", "stack_ok": "yes", **kw}


def test_an_entry_role_whose_main_stack_is_not_in_your_skills_is_medium():
    out = scoring.apply_rubric(V(stack_ok="no"), {"title": "Software Engineering Intern", "location": "City B"}, PROFILE)
    assert out["fit"] == "medium"
    out = scoring.apply_rubric(V(fit="high"), {"title": "Java Developer Intern", "location": "Remote"}, PROFILE)
    assert out["fit"] == "medium" and out["reason"].endswith("lowered to Medium: main stack is not in your skills")
    out = scoring.apply_rubric(V(), {"title": "Python Developer Intern", "location": "Remote"}, PROFILE)
    assert out["fit"] == "high"


def test_stack_ok_is_required_in_the_answer():
    base = {"fit": "high", "reason": "x", "resume_tags": [], "role_match": "genai", "level": "entry", "location_ok": "yes"}
    assert scoring.validate(base, []) is None
    assert scoring.validate({**base, "stack_ok": "maybe"}, []) is None
    assert scoring.validate({**base, "stack_ok": "no"}, []) is not None


def test_the_java_eval_case_now_expects_medium():
    import json
    from pathlib import Path
    data = json.loads((Path(__file__).parent.parent / "eval" / "job_scoring_cases.json").read_text("utf-8"))
    case = next(c for c in data["cases"] if c["id"] == "software-intern-java")
    assert case["expected"] == "medium" and case["required"] is True


# ---- 5b. a repeated alert email is listed once --------------------------------------------------------------------------------
def test_the_same_alert_email_twice_is_listed_once_with_both_copies(tmp_path):
    client, sec, store, g = env(tmp_path)
    blank = [{"id": "x", "from": "LinkedIn <fixture-sender@linkedin.com>", "subject": "s", "html": "<p>nothing</p>", "text": ""}]
    for t in ("aa000021", "aa000022"):
        seed(store, t, "Software Engineer Intern: Fixture AI : Own your AI", sender="LinkedIn <fixture-sender@linkedin.com>",
             category="job_alert", action_type="none")
        g.html_threads[t] = blank
    client.post("/jobs/import", data=csrf(sec))
    page = client.get("/jobs").text
    section = page.split("Alerts not imported <span")[1].split("</section>")[0]
    assert section.count("Software Engineer Intern: Fixture AI") == 1 and "(2 copies of this email" in section
    assert 'href="/thread/aa000021"' in section and 'href="/thread/aa000022"' in section



def preview_form(client):
    page = client.get("/jobs/stale-close").text
    form = re.search(r'<form method="post" action="/jobs/stale-close">(.*?)</form>', page, re.S).group(1)
    fields = re.findall(r'name="([^"]+)" value="([^"]*)"', form)
    return page, fields


def test_every_previewed_listing_becomes_closed(tmp_path):
    """Regression for "preview showed 29, the banner still said 28 afterwards": submit the preview's own form, exactly
    as the browser does, and check that every listing in the preview is Closed and the banner is gone."""
    client, sec, store, g = env(tmp_path)
    stale = [add(store, f"Stale Intern {i}", days=8 + i, company=f"C{i}") for i in range(29)]
    fresh = add(store, "Fresh Intern", days=1, company="F")
    page, fields = preview_form(client)
    previewed = [int(v) for k, v in fields if k == "ids"]
    assert sorted(previewed) == sorted(stale) and "Mark these 29 listing(s) Closed" in page
    data = {}
    for k, v in fields:
        data.setdefault(k, []).append(v)
    r = client.post("/jobs/stale-close", data=data)
    assert r.status_code == 303
    assert {row(store, i)["status"] for i in stale} == {"closed"} and row(store, fresh)["status"] == "new"
    jobs_page = client.get("/jobs").text
    assert "Marked 29 of 29 previewed listing(s) Closed." in jobs_page and "still at New are older than" not in jobs_page
    (a,) = [dict(x) for x in store.conn.execute("SELECT * FROM audit_log WHERE tool='jobs.close_stale'")]
    assert '"closed": [' in a["input_json"] and a["output_summary"].startswith("29 of 29 previewed")


def test_a_listing_that_changed_since_the_preview_is_left_alone_and_reported(tmp_path):
    client, sec, store, g = env(tmp_path)
    a = add(store, "Stale A", days=10, company="A")
    b = add(store, "Stale B", days=10, company="B")
    page, fields = preview_form(client)
    jobs.set_status(store, b, "applied")                                   # you applied to B after opening the preview
    data = {}
    for k, v in fields:
        data.setdefault(k, []).append(v)
    client.post("/jobs/stale-close", data=data)
    assert row(store, a)["status"] == "closed" and row(store, b)["status"] == "applied"
    assert "Marked 1 of 2 previewed listing(s) Closed. 1 changed since the preview" in client.get("/jobs").text


def test_ids_from_the_form_are_never_trusted(tmp_path):
    client, sec, store, g = env(tmp_path)
    fresh = add(store, "Fresh Intern", days=1, company="F")
    applied = add(store, "Old Applied", days=12, status="applied", company="P")
    client.post("/jobs/stale-close", data={**csrf(sec), "confirm": "yes", "ids": [str(fresh), str(applied), "99999"]})
    assert row(store, fresh)["status"] == "new" and row(store, applied)["status"] == "applied"


def test_a_refused_bulk_close_is_logged_too(tmp_path):
    client, sec, store, g = env(tmp_path)
    add(store, "Stale A", days=10)
    client.post("/jobs/stale-close", data={**csrf(sec), "confirm": "yes"})      # no ids: refused
    (a,) = [dict(x) for x in store.conn.execute("SELECT * FROM audit_log WHERE tool='jobs.close_stale'")]
    assert a["ok"] == 0 and "refused" in a["output_summary"]
