import csv
import hashlib
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import agentco
from agentco.digest import countdown_text
from agentco.eval import upsert_correction
from agentco.ui.routes_tasks import snooze_until
from tests.ui_helpers import (INJECT, FakeGmail, make_client, make_thread, seed, seed_draft)

ROOT = Path(agentco.__file__).parent.parent
FUTURE = "2099-01-02T08:56:00"


def csrf(sec):
    return {"csrf": sec.csrf_token()}


def task_of(store, tid):
    return next(t for t in store.list_tasks(owner="email") if t["ref"] == f"email:thread:{tid}")


# ---- countdown -------------------------------------------------------------------------------
def test_countdown_text():
    now = datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc)

    def at(delta):
        return (now + delta).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    assert countdown_text(at(timedelta(hours=15, minutes=4, seconds=20)), now) == "in 15h 4m"
    assert countdown_text(at(-timedelta(hours=2, minutes=10)), now) == "overdue 2h 10m"
    assert countdown_text(at(timedelta(days=2, hours=3)), now) == "in 2d 3h"
    assert countdown_text(at(timedelta(minutes=12)), now) == "in 12m"
    assert countdown_text(at(timedelta(seconds=20)), now) == "in <1m"
    assert countdown_text(at(-timedelta(days=1)), now) == "overdue 1d"
    assert countdown_text(None, now) == ""


def test_digest_shows_countdown_next_to_date(tmp_path):
    client, _, store = make_client(tmp_path)
    soon = (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    seed(store, "aa000001", "Do the thing", deadline=soon, urgency="high")
    assert re.search(r"in 5h 2\dm|in 5h 3\dm", client.get("/").text)


# ---- task actions ----------------------------------------------------------------------------
def test_done_moves_task_from_open_digest_to_closed_view_and_reopen_returns_it(tmp_path):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "Finish assessment")
    tid = task_of(store, "aa000001")["id"]
    assert "Finish assessment" in client.get("/").text
    r = client.post(f"/task/{tid}/done", data={**csrf(sec), "next": "/"})
    assert r.status_code == 303 and r.headers["location"].startswith("/?f=")
    assert "Finish assessment" not in client.get("/").text
    closed = client.get("/closed").text
    assert "Finish assessment" in closed and "done" in closed
    client.post(f"/task/{tid}/reopen", data=csrf(sec))
    assert "Finish assessment" in client.get("/").text
    assert "Finish assessment" not in client.get("/closed").text


def test_not_relevant_is_closed_with_reason(tmp_path):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "Spammy thing")
    tid = task_of(store, "aa000001")["id"]
    client.post(f"/task/{tid}/not-relevant", data=csrf(sec))
    assert task_of(store, "aa000001")["closed_reason"] == "not_relevant"
    assert "Spammy thing" not in client.get("/").text and "not relevant" in client.get("/closed").text.lower()


def test_snooze_hides_until_time_and_shows_under_closed(tmp_path):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "Later please")
    tid = task_of(store, "aa000001")["id"]
    r = client.post(f"/task/{tid}/snooze", data={**csrf(sec), "preset": "1w", "next": "/"})
    assert "?f=" in r.headers["location"]
    assert "Later please" not in client.get("/").text
    closed = client.get("/closed").text
    assert "Later please" in closed and "Snoozed" in closed and "Unsnooze" in closed
    # time passes: an expired snooze comes back by itself
    store.conn.execute("UPDATE tasks SET snooze_until=? WHERE id=?", ("2001-01-01T00:00:00+00:00", tid))
    store.conn.commit()
    assert "Later please" in client.get("/").text


def test_snooze_rejects_past_or_garbage_times(tmp_path):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "Stay open")
    tid = task_of(store, "aa000001")["id"]
    for bad in ({"until": "2001-01-01T09:00"}, {"until": "garbage"}, {"preset": "forever"}):
        data = {**csrf(sec), "preset": "tomorrow", **bad}
        assert "n=bad_snooze" in client.post(f"/task/{tid}/snooze", data=data).headers["location"]
    assert task_of(store, "aa000001")["snooze_until"] is None
    ok = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
    assert "?f=" in client.post(f"/task/{tid}/snooze", data={**csrf(sec), "until": ok}).headers["location"]


