"""Alerts whose links are all tracking redirects: refused, explained, shown on the Jobs page, never fetched or stored."""
import socket

import pytest

from agentco import cli
from agentco.jobs import model, store as jobs
from agentco.jobs.parsers import parse_email
from agentco.memory import Memory
from tests.test_jobs_parsers import FIX, TODAY, FakeGmailHtml, load, parse, rows

MESSAGE = "Links are tracking redirects and cannot be verified; this alert is not imported as listings."
NAME = "unstop_tracking_redirects.eml"


def test_redirect_only_alert_is_refused_with_the_exact_message():
    r = parse(NAME)
    assert (r.listings, r.invites, r.unverifiable) == ([], [], True)
    assert r.notes == [MESSAGE] and model.TRACKING_NOTE == MESSAGE
    assert "tracker.example" not in repr(r)                           # no redirect URL is carried anywhere in the result


def test_a_few_redirect_links_among_real_ones_do_not_block_the_listings():
    html = ('<table><tr><td><a href="https://unstop.com/jobs/ai-intern-orbit-1700000071">AI Intern</a><div>Orbit</div></td></tr></table>'
            + "".join(f'<a href="https://tracker.example/c/{i}">x</a>' for i in range(5)))
    r = parse_email("Unstop <fixture-sender@unstop.com>", "s", html, today=TODAY)
    assert len(r.listings) == 1 and r.unverifiable is False and MESSAGE not in r.notes


def test_two_stray_links_are_not_enough_to_call_an_alert_unverifiable():
    html = "".join(f'<a href="https://tracker.example/c/{i}">x</a>' for i in range(2))
    r = parse_email("Unstop <fixture-sender@unstop.news>", "s", html, today=TODAY)
    assert r.unverifiable is False and r.listings == [] and any("could not parse" in n for n in r.notes)


def test_a_single_wrapped_link_alert_stays_a_plain_could_not_parse():
    r = parse("redirect_links.eml")
    assert r.unverifiable is False and any("could not parse" in n for n in r.notes)


def test_nothing_is_fetched_or_followed(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise AssertionError("the parser or importer touched the network")
    monkeypatch.setattr(socket.socket, "connect", boom)
    monkeypatch.setattr(socket, "getaddrinfo", boom)
    parse(NAME)
    jobs.import_thread(Memory(tmp_path / "n.db"), FakeGmailHtml(NAME), "t0")


def test_import_records_the_alert_as_unverifiable_and_stores_no_url(tmp_path):
    store = Memory(tmp_path / "u.db")
    r = jobs.import_thread(store, FakeGmailHtml(NAME), "t0")
    assert (r["kind"], r["listings"], r["new"], r["note"]) == ("unverifiable", 0, 0, MESSAGE)
    assert rows(store) == [] and rows(store, "job_invites") == []
    (imp,) = rows(store, "job_imports")
    assert (imp["kind"], imp["listings"], imp["note"]) == ("unverifiable", 0, MESSAGE)
    dump = repr([rows(store, t) for t in ("job_listings", "job_invites", "job_imports", "job_events", "job_listing_threads")])
    assert "tracker.example" not in dump and "http" not in dump
    assert jobs.import_thread(store, FakeGmailHtml(NAME), "t0")["skipped"] is True           # and it is not retried every time


def test_jobs_parse_file_prints_the_clear_message(capsys):
    class Args:
        path = str(FIX / NAME)
        sender, subject = "", ""
    assert cli.cmd_jobs_parse_file(Args) == 0
    out = capsys.readouterr().out
    assert MESSAGE in out and "listings=0" in out and "tracker.example" not in out and "could not parse" not in out


# ---- the Jobs page ---------------------------------------------------------------------------------------------------------------
def page_env(tmp_path, fixture=NAME):
    from tests.test_jobs_ui import csrf, env
    client, sec, store, g = env(tmp_path)
    g.html_threads["aa000001"] = [load(fixture)]
    return client, sec, store, g, csrf


def test_jobs_page_lists_alerts_that_produced_no_listings(tmp_path):
    client, sec, store, g, csrf = page_env(tmp_path)
    assert "Alerts not imported" not in client.get("/jobs").text                           # nothing imported yet
    client.post("/jobs/import", data=csrf(sec))
    page = client.get("/jobs").text
    assert "Alerts not imported <span" in page
    assert 'href="/thread/aa000001"' in page and "3 new internships matching your profile" in page      # subject from the triage fact
    assert "unverifiable links" in page and MESSAGE in page
    assert "tracker.example" not in page and "http://" not in page.split("Alerts not imported")[1].split("</section>")[0]


def test_unrecognised_layouts_are_listed_too_but_imported_alerts_are_not(tmp_path):
    client, sec, store, g, csrf = page_env(tmp_path, "changed_layout.eml")
    client.post("/jobs/import", data=csrf(sec))
    page = client.get("/jobs").text
    assert "Alerts not imported" in page and "layout not recognised" in page


def test_alerts_that_were_imported_are_not_listed_as_skipped(tmp_path):
    client, sec, store, g, csrf = page_env(tmp_path, "internshala_alert.eml")
    client.post("/jobs/import", data=csrf(sec))
    page = client.get("/jobs").text
    assert "Machine Learning Intern" in page and "Alerts not imported" not in page


def test_the_not_imported_section_escapes_subjects(tmp_path):
    from tests.test_jobs_ui import csrf, env
    from tests.ui_helpers import INJECT, seed
    client, sec, store, g = env(tmp_path)
    seed(store, "aa000077", INJECT, sender="Unstop <fixture-sender@unstop.news>", category="job_alert", action_type="none")
    g.html_threads["aa000077"] = [load(NAME)]
    client.post("/jobs/import", data=csrf(sec))
    page = client.get("/jobs").text
    assert "<script>alert(1)" not in page and "<img src=x" not in page and "&lt;script&gt;" in page


def test_the_section_never_changes_listings_or_statuses(tmp_path):
    client, sec, store, g, csrf = page_env(tmp_path)
    client.post("/jobs/import", data=csrf(sec))
    assert rows(store) == []
    assert client.get("/jobs").status_code == 200 and rows(store) == []
