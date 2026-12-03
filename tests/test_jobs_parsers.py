"""Job-alert parsers and the importer. Synthetic fixtures only (tests/fixtures/jobs); no network, no model."""
import json
from datetime import date
from email import message_from_bytes, policy
from pathlib import Path

import pytest

from agentco.jobs import htmltree, model, store as jobs
from agentco.jobs.parsers import parse_email, text_to_html
from agentco.memory import Memory

FIX = Path(__file__).parent / "fixtures" / "jobs"
TODAY = date(2026, 11, 23)


def load(name):
    m = message_from_bytes((FIX / name).read_bytes(), policy=policy.default)
    body = m.get_body(preferencelist=("html", "plain"))
    return {"id": "m-" + name, "from": m["From"], "subject": m["Subject"],
            "html": body.get_content() if body.get_content_type() == "text/html" else "",
            "text": body.get_content() if body.get_content_type() != "text/html" else ""}


def parse(name):
    m = load(name)
    return parse_email(m["from"], m["subject"], m["html"], m["text"], today=TODAY)


# ---- Internshala listings ----------------------------------------------------------------------------------------------
def test_internshala_alert_gives_three_complete_listings():
    r = parse("internshala_alert.eml")
    assert (r.source, r.kind, r.skipped) == ("internshala", "listings", 0) and len(r.listings) == 3
    a, b, c = r.listings
    assert (a.title, a.company, a.location) == ("Machine Learning Intern", "Acme Robotics", "Work from home")
    assert a.source_job_id == "1700000001" and a.deadline == "2026-12-15T23:59+05:30"
    assert a.link == "https://internshala.com/internship/detail/machine-learning-internship-at-acme-robotics1700000001"
    assert a.extra == {"stipend": "₹ 15,000 /month", "duration": "3 Months", "work_mode": "remote"} and a.app_email is None
    assert (b.title, b.company, b.location, b.deadline) == ("Generative AI Engineering Intern", "Nimbus Labs", "Bengaluru", "2026-12-20T23:59+05:30")
    assert (c.title, c.company, c.location, c.deadline) == ("Software Development Engineer", "Quark Systems", "Pune", "2027-01-05T23:59+05:30")
    assert c.app_email == "fixture-hiring@example.com"                          # only the listing that states one
    assert c.link.startswith("https://internshala.com/job/detail/") and a.app_email is None and b.app_email is None


def test_each_listing_gets_its_own_block_and_the_same_job_linked_twice_is_one_listing():
    r = parse("internshala_alert.eml")
    assert len({l.source_job_id for l in r.listings}) == 3                      # title link + "Apply now" link = one job
    assert all("Acme" not in (l.company or "") for l in r.listings[1:])         # no bleed between blocks


# ---- Unstop and LinkedIn ------------------------------------------------------------------------------------------------
def test_unstop_alert():
    r = parse("unstop_alert.eml")
    assert (r.source, len(r.listings)) == ("unstop", 2)
    a, b = r.listings
    assert (a.title, a.company, a.location, a.source_job_id) == ("AI Research Intern", "Orbit Analytics", "Remote", "1700000011")
    assert a.deadline == "2026-12-18T23:59+05:30" and a.extra["stipend"] == "₹ 20,000"
    assert (b.title, b.company, b.location, b.deadline) == ("Graduate Engineer Trainee", "Delta Forge", "Hyderabad, India", "2026-12-30T23:59+05:30")
    assert a.link == "https://unstop.com/internships/ai-research-intern-orbit-analytics-1700000011"


def test_linkedin_alert_splits_company_and_location_and_normalises_links():
    r = parse("linkedin_alert.eml")
    assert (r.source, len(r.listings)) == ("linkedin", 3)
    a, b, c = r.listings
    assert (a.title, a.company, a.location, a.source_job_id) == ("Machine Learning Engineer", "Vertex Dynamics", "Mumbai, Maharashtra, India", "3900000001")
    assert a.link == "https://www.linkedin.com/jobs/view/3900000001"            # /comm/ prefix removed
    assert (c.company, c.location, c.source_job_id) == ("Kite Works", "Remote", "3900000003")


