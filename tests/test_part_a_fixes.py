"""Part A fixes from real use: Check mail progress + overall time limit, plain-word error causes (Claude login,
Gmail login, network) with the raw error kept in the log, and one listing per job across alerts. Fakes only."""
import asyncio
import logging
import socket
import time

import httplib2
import pytest

import agentco.agents.email.agent as agent_mod
from agentco import net
from agentco.jobs import store as jobs
from agentco.jobs.model import ParseResult, RawListing
from agentco.memory import Memory
from tests.ui_helpers import FakeGmail, make_client, make_thread

CLAUDE = "Claude login expired. Run `claude` then `/login` in another terminal, then retry."
GMAIL = "Gmail login expired. Run `agentco auth`, then retry."
NETMSG = "Can't reach Gmail. Run `agentco net-check`."


def esc(s):
    return s.replace("'", "&#39;")


def csrf(sec):
    return {"csrf": sec.csrf_token()}


def wait_status(client, needle, tries=80):
    html = ""
    for _ in range(tries):
        html = client.get("/check-mail/status").text
        if needle in html:
            return html
        time.sleep(0.05)
    return html


def finished(client, tries=100):
    for _ in range(tries):
        html = client.get("/check-mail/status").text
        if "Checking mail" not in html:
            return html
        time.sleep(0.05)
    return html


# ==================================== 2. errors in plain words ====================================
def refresh_error(msg="invalid_grant: Token has been expired or revoked."):
    from google.auth.exceptions import RefreshError
    return RefreshError(msg)


def http_401():
    from googleapiclient.errors import HttpError
    return HttpError(httplib2.Response({"status": 401}), b'{"error": {"message": "Request had invalid authentication credentials."}}')


@pytest.mark.parametrize("exc,expected", [
    (RuntimeError("triage failed: 'Invalid API key · Please run /login'"), CLAUDE),
    (RuntimeError("OAuth token has expired. Please obtain a new token or refresh your existing token."), CLAUDE),
    (RuntimeError("API Error: 401 {\"type\":\"error\",\"error\":{\"type\":\"authentication_error\"}}"), CLAUDE),
    (RuntimeError("the compose agent returned no usable email: 'Not logged in · Please run /login'"), CLAUDE),
    (refresh_error(), GMAIL),
    (refresh_error("bad token"), GMAIL),
    (http_401(), GMAIL),
    (TimeoutError("timed out"), NETMSG),
    (socket.gaierror(11001, "getaddrinfo failed"), NETMSG),
    (ConnectionResetError(10054, "reset"), NETMSG),
])
def test_known_causes_are_shown_in_plain_words(exc, expected):
    assert net.describe(exc) == expected


def test_a_wrapped_cause_is_still_recognised():
    try:
        try:
            raise refresh_error()
        except Exception as inner:
            raise RuntimeError("could not read the thread") from inner
    except RuntimeError as outer:
        assert net.describe(outer) == GMAIL and net.error_kind(outer) == "gmail_login"


def test_other_errors_keep_their_type_and_text():
    assert net.describe(ValueError("weird thing")) == "ValueError: weird thing"
    assert net.error_kind(ValueError("x")) is None
    from googleapiclient.errors import HttpError
    assert net.error_kind(HttpError(httplib2.Response({"status": 404}), b"{}")) is None


def test_the_raw_error_stays_in_the_terminal_log(caplog):
    caplog.set_level(logging.WARNING, logger="agentco.errors")
    shown = net.describe(RuntimeError("Invalid API key · Please run /login (raw detail 42)"))
    assert shown == CLAUDE and "raw detail 42" not in shown
    assert any("raw detail 42" in r.getMessage() and r.exc_info for r in caplog.records)


# ---- the triage loop stops on a login / network failure instead of silently skipping every thread ----
def inbox(n=3):
    g = FakeGmail({f"cc00000{i}": make_thread(f"cc00000{i}", f"Subject {i}", f"Body {i}", f"P{i} <p{i}@x.com>") for i in range(n)})
    g.inbox = list(g.threads)
    return g


TRIAGE = {"category": "fyi", "action_type": "none", "summary": "s", "deadline": None, "urgency": "low",
          "relevance": "low", "item_type": "", "label": "", "reason": "r"}


