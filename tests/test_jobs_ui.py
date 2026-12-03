"""The Jobs tab: listing, filters, sorting, deadline countdown, owner-only status changes, related emails,
and import (button + Check mail). Fake Gmail only; nothing is sent or fetched."""
import json
import re
import time
from datetime import datetime, timedelta

import pytest

from agentco.jobs import store as jobs
from tests.test_jobs_parsers import load
from tests.ui_helpers import FakeGmail, make_client, seed

ALERT, INVITE, BAD = "aa000001", "aa000002", "aa000003"
SENDER_I = "Internshala <fixture-sender@internshala.com>"


def csrf(sec):
    return {"csrf": sec.csrf_token()}


def env(tmp_path, **kw):
    g = FakeGmail()
    g.html_threads = {ALERT: [load("internshala_alert.eml")], INVITE: [load("internshala_interview.eml")],
                      BAD: [load("changed_layout.eml")]}
    client, sec, store = make_client(tmp_path, gmail=g, **kw)
    seed(store, ALERT, "3 new internships matching your profile", sender=SENDER_I, category="job_alert", action_type="none")
    seed(store, INVITE, "Interview invitation from Acme Robotics", sender=SENDER_I, category="needs_you", action_type="attend")
    return client, sec, store, g


def rows(store, sql="SELECT * FROM job_listings"):
    return [dict(r) for r in store.conn.execute(sql)]


def imported(tmp_path):
    client, sec, store, g = env(tmp_path)
    r = client.post("/jobs/import", data=csrf(sec))
    assert r.status_code == 303
    return client, sec, store, g


def iso(delta):
    return (datetime.now() + delta).replace(microsecond=0).isoformat(timespec="minutes")


def add_listing(store, title, **kw):
    now = datetime.now().isoformat(timespec="seconds")
    cols = {"source": "internshala", "source_job_id": str(abs(hash(title)) % 10**8 + 10**7), "title": title,
            "company": "Co", "location": "", "link": "", "created_at": now, "updated_at": now, **kw}
    store.conn.execute(f"INSERT INTO job_listings({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", list(cols.values()))
    store.conn.commit()
    return store.conn.execute("SELECT max(id) FROM job_listings").fetchone()[0]


# ---- the tab, the import button, Check mail ----------------------------------------------------------------------------
def test_jobs_tab_is_in_the_header_and_needs_a_session(tmp_path):
    client, sec, store, g = env(tmp_path)
    for path in ("/replies", "/", "/sent", "/compose", "/jobs"):
        assert re.search(r'href="/jobs"[^>]*>Jobs</a>', client.get(path).text), path
    anon, _, _ = make_client(tmp_path / "anon", login=False)
    assert anon.get("/jobs").status_code == 403 and anon.post("/jobs/import").status_code == 403


def test_empty_state_explains_how_to_import(tmp_path):
    client, sec, store, g = env(tmp_path)
    assert "No listings yet" in client.get("/jobs").text


def test_import_button_parses_triaged_alert_threads_and_reports(tmp_path):
    client, sec, store, g = imported(tmp_path)
    page = client.get("/jobs").text
    assert "Machine Learning Intern" in page and "Generative AI Engineering Intern" in page and "Software Development Engineer" in page
    assert "Looked at 2 email(s)" in page and "new, 0 duplicate(s) merged." in page
    assert "Looked at" not in client.get("/jobs").text                        # the message is shown once
    client.post("/jobs/import", data=csrf(sec))
    assert "Nothing new to import" in client.get("/jobs").text
    assert len(rows(store)) == 3


def test_unreadable_thread_does_not_stop_the_rest(tmp_path):
    client, sec, store, g = env(tmp_path)
    seed(store, "aa000009", "Another alert", sender=SENDER_I, category="job_alert", action_type="none")   # no html fixture: Gmail raises
    client.post("/jobs/import", data=csrf(sec))
    assert len(rows(store)) == 3 and "could not be read" in client.get("/jobs").text


def test_check_mail_imports_new_alerts_automatically(tmp_path):
    async def checker(store, gmail, limit):
        return []
    client, sec, store, g = env(tmp_path, checker=checker)
    client.post("/check-mail", data={**csrf(sec), "next": "/replies"}, headers={"HX-Request": "true"})
    for _ in range(100):
        if len(rows(store)) == 3:
            break
        time.sleep(0.1)
    assert len(rows(store)) == 3
    for _ in range(30):
        if "job(s) found" in client.get("/check-mail/status").text:
            break
        time.sleep(0.1)
    assert "4 job(s) found" in client.get("/check-mail/status").text


def test_a_failing_import_never_breaks_check_mail(tmp_path):
    async def checker(store, gmail, limit):
        return [{"draft_id": None}]
    client, sec, store, g = env(tmp_path, checker=checker)
    g.html_threads = {}                                                   # every fetch raises
    client.post("/check-mail", data={**csrf(sec), "next": "/replies"}, headers={"HX-Request": "true"})
    for _ in range(60):
        txt = client.get("/check-mail/status").text
        if "Checked" in txt:
            break
        time.sleep(0.1)
    assert "Checked" in txt and "Check failed" not in txt