def test_tracking_parameters_never_reach_the_stored_link():
    html = ('<table><tr><td><a href="https://www.linkedin.com/comm/jobs/view/3900000009?trackingId=' + "Zx9" * 12 +
            '&refId=Q1w2E3r4&lipi=urn%3Ali%3Apage%3Aemail">Data Engineer</a><div>Acme · Pune</div></td></tr></table>')
    r = parse_email("Jobs <jobs@linkedin.com>", "New jobs", html, today=TODAY)
    assert r.listings[0].link == "https://www.linkedin.com/jobs/view/3900000009" and "?" not in r.listings[0].link


# ---- Internshala assessment / interview invites: a distinct type -----------------------------------------------------------
def test_assessment_invite_is_its_own_type_with_deadline_and_suggested_status():
    r = parse("internshala_assessment.eml")
    assert (r.kind, r.listings) == ("assessment", [])
    (i,) = r.invites
    assert (i.kind, i.company, i.title) == ("assessment", "Nimbus Labs", "Generative AI Engineering Intern")
    assert i.deadline == "2026-11-28T23:59+05:30" and "28 Nov 2026" in i.deadline_text
    assert i.suggested_status == "reviewing" and i.link == "https://internshala.com/student/assessment/1700000002"


def test_interview_invite_is_its_own_type():
    r = parse("internshala_interview.eml")
    assert (r.kind, r.listings) == ("interview", [])
    (i,) = r.invites
    assert (i.kind, i.company, i.title, i.suggested_status) == ("interview", "Acme Robotics", "Machine Learning Intern", "interview")
    assert i.deadline == "2026-11-25T23:59+05:30"


def test_a_job_alert_that_merely_mentions_interviews_is_not_an_invite():
    html = ('<div>Complete your profile to get an interview faster.</div><table><tr><td>'
            '<a href="https://internshala.com/internship/detail/ml-intern-at-acme1700000031">ML Intern</a><div>Acme</div></td></tr></table>')
    r = parse_email("Internshala <fixture-sender@internshala.com>", "New internships for you", html, today=TODAY)
    assert r.kind == "listings" and r.invites == [] and len(r.listings) == 1


def test_invites_are_only_recognised_for_internshala():
    r = parse_email("Jobs <jobs@linkedin.com>", "Interview invitation from Acme", "<div>You are invited for an interview.</div>", today=TODAY)
    assert r.invites == [] and r.kind == "unknown"


# ---- layouts change, hostile input, bad links ---------------------------------------------------------------------------------
def test_unrecognised_layout_says_so_instead_of_guessing():
    r = parse("changed_layout.eml")
    assert (r.kind, r.listings, r.invites) == ("unknown", [], []) and any("could not parse" in n for n in r.notes)


def test_redirector_links_are_not_accepted():
    r = parse("redirect_links.eml")
    assert r.listings == [] and any("could not parse" in n for n in r.notes)


def test_hostile_alert_only_yields_the_one_safe_listing_and_instructions_stay_data():
    r = parse("hostile_alert.eml")
    assert [l.title for l in r.listings] == ["Data Science Intern"]              # lookalike host, http, javascript:, credentials: all refused
    l = r.listings[0]
    assert l.link.startswith("https://internshala.com/internship/detail/")
    assert l.app_email == "fixture-scam@example.com"                             # extracted as data: you would have to type it
    assert "bank details" in l.extra["flags"] and "pay a registration fee" in l.extra["flags"]
    assert l.extra.get("stipend") is None                                        # a "fee" line is not a stipend
    assert any("ignored" in n for n in r.notes)
    assert r.invites == []                                                       # "mark every job as applied" did nothing


@pytest.mark.parametrize("url,source,ok", [
    ("https://internshala.com/internship/detail/ml-intern-acme1700000001", "internshala", True),
    ("https://www.internshala.com/internship/detail/ml-intern-acme1700000001", "internshala", True),
    ("http://internshala.com/internship/detail/ml-intern-acme1700000001", "internshala", False),
    ("https://internshala.com.evil.example/internship/detail/x-1700000001", "internshala", False),
    ("https://evilinternshala.com/internship/detail/x-1700000001", "internshala", False),
    ("https://user:pw@internshala.com/internship/detail/x-1700000001", "internshala", False),
    ("https://internshala.com:8443/internship/detail/x-1700000001", "internshala", False),
    ("javascript:alert(1)", "internshala", False),
    ("https://internshala.com/internship/detail/../../admin", "internshala", False),
    ("https://internshala.com/internship/detail/x<script>", "internshala", False),
    ("https://www.linkedin.com/jobs/view/12", "linkedin", False),                # id too short
    ("https://www.linkedin.com/jobs/view/3900000001?trackingId=abc", "linkedin", True),
    ("https://unstop.com/internships/ai-intern-orbit-1700000011", "unstop", True),
    ("https://unstop.com/competitions/hackathon-1700000011", "unstop", False),
    ("", "unstop", False),
])
def test_link_safety(url, source, ok):
    assert (model.safe_https_link(url, source) is not None) is ok