def test_a_claude_login_failure_stops_the_run_with_that_error(tmp_path, monkeypatch):
    calls = []

    async def classify(thread):
        calls.append(thread["id"])
        raise RuntimeError("triage failed: 'Invalid API key · Please run /login'")
    monkeypatch.setattr(agent_mod, "classify", classify)
    with pytest.raises(RuntimeError):
        asyncio.run(agent_mod.run_triage(Memory(tmp_path / "a.db"), inbox(), limit=3))
    assert len(calls) == 1                                                       # not tried on every thread


def test_an_ordinary_failure_on_one_thread_is_still_skipped(tmp_path, monkeypatch):
    async def classify(thread):
        if thread["id"] == "cc000000":
            raise RuntimeError("triage failed: 'garbled output'")
        return agent_mod.normalize_triage(TRIAGE)
    monkeypatch.setattr(agent_mod, "classify", classify)
    rows = asyncio.run(agent_mod.run_triage(Memory(tmp_path / "a.db"), inbox(3), limit=3))
    assert [r["thread_id"] for r in rows] == ["cc000001", "cc000002"]


def test_progress_is_reported_for_each_thread(tmp_path, monkeypatch):
    async def classify(thread):
        return agent_mod.normalize_triage(TRIAGE)
    monkeypatch.setattr(agent_mod, "classify", classify)
    seen = []
    asyncio.run(agent_mod.run_triage(Memory(tmp_path / "a.db"), inbox(3), limit=2, progress=lambda d, t: seen.append((d, t))))
    assert seen == [(1, 2), (2, 2)]


def test_check_mail_shows_the_plain_cause(tmp_path):
    cases = [(RuntimeError("triage failed: 'Invalid API key · Please run /login'"), CLAUDE),
             (refresh_error(), GMAIL), (TimeoutError("timed out"), NETMSG)]
    for i, (exc, msg) in enumerate(cases):
        async def checker(store, gmail, limit, _e=exc):
            raise _e
        client, sec, store = make_client(tmp_path / str(i), checker=checker)
        client.post("/check-mail", data=csrf(sec), headers={"HX-Request": "true"})
        html = wait_status(client, "Check failed")
        assert f"Check failed: {esc(msg)}" in html, html                       # visible, not only in a tooltip
        assert "Traceback" not in html and "RefreshError" not in html


def test_compose_shows_the_plain_cause(tmp_path):
    async def composer(topic, description):
        raise RuntimeError("the compose agent returned no usable email: 'Not logged in · Please run /login'")
    client, sec, store = make_client(tmp_path, composer=composer)
    r = client.post("/compose", data={**csrf(sec), "to": "a@b.co", "topic": "t", "description": "d"})
    assert r.status_code == 200 and esc(CLAUDE) + " Nothing was created." in r.text and "returned no usable" not in r.text


# ==================================== 1. progress + overall time limit ====================================
def test_check_mail_shows_triaging_n_of_m_while_it_runs(tmp_path):
    gate = {"go": False}

    async def checker(store, gmail, limit, progress=None):
        for i in range(1, 4):
            progress(i, 3)
            while not gate["go"] and i == 2:
                await asyncio.sleep(0.02)
        return []
    client, sec, store = make_client(tmp_path, checker=checker)
    client.post("/check-mail", data=csrf(sec), headers={"HX-Request": "true"})
    html = wait_status(client, "Triaging 2 of 3")
    assert "Checking mail" in html and "Triaging 2 of 3…" in html
    gate["go"] = True
    done = finished(client)
    assert "Checked" in done and "Triaging" not in done


def test_an_old_style_checker_without_progress_still_works(tmp_path):
    async def checker(store, gmail, limit):
        return []
    client, sec, store = make_client(tmp_path, checker=checker)
    client.post("/check-mail", data=csrf(sec), headers={"HX-Request": "true"})
    assert "Checked" in finished(client)