def test_snooze_until_presets():
    now = datetime(2026, 11, 21, 15, 0).astimezone()
    assert snooze_until("1h", "", now) == (now + timedelta(hours=1)).astimezone(timezone.utc)
    tm = snooze_until("tomorrow", "", now).astimezone()
    assert (tm.day, tm.hour) == (22, 9)
    assert snooze_until("nope", "", now) is None
    assert snooze_until("1w", "2099-01-01T00:00", now) is not None or True  # custom beyond a year -> None
    assert snooze_until("1w", "2099-01-01T00:00", now) is None


def test_group_mark_all_done_needs_confirmation(tmp_path):
    client, sec, store = make_client(tmp_path)
    ids = []
    for i in range(3):
        seed(store, f"aa00000{i}", f"Video assessment {i}", "Internshala <n@internshala.com>")
        ids.append(task_of(store, f"aa00000{i}")["id"])
    form = {"csrf": sec.csrf_token(), "next": "/", "task_id": [str(i) for i in ids]}
    page = client.post("/group/confirm", data=form)                        # step 1: only shows the list
    assert page.status_code == 200 and "Mark 3 item(s) done?" in page.text
    assert all(t["status"] == "open" for t in store.list_tasks(owner="email"))
    # step 2 without the confirmation flag does nothing
    r = client.post("/group/done", data=form)
    assert "n=bad_request" in r.headers["location"]
    assert all(t["status"] == "open" for t in store.list_tasks(owner="email"))
    r = client.post("/group/done", data={**form, "confirmed": "yes"})
    assert "?f=" in r.headers["location"]
    assert all(t["status"] == "done" for t in store.list_tasks(owner="email"))
    assert "Video assessment 1" in client.get("/closed").text


def test_task_actions_404_for_unknown_or_foreign_tasks(tmp_path):
    client, sec, store = make_client(tmp_path)
    store.create_task("sales", "not email's", ref="x")
    foreign = store.list_tasks(owner="sales")[0]["id"]
    for tid in (9999, foreign):
        assert client.post(f"/task/{tid}/done", data=csrf(sec)).status_code == 404
    assert store.get_task(foreign)["status"] == "open"


@pytest.mark.parametrize("evil", ["//evil.com", "https://evil.com/x", "/\\evil.com", "javascript:alert(1)", ""])
def test_redirect_target_is_sanitised(tmp_path, evil):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "X")
    tid = task_of(store, "aa000001")["id"]
    r = client.post(f"/task/{tid}/done", data={**csrf(sec), "next": evil})
    assert r.headers["location"].startswith("/?f=") and "evil" not in r.headers["location"]


# ---- wrong category -> PRIVATE eval file ------------------------------------------------------
def test_correction_writes_private_eval_row_not_the_example_file(tmp_path):
    example = ROOT / "eval" / "labeled_emails.example.csv"
    before = hashlib.sha256(example.read_bytes()).hexdigest()
    tid = "aa000001"
    g = FakeGmail({tid: make_thread(tid, "Webinar login", "Click here to join. Unsubscribe.", "Host <h@mail.com>")})
    private = tmp_path / "private_eval.csv"
    client, sec, store = make_client(tmp_path, gmail=g, eval_csv=private)
    seed(store, tid, "Webinar login", "Host <h@mail.com>", category="newsletter_noise", action_type="none",
         summary="A webinar mailer")
    r = client.post(f"/thread/{tid}/correct", data={**csrf(sec), "category": "needs_you"})
    assert r.status_code == 303 and "n=corrected" in r.headers["location"]
    rows = list(csv.DictReader(private.open(encoding="utf-8")))
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == tid and row["label"] == "needs_you"                      # my corrected label
    assert row["predicted_label"] == "newsletter_noise"                          # agent's original
    assert "Click here to join" in row["body"] and row["subject"] == "Webinar login"
    assert row["tag"] == "correction"
    assert hashlib.sha256(example.read_bytes()).hexdigest() == before             # example untouched
    assert str(private) != str(example)