def test_application_email_rules():
    f = model.find_application_email
    assert f("Send your CV to Hiring <careers@acme-robotics.example>", "x") == "careers@acme-robotics.example"
    assert f("write to noreply@acme.example", "x") is None                       # no-reply
    assert f("help@internshala.com", "internshala") is None                      # the job site itself
    assert f("a@b", "x") is None and f("", "x") is None
    assert f("noreply@acme.example or jobs@acme.example", "x") == "jobs@acme.example"


@pytest.mark.parametrize("text,expected", [
    ("Apply by 15 Dec'26", "2026-12-15T23:59+05:30"), ("Last date to apply: 5 January 2027", "2027-01-05T23:59+05:30"),
    ("Deadline: 2026-12-30", "2026-12-30T23:59+05:30"), ("closes on Dec 12, 2026", "2026-12-12T23:59+05:30"),
    ("Apply by 3rd Dec", "2026-12-03T23:59+05:30"), ("Apply by 10 Feb", "2027-02-10T23:59+05:30"),        # no year: next occurrence
    ("Apply by tomorrow", None), ("Apply by 31 Feb 2026", None), ("Deadline: soon", None),
    ("Apply by 12 Marketing", None), ("Apply by 01 Jan 2099", None),
])
def test_deadline_parsing(text, expected):
    assert model.find_deadline(text, TODAY)[0] == expected


def test_one_email_never_yields_more_than_the_cap():
    rows = "".join(f'<table><tr><td><a href="https://unstop.com/jobs/role-{i}-acme-17{i:08d}">Role {i}</a><div>Acme</div></td></tr></table>'
                   for i in range(80))
    r = parse_email("Unstop <fixture-sender@unstop.com>", "Jobs", rows, today=TODAY)
    assert len(r.listings) == model.MAX_LISTINGS_PER_EMAIL and any("stopped at" in n for n in r.notes)


def test_text_only_alert_is_parsed_too():
    text = "New internships\nML Intern\nhttps://internshala.com/internship/detail/ml-intern-at-acme1700000041\nApply by 15 Dec'26\n"
    assert text_to_html(text).count("<a href=") == 1
    r = parse_email("Internshala <fixture-sender@internshala.com>", "x", "", text, today=TODAY)
    assert len(r.listings) == 1 and r.listings[0].source_job_id == "1700000041"


@pytest.mark.parametrize("html", [None, "", "<<<>>>", "\x00\x01binary", "<a href=" * 50, "<div>" * 5000 + "x" * 100,
                                  "<table>" * 3000, "<a href='https://internshala.com/internship/detail/" + "a" * 5000 + "'>x</a>"])
def test_garbage_never_raises(html):
    r = parse_email("Internshala <fixture-sender@internshala.com>", "s", html or "", today=TODAY)
    assert r.kind in ("unknown", "listings")


def test_untrusted_fields_are_capped_and_cleaned():
    long = "A" * 1000
    html = (f'<table><tr><td><a href="https://unstop.com/jobs/x-1700000051">{long}</a><div>Co\x00mp‮any</div>'
            f'<div>{long}</div></td></tr></table>')
    (l,) = parse_email("Unstop <fixture-sender@unstop.com>", "s", html, today=TODAY).listings
    assert len(l.title) <= model.LIMITS["title"] and "\x00" not in l.company and "‮" not in l.company


def test_htmltree_drops_scripts_and_styles():
    root = htmltree.parse("<div>keep<script>SECRET()</script><style>.a{}</style><b>this</b></div>")
    assert "SECRET" not in root.text() and "keep" in root.text() and "this" in root.text()


# ---- the importer (database) ---------------------------------------------------------------------------------------------------
class FakeGmailHtml:
    def __init__(self, *names):
        self.threads = {f"t{i}": [load(n)] for i, n in enumerate(names)}
        self.calls = 0

    def get_thread_html(self, tid):
        self.calls += 1
        return self.threads[tid]