def test_the_overall_time_limit_ends_with_a_clear_error_not_an_endless_spinner(tmp_path):
    async def checker(store, gmail, limit, progress=None):
        store.set_fact("email", "email:thread:dd000001:triage", {"category": "fyi"}, source="test")   # work done before the limit
        progress(1, 20)
        await asyncio.sleep(30)
        return []
    client, sec, store = make_client(tmp_path, checker=checker, check_timeout=0.4)
    t0 = time.monotonic()
    client.post("/check-mail", data=csrf(sec), headers={"HX-Request": "true"})
    html = wait_status(client, "Check failed")
    assert time.monotonic() - t0 < 5
    assert "Check failed: Check mail stopped after 0.4 seconds (time limit)." in html and "spinner" not in html
    assert "run Check mail again to continue" in html
    assert store.get_fact("email:thread:dd000001:triage") is not None                  # what was done is kept
    assert any(a["tool"] == "ui.check_mail" and not a["ok"] for a in store.list_audit(20))


def test_the_time_limit_message_in_minutes():
    from agentco.ui.routes_replies import _timeout_message
    assert _timeout_message(300).startswith("Check mail stopped after 5 minute(s) (time limit).")


# ==================================== 3. one listing per job across alerts ====================================
def L(source, jid, title, company, location, link=""):
    return RawListing(source=source, source_job_id=jid, title=title, company=company, location=location,
                      link=link or f"https://{'internshala' if source == 'internshala' else source}.com/x/{jid}")


def save(store, thread, *ls):
    return jobs.save_result(store, ParseResult(source="x", kind="listings", listings=list(ls)), thread, "m")


def rows(store, sql="SELECT * FROM job_listings"):
    return [dict(r) for r in store.conn.execute(sql)]


def test_the_same_job_from_several_alerts_is_one_listing_with_every_alert_linked(tmp_path):
    store = Memory(tmp_path / "d.db")
    r1 = save(store, "t1", L("internshala", "1700000001", "Machine Learning Intern", "Acme Robotics", "Bengaluru"))
    r2 = save(store, "t2", L("linkedin", "3900000001", "Machine Learning Intern", "Acme Robotics Pvt. Ltd.", "Bangalore, India"))
    r3 = save(store, "t3", L("unstop", "1700000099", "machine learning intern", "ACME ROBOTICS", "Bengaluru (Hybrid)"))
    assert (r1["new"], r1["merged"]) == (1, 0) and (r2["new"], r2["merged"]) == (0, 1) and (r3["new"], r3["merged"]) == (0, 1)
    (only,) = rows(store)
    assert {t["thread_id"] for t in rows(store, "SELECT * FROM job_listing_threads")} == {"t1", "t2", "t3"}
    srcs = {(s["source"], s["source_job_id"]) for s in rows(store, "SELECT * FROM job_listing_sources")}
    assert srcs == {("internshala", "1700000001"), ("linkedin", "3900000001"), ("unstop", "1700000099")}
    ev = [e for e in rows(store, "SELECT * FROM job_events") if e["kind"] == "duplicate_merged"]
    assert len(ev) == 2 and all(e["listing_id"] == only["id"] for e in ev)


def test_seeing_a_merged_source_again_is_not_counted_twice(tmp_path):
    store = Memory(tmp_path / "d.db")
    save(store, "t1", L("internshala", "1", "ML Intern", "Acme", "Pune"))
    assert save(store, "t2", L("linkedin", "39000001", "ML Intern", "Acme", "Pune, India"))["merged"] == 1
    again = save(store, "t3", L("linkedin", "39000001", "ML Intern", "Acme", "Pune, India"))
    assert (again["new"], again["merged"]) == (0, 0) and len(rows(store)) == 1


@pytest.mark.parametrize("a,b", [
    (("ML Intern", "Acme", "Pune"), ("ML Intern", "Acme", "Mumbai")),                  # another city
    (("ML Intern", "Acme", "Pune"), ("Data Analyst", "Acme", "Pune")),                 # another role
    (("ML Intern", "Acme", "Pune"), ("ML Intern", "Acme Labs", "Pune")),               # another company
    (("ML Intern", "", "Pune"), ("ML Intern", "", "Pune")),                            # unknown company: never merged
    (("ML Intern", "Acme", "Remote"), ("ML Intern", "Acme", "Pune")),
])
def test_different_jobs_are_not_merged(tmp_path, a, b):
    store = Memory(tmp_path / "d.db")
    save(store, "t1", L("internshala", "1", *a))
    r = save(store, "t2", L("linkedin", "39000002", *b))
    assert r["merged"] == 0 and len(rows(store)) == 2