def test_correcting_again_updates_the_same_row(tmp_path):
    tid = "aa000001"
    g = FakeGmail({tid: make_thread(tid)})
    private = tmp_path / "p.csv"
    client, sec, store = make_client(tmp_path, gmail=g, eval_csv=private)
    seed(store, tid, "S", category="fyi", action_type="none")
    client.post(f"/thread/{tid}/correct", data={**csrf(sec), "category": "job_alert"})
    client.post(f"/thread/{tid}/correct", data={**csrf(sec), "category": "newsletter_noise"})
    rows = list(csv.DictReader(private.open(encoding="utf-8")))
    assert len(rows) == 1 and rows[0]["label"] == "newsletter_noise" and rows[0]["predicted_label"] == "fyi"


def test_correction_moves_thread_between_tabs_and_digest(tmp_path):
    tid = "aa000001"
    g = FakeGmail({tid: make_thread(tid, "Real thing")})
    client, sec, store = make_client(tmp_path, gmail=g)
    seed(store, tid, "Real thing", category="newsletter_noise", action_type="none")
    assert "Real thing" in client.get("/noise").text and "Real thing" not in client.get("/").text
    client.post(f"/thread/{tid}/correct", data={**csrf(sec), "category": "needs_you"})
    assert "Real thing" not in client.get("/noise").text
    assert "Real thing" in client.get("/").text                                   # now an open item
    assert "agent said newsletter_noise" in client.get(f"/thread/{tid}").text
    client.post(f"/thread/{tid}/correct", data={**csrf(sec), "category": "job_alert"})
    assert "Real thing" in client.get("/job-alerts").text and "Real thing" not in client.get("/").text
    assert task_of(store, tid)["closed_reason"] == "recategorized"


def test_correction_without_email_text_is_refused_and_changes_nothing(tmp_path):
    tid = "aa000001"
    private = tmp_path / "p.csv"
    client, sec, store = make_client(tmp_path, gmail=FakeGmail(error="gmail down"), eval_csv=private)
    seed(store, tid, "S", category="fyi", action_type="none")
    r = client.post(f"/thread/{tid}/correct", data={**csrf(sec), "category": "needs_you"})
    assert "n=eval_failed" in r.headers["location"]
    assert not private.exists() and store.get_fact(f"email:thread:{tid}:category_override") is None


def test_correction_rejects_unknown_category(tmp_path):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "S")
    assert client.post("/thread/aa000001/correct", data={**csrf(sec), "category": "spam!"}).status_code == 400


def test_upsert_correction_refuses_example_file(tmp_path):
    with pytest.raises(ValueError):
        upsert_correction(tmp_path / "labeled_emails.example.csv", thread_id="1", sender="s", subject="s",
                          body="b", label="fyi", predicted_label="fyi")


def test_private_eval_file_is_gitignored_and_example_is_not():
    ignore = (ROOT / ".gitignore").read_text("utf-8").splitlines()
    assert "eval/labeled_emails.csv" in ignore
    assert not any(line.strip() in ("eval/*.csv", "*.csv", "eval/labeled_emails.example.csv") for line in ignore)
    import agentco.config as cfg
    assert cfg.EVAL_PRIVATE_CSV.name == "labeled_emails.csv"


# ---- tabs --------------------------------------------------------------------------------------
def test_tabs_list_sender_subject_summary_and_category(tmp_path):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "Jobs digest", "Jobs <j@x.com>", category="job_alert", action_type="none", summary="12 internships")
    seed(store, "aa000002", "Promo", "Shop <s@x.com>", category="newsletter_noise", action_type="none", summary="Sale")
    seed(store, "aa000003", "FYI receipt", "Pay <p@x.com>", category="fyi", action_type="none", summary="Receipt")
    jobs = client.get("/job-alerts").text
    assert "Jobs digest" in jobs and "Jobs &lt;j@x.com&gt;" in jobs and "12 internships" in jobs and "job_alert" in jobs
    assert "Promo" not in jobs
    noise = client.get("/noise").text
    assert "Promo" in noise and "Sale" in noise and "FYI receipt" not in noise
    assert "FYI receipt" in client.get("/noise?cat=fyi").text
    for label in ("Needs you", "Drafts", "Job alerts", "Noise", "Closed", "Audit"):
        assert label in noise