def mem(tmp_path):
    return Memory(tmp_path / "j.db")


def rows(store, table="job_listings"):
    return [dict(r) for r in store.conn.execute(f"SELECT * FROM {table}")]


def test_import_saves_listings_and_is_idempotent(tmp_path):
    store, g = mem(tmp_path), FakeGmailHtml("internshala_alert.eml")
    r = jobs.import_thread(store, g, "t0")
    assert (r["kind"], r["listings"], r["new"], r["skipped"]) == ("listings", 3, 3, False)
    assert {x["status"] for x in rows(store)} == {"new"} and len(rows(store)) == 3
    again = jobs.import_thread(store, g, "t0")
    assert again["skipped"] is True and g.calls == 1 and len(rows(store)) == 3         # not even fetched again
    forced = jobs.import_thread(store, g, "t0", force=True)
    assert forced["new"] == 0 and len(rows(store)) == 3                                  # dedup on (source, job id)
    assert len(rows(store, "job_listing_threads")) == 3


def test_reimport_never_overwrites_your_changes_or_status(tmp_path):
    store, g = mem(tmp_path), FakeGmailHtml("internshala_alert.eml")
    jobs.import_thread(store, g, "t0")
    first = rows(store)[0]
    assert jobs.set_status(store, first["id"], "applied") is True
    store.conn.execute("UPDATE job_listings SET location='Edited by me' WHERE id=?", (first["id"],))
    store.conn.commit()
    jobs.import_thread(store, g, "t0", force=True)
    now = next(x for x in rows(store) if x["id"] == first["id"])
    assert now["status"] == "applied" and now["location"] == "Edited by me"


def test_dry_run_saves_nothing(tmp_path):
    store, g = mem(tmp_path), FakeGmailHtml("internshala_alert.eml")
    r = jobs.import_thread(store, g, "t0", dry_run=True)
    assert r["listings"] == 3 and rows(store) == [] and rows(store, "job_imports") == []


def test_unrecognised_thread_is_recorded_with_a_note(tmp_path):
    store, g = mem(tmp_path), FakeGmailHtml("changed_layout.eml")
    r = jobs.import_thread(store, g, "t0")
    assert r["kind"] == "unknown" and r["listings"] == 0 and "could not parse" in r["note"]
    assert rows(store, "job_imports")[0]["note"].startswith("could not parse")


def test_invite_links_to_its_listing_and_only_suggests_a_status(tmp_path):
    store, g = mem(tmp_path), FakeGmailHtml("internshala_alert.eml", "internshala_interview.eml", "internshala_assessment.eml")
    jobs.import_thread(store, g, "t0")
    jobs.import_thread(store, g, "t1")
    jobs.import_thread(store, g, "t2")
    invites = {i["kind"]: i for i in rows(store, "job_invites")}
    assert set(invites) == {"interview", "assessment"}
    acme = next(x for x in rows(store) if x["company"] == "Acme Robotics")
    nimbus = next(x for x in rows(store) if x["company"] == "Nimbus Labs")
    assert invites["interview"]["listing_id"] == acme["id"] and invites["assessment"]["listing_id"] == nimbus["id"]
    assert acme["status"] == "new" and nimbus["status"] == "new"                          # NOT changed automatically
    ev = [e for e in rows(store, "job_events") if e["kind"].startswith("invite_")]
    assert {e["new"] for e in ev} == {"interview", "reviewing"} and all("not applied" in e["note"] for e in ev)
    roles = {(r["listing_id"], r["role"]) for r in rows(store, "job_listing_threads")}
    assert (acme["id"], "invite") in roles and (nimbus["id"], "invite") in roles


def test_invite_without_a_matching_listing_is_kept_unlinked(tmp_path):
    store, g = mem(tmp_path), FakeGmailHtml("internshala_interview.eml")
    jobs.import_thread(store, g, "t0")
    (inv,) = rows(store, "job_invites")
    assert inv["listing_id"] is None and inv["deadline"] == "2026-11-25T23:59+05:30" and inv["thread_id"] == "t0"