# ---- listing, countdown, flags, fit ---------------------------------------------------------------------------------------
def test_rows_show_company_deadline_countdown_email_flag_and_unscored_fit(tmp_path):
    client, sec, store, g = imported(tmp_path)
    page = client.get("/jobs").text
    assert "Acme Robotics" in page and "Work from home" in page and "has email" in page and "not scored" in page
    assert "Internshala" in page and "15 Dec" in page and "in " in page
    assert 'href="/jobs/' in page


def test_deadline_countdown_and_overdue(tmp_path):
    client, sec, store, g = env(tmp_path)
    add_listing(store, "Soon role", deadline=iso(timedelta(days=2, hours=3)))
    add_listing(store, "Late role", deadline=iso(-timedelta(days=1)))
    page = client.get("/jobs").text
    assert "in 2d" in page and "overdue" in page and 'class="overdue"' in page


def test_scam_wording_is_flagged_next_to_the_listing(tmp_path):
    client, sec, store, g = env(tmp_path)
    g.html_threads[ALERT] = [load("hostile_alert.eml")]
    client.post("/jobs/import", data=csrf(sec))
    assert "check carefully" in client.get("/jobs").text
    lid = rows(store)[0]["id"]
    d = client.get(f"/jobs/{lid}").text
    assert "Scam-style wording" in d and "bank details" in d and "fixture-scam@example.com" in d


# ---- sorting and filters ------------------------------------------------------------------------------------------------------
def titles(client, query=""):
    import re
    page = client.get("/jobs" + query).text
    return re.findall(r'<a href="/jobs/\d+"><strong>(.*?)</strong>', page)


def test_default_sort_is_open_first_then_fit_then_earliest_deadline(tmp_path):
    client, sec, store, g = env(tmp_path)
    add_listing(store, "C no deadline")
    add_listing(store, "B later", deadline=iso(timedelta(days=10)))
    add_listing(store, "A sooner", deadline=iso(timedelta(days=3)))
    add_listing(store, "H high fit", fit="high", fit_reason="r", deadline=iso(timedelta(days=30)))
    add_listing(store, "Z closed", status="closed", deadline=iso(timedelta(days=1)))
    assert titles(client) == ["H high fit", "A sooner", "B later", "C no deadline"]          # closed hidden from "open"
    assert titles(client, "?status=all") == ["H high fit", "A sooner", "B later", "C no deadline", "Z closed"]
    assert titles(client, "?status=closed") == ["Z closed"]


def test_filters(tmp_path):
    client, sec, store, g = env(tmp_path)
    add_listing(store, "Soon one", deadline=iso(timedelta(days=2)), app_email="hr@example.com", company="Zed")
    add_listing(store, "Far one", deadline=iso(timedelta(days=60)), source="unstop", company="Yarn", location="Pune")
    add_listing(store, "Reviewing one", status="reviewing")
    assert titles(client, "?soon=1") == ["Soon one"]
    assert titles(client, "?email=1") == ["Soon one"]
    assert titles(client, "?source=unstop") == ["Far one"]
    assert titles(client, "?status=reviewing") == ["Reviewing one"]
    assert titles(client, "?q=pune") == ["Far one"] and titles(client, "?q=zed") == ["Soon one"]
    assert titles(client, "?status=bogus&source=nope") == titles(client)                       # junk falls back to defaults
    assert "No listings match" in client.get("/jobs?q=nothing-here").text


# ---- escaping and links -------------------------------------------------------------------------------------------------------
def test_listing_fields_are_escaped_and_only_https_links_are_offered(tmp_path):
    client, sec, store, g = env(tmp_path)
    evil = '<script>alert(1)</script><img src=x onerror=alert(2)>'
    a = add_listing(store, evil, company=evil, location=evil, extra_json=json.dumps({"stipend": evil, "flags": [evil]}),
                    link="javascript:alert(3)", app_email="x@example.com")
    b = add_listing(store, "Good link", link="https://internshala.com/internship/detail/x1700000001")
    for page in (client.get("/jobs").text, client.get(f"/jobs/{a}").text):
        assert "<script>alert(1)" not in page and "<img src=x" not in page and "&lt;script&gt;" in page
        assert 'href="javascript:' not in page
    good = client.get(f"/jobs/{b}").text
    assert 'href="https://internshala.com/internship/detail/x1700000001"' in good
    assert 'target="_blank" rel="noopener noreferrer nofollow"' in good and "Open on internshala.com" in good