def test_merging_never_overwrites_your_status_or_edits(tmp_path):
    store = Memory(tmp_path / "d.db")
    save(store, "t1", L("internshala", "1", "ML Intern", "Acme", "Pune"))
    lid = rows(store)[0]["id"]
    jobs.set_status(store, lid, "applied")
    store.conn.execute("UPDATE job_listings SET title='ML Intern (my note)' WHERE id=?", (lid,))
    store.conn.commit()
    save(store, "t2", L("linkedin", "39000003", "ML Intern", "Acme", "Pune"))        # dedupe key was set on insert
    (row,) = rows(store)
    assert row["status"] == "applied" and row["title"] == "ML Intern (my note)"


def test_listings_saved_before_the_dedupe_key_existed_are_matched_too(tmp_path):
    store = Memory(tmp_path / "d.db")
    save(store, "t1", L("internshala", "1", "ML Intern", "Acme", "Pune"))
    store.conn.execute("UPDATE job_listings SET dedupe_key=NULL")
    store.conn.commit()

    class G:
        def get_thread_html(self, tid):
            return [{"id": "m", "from": "LinkedIn <fixture-sender@linkedin.com>", "subject": "jobs",
                     "html": '<table><tr><td><a href="https://www.linkedin.com/comm/jobs/view/3900000777"><div>ML Intern</div>'
                             '<div>Acme · Pune, India</div></a></td></tr></table>', "text": ""}]
    r = jobs.import_thread(store, G(), "t9")
    assert (r["new"], r["merged"]) == (0, 1) and len(rows(store)) == 1


@pytest.mark.parametrize("a,b", [
    ("Bangalore", "Bengaluru"), ("Pune, India", "Pune"), ("Gurgaon", "Gurugram"),
    ("Work from home", "Remote"), ("Bengaluru (Hybrid)", "Bangalore"), ("New Delhi", "Delhi"),
])
def test_location_normalisation(a, b):
    assert jobs.norm_location(a) == jobs.norm_location(b)


def test_jobs_page_and_check_mail_report_how_many_duplicates_were_merged(tmp_path):
    from tests.test_jobs_ui import env
    from tests.test_jobs_parsers import load
    from tests.ui_helpers import seed
    client, sec, store, g = env(tmp_path)
    seed(store, "aa000007", "Same jobs from LinkedIn", sender="LinkedIn <fixture-sender@linkedin.com>",
         category="job_alert", action_type="none")
    g.html_threads["aa000007"] = [{"id": "m7", "from": "LinkedIn <fixture-sender@linkedin.com>", "subject": "jobs", "text": "",
                                   "html": '<table><tr><td><a href="https://www.linkedin.com/comm/jobs/view/3900000555">'
                                           "<div>Machine Learning Intern</div><div>Acme Robotics · Remote</div></a></td></tr></table>"}]
    client.post("/jobs/import", data=csrf(sec))
    page = client.get("/jobs").text
    assert "1 duplicate(s) merged." in page                                     # Internshala "Work from home" == LinkedIn "Remote"
    assert page.count("<strong>Machine Learning Intern</strong>") == 1


def test_check_mail_summary_shows_merged_duplicates(tmp_path):
    from tests.test_jobs_ui import env
    from tests.ui_helpers import seed

    async def checker(store, gmail, limit):
        return []
    client, sec, store, g = env(tmp_path, checker=checker)
    seed(store, "aa000007", "Same jobs from LinkedIn", sender="LinkedIn <fixture-sender@linkedin.com>",
         category="job_alert", action_type="none")
    g.html_threads["aa000007"] = [{"id": "m7", "from": "LinkedIn <fixture-sender@linkedin.com>", "subject": "jobs", "text": "",
                                   "html": '<table><tr><td><a href="https://www.linkedin.com/comm/jobs/view/3900000556">'
                                           "<div>Machine Learning Intern</div><div>Acme Robotics · Remote</div></a></td></tr></table>"}]
    client.post("/check-mail", data={**csrf(sec), "next": "/replies"}, headers={"HX-Request": "true"})
    html = wait_status(client, "duplicate(s) merged")
    assert "1 duplicate(s) merged" in html