def test_drafts_tab_shows_threads_with_drafts_and_state(tmp_path):
    g = FakeGmail()
    client, sec, store = make_client(tmp_path, gmail=g)
    seed(store, "aa000001", "Has draft", action_type="reply")
    seed(store, "aa000002", "No draft", action_type="reply")
    seed_draft(store, g, "aa000001")
    page = client.get("/drafts").text
    assert "Has draft" in page and "No draft" not in page and 'class="status st-draft">Draft<' in page


def test_every_tab_renders_html_payloads_inert(tmp_path):
    g = FakeGmail({"aa000001": make_thread("aa000001", INJECT, INJECT, INJECT)})
    client, sec, store = make_client(tmp_path, gmail=g)
    for i, cat in enumerate(["needs_you", "job_alert", "newsletter_noise", "fyi", "waiting_on_others"], start=1):
        seed(store, f"aa00000{i}", INJECT, INJECT, category=cat, action_type="reply" if cat == "needs_you" else "none",
             summary=INJECT, label=INJECT, item_type=INJECT, deadline=FUTURE)
    seed_draft(store, g, "aa000001", to=INJECT, subject=INJECT, body=INJECT)
    tid = task_of(store, "aa000001")["id"]
    client.post(f"/task/{tid}/snooze", data={**csrf(sec), "preset": "1w"})
    seed(store, "aa000009", INJECT, INJECT, category="needs_you", summary=INJECT)
    client.post(f"/task/{task_of(store, 'aa000009')['id']}/done", data=csrf(sec))
    store.audit("email", "t", {"x": INJECT}, INJECT)
    pages = ["/", "/?expand=1", "/drafts", "/job-alerts", "/noise", "/noise?cat=fyi", "/noise?cat=waiting_on_others",
             "/closed", "/audit", "/thread/aa000001", "/thread/aa000002"]
    for path in pages:
        resp = client.get(path)
        html = resp.text
        assert resp.status_code == 200, path
        assert "<script>alert" not in html and "<img src=x" not in html and "<svg onload" not in html, path
        assert "<b>bold</b>" not in html, path
        assert re.findall(r"<script(?![^>]*src=)", html) == [], path          # no inline script anywhere
        assert "script-src 'self'" in resp.headers["content-security-policy"], path
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in client.get("/job-alerts").text
    assert 'value="&lt;script&gt;' in client.get("/thread/aa000001").text       # even inside input attributes
    assert "&lt;script&gt;alert(1)" in client.get("/thread/aa000001").text      # ...and textarea content


# ---- vendored htmx --------------------------------------------------------------------------------
def test_vendored_htmx_matches_recorded_hash_and_is_documented():
    static = ROOT / "agentco" / "ui" / "static"
    digest = hashlib.sha256((static / "htmx.min.js").read_bytes()).hexdigest()
    meta = (static / "htmx.VERSION.txt").read_text("utf-8")
    assert digest in meta and "2.0.11" in meta
    readme = (ROOT / "docs" / "DETAILS.md").read_text("utf-8")
    assert digest in readme and "2.0.11" in readme                              # recorded in the README


def test_htmx_is_served_locally_behind_the_session(tmp_path):
    client, _, _ = make_client(tmp_path)
    r = client.get("/static/htmx.min.js")
    assert r.status_code == 200 and "javascript" in r.headers["content-type"]
    page = client.get("/").text
    assert 'src="/static/htmx.min.js"' in page and "unpkg" not in page and "cdn" not in page.lower()
    assert '"allowEval": false' in page and '"selfRequestsOnly": true' in page
    anon, _, _ = make_client(tmp_path / "anon", login=False)
    assert anon.get("/static/htmx.min.js").status_code == 403