# ---- status: only the owner changes it ------------------------------------------------------------------------------------------
def test_status_changes_only_by_post_with_csrf_and_is_logged(tmp_path):
    client, sec, store, g = imported(tmp_path)
    lid = rows(store)[0]["id"]
    assert client.post(f"/jobs/{lid}/status", data={"status": "applied"}).status_code == 403          # no CSRF
    assert rows(store)[0]["status"] == "new"
    r = client.post(f"/jobs/{lid}/status", data={**csrf(sec), "status": "applied", "next": "/jobs"})
    assert r.status_code == 303 and "n=job_status" in r.headers["location"]
    assert next(x for x in rows(store) if x["id"] == lid)["status"] == "applied"
    ev = rows(store, "SELECT * FROM job_events WHERE kind='status'")
    assert [(e["old"], e["new"], e["note"]) for e in ev] == [("new", "applied", "changed by you")]
    assert "Status updated." in client.get(r.headers["location"]).text
    r = client.post(f"/jobs/{lid}/status", data={**csrf(sec), "status": "applied"})
    assert "n=job_status_same" in r.headers["location"]
    r = client.post(f"/jobs/{lid}/status", data={**csrf(sec), "status": "hired!"})
    assert "n=bad_request" in r.headers["location"] and next(x for x in rows(store) if x["id"] == lid)["status"] == "applied"
    assert client.post("/jobs/99999/status", data={**csrf(sec), "status": "closed"}).status_code == 404


def test_visiting_pages_importing_and_checking_mail_never_change_a_status(tmp_path):
    client, sec, store, g = imported(tmp_path)
    lid = rows(store)[0]["id"]
    client.post(f"/jobs/{lid}/status", data={**csrf(sec), "status": "reviewing"})
    before = {r["id"]: r["status"] for r in rows(store)}
    for path in ("/jobs", f"/jobs/{lid}", "/jobs?status=all", "/replies"):
        client.get(path)
    jobs.import_thread(store, g, ALERT, force=True)
    jobs.import_thread(store, g, INVITE, force=True)
    client.post("/jobs/import", data=csrf(sec))
    assert {r["id"]: r["status"] for r in rows(store)} == before


def test_invite_suggestion_is_shown_but_applied_only_when_you_click(tmp_path):
    client, sec, store, g = imported(tmp_path)
    acme = next(r for r in rows(store) if r["company"] == "Acme Robotics")
    assert acme["status"] == "new"
    d = client.get(f"/jobs/{acme['id']}").text
    assert "Suggested status: <strong>interview</strong>" in d and "Nothing changes unless you click" in d
    assert "Interview invite" in client.get("/jobs").text
    client.post(f"/jobs/{acme['id']}/status", data={**csrf(sec), "status": "interview"})
    assert next(r for r in rows(store) if r["id"] == acme["id"])["status"] == "interview"
    assert "Suggested status" not in client.get(f"/jobs/{acme['id']}").text


def test_an_invite_without_a_listing_is_listed_on_the_jobs_page(tmp_path):
    client, sec, store, g = env(tmp_path)
    client.post("/jobs/import", data=csrf(sec))
    store.conn.execute("UPDATE job_invites SET listing_id=NULL")
    store.conn.commit()
    page = client.get("/jobs").text
    assert "Invites not linked to a listing" in page and "Acme Robotics" in page and "Interview" in page


# ---- related emails -----------------------------------------------------------------------------------------------------------
def test_related_emails_show_the_alert_the_invite_and_manual_links(tmp_path):
    client, sec, store, g = imported(tmp_path)
    acme = next(r for r in rows(store) if r["company"] == "Acme Robotics")
    d = client.get(f"/jobs/{acme['id']}").text
    assert f'href="/thread/{ALERT}"' in d and "3 new internships matching your profile" in d and "Job alert" in d
    assert f'href="/thread/{INVITE}"' in d and "Interview invitation from Acme Robotics" in d
    assert "None yet." not in d
    other = next(r for r in rows(store) if r["company"] == "Nimbus Labs")
    assert "n=job_linked" in client.post(f"/jobs/{other['id']}/link-thread", data={**csrf(sec), "thread_id": " aa0000ff "}).headers["location"]
    assert "Linked by you" in client.get(f"/jobs/{other['id']}").text
    for bad in ("", "not a thread", "../../etc", "zz"):
        assert "n=job_link_bad" in client.post(f"/jobs/{other['id']}/link-thread", data={**csrf(sec), "thread_id": bad}).headers["location"]
    assert client.get("/jobs/99999").status_code == 404


def test_the_jobs_tab_never_touches_gmail_drafts_or_sending(tmp_path):
    client, sec, store, g = imported(tmp_path)
    lid = rows(store)[0]["id"]
    client.post(f"/jobs/{lid}/status", data={**csrf(sec), "status": "applied"})
    client.post(f"/jobs/{lid}/link-thread", data={**csrf(sec), "thread_id": "aa0000ff"})
    for path in ("/jobs", f"/jobs/{lid}"):
        client.get(path)
    assert g.api_calls == [] and g.send_count == 0 and g.drafts == {} and g.updates == []