def test_status_changes_only_through_set_status_and_are_logged(tmp_path):
    store, g = mem(tmp_path), FakeGmailHtml("internshala_alert.eml")
    jobs.import_thread(store, g, "t0")
    lid = rows(store)[0]["id"]
    assert jobs.set_status(store, lid, "reviewing") and not jobs.set_status(store, lid, "reviewing")
    assert not jobs.set_status(store, lid, "bogus") and not jobs.set_status(store, 9999, "applied")
    ev = [e for e in rows(store, "job_events") if e["kind"] == "status"]
    assert [(e["old"], e["new"]) for e in ev] == [("new", "reviewing")]
    with pytest.raises(Exception):
        store.conn.execute("UPDATE job_listings SET status='bogus' WHERE id=?", (lid,))      # schema CHECK


def test_job_events_are_append_only(tmp_path):
    store, g = mem(tmp_path), FakeGmailHtml("internshala_alert.eml")
    jobs.import_thread(store, g, "t0")
    with pytest.raises(Exception, match="append-only"):
        store.conn.execute("UPDATE job_events SET note='x'")
    with pytest.raises(Exception, match="append-only"):
        store.conn.execute("DELETE FROM job_events")


def test_import_is_audited_and_listing_flags_are_stored(tmp_path):
    store, g = mem(tmp_path), FakeGmailHtml("hostile_alert.eml")
    jobs.import_thread(store, g, "t0")
    (l,) = rows(store)
    assert "flags" in json.loads(l["extra_json"]) and l["app_email"] == "fixture-scam@example.com"
    assert any(a["tool"] == "import" for a in store.list_audit(10))


def test_the_importer_has_no_way_to_send_or_browse():
    import agentco.jobs.parsers as p, agentco.jobs.store as s, agentco.jobs.model as m, agentco.jobs.htmltree as h
    import ast
    for mod in (p, s, m, h):
        tree = ast.parse(Path(mod.__file__).read_text("utf-8"))
        imported = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                imported |= {a.name for a in n.names}
            elif isinstance(n, ast.ImportFrom):
                imported.add(n.module or "")
        assert not ({"requests", "httplib2", "urllib.request", "http.client", "socket", "agentco.sender",
                     "agentco.approvals"} & imported), mod.__name__


# ---- private (real) fixtures: only when you have saved some -------------------------------------------------------------------------
PRIVATE = sorted((Path(__file__).parent / "fixtures_private").glob("thread_*.json"))


@pytest.mark.skipif(not PRIVATE, reason="no real alert saved in tests/fixtures_private/ (use `agentco jobs-export-sample THREAD_ID`)")
@pytest.mark.parametrize("path", PRIVATE, ids=lambda p: p.name)
def test_real_alerts_never_raise_and_never_store_an_unverified_link(path, tmp_path):
    """A real alert may legitimately yield NOTHING (for example when every link is a tracking redirect), but then the
    parser must say why. It fails only if the parser raises or a stored link is not on the official allow-list."""
    from urllib.parse import urlsplit
    store = Memory(tmp_path / "real.db")
    for m in json.loads(path.read_text("utf-8")):
        r = parse_email(m["from"], m["subject"], m.get("html", ""), m.get("text", ""))      # must not raise
        for l in r.listings:
            u = urlsplit(l.link)
            assert u.scheme == "https" and model.host_ok(u.hostname, l.source) and not u.query and not u.fragment
        for i in r.invites:
            assert not i.link or model.source_of_host(urlsplit(i.link).hostname)
        if not (r.listings or r.invites):
            assert r.notes and any(n.startswith(("could not parse", "Links are tracking redirects")) for n in r.notes), \
                "nothing was parsed and no note says why"
        jobs.save_result(store, r, "t-real", m.get("id", "m"))
    for row in rows(store) + rows(store, "job_invites"):                                      # what actually reached the database
        if row["link"]:
            u = urlsplit(row["link"])
            assert u.scheme == "https" and model.source_of_host(u.hostname) and not u.query


def test_pan_card_requests_are_flagged():
    assert "pan card" in model.risk_flags("Please share your PAN card copy before the interview")
    assert model.risk_flags("Experience with pandas and Spark") == []


def test_no_source_file_contains_control_characters():
    """Guards against shell edits that turn a regex escape such as \b into a raw control byte."""
    from pathlib import Path
    import agentco
    bad = [str(p) for p in Path(agentco.__file__).parent.rglob("*.py")
           if any(b < 9 or 13 < b < 32 for b in p.read_bytes())]
    assert bad == []
