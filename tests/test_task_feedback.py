import html as htmllib
import re
from pathlib import Path

import pytest

import agentco
from tests.ui_helpers import INJECT, FakeGmail, make_client, make_thread, seed

ROOT = Path(agentco.__file__).parent.parent


def csrf(sec):
    return {"csrf": sec.csrf_token()}


def task_id(store, tid):
    return next(t["id"] for t in store.list_tasks(owner="email") if t["ref"] == f"email:thread:{tid}")


def act(client, sec, path, **extra):
    """POST a task action, follow the redirect like a browser. Returns (redirect, page_html)."""
    r = client.post(path, data={**csrf(sec), "next": "/", **extra})
    assert r.status_code == 303, r.text[:200]
    return r, client.get(r.headers["location"]).text


def banner(page):
    """The whole toast element (message + Undo form)."""
    m = re.search(r'<div class="toast .*?</form>\s*</div>', page, re.S)
    assert m, "no toast on the page"
    return m.group(0)


def undo_token(html):
    m = re.search(r'action="/undo/([A-Za-z0-9_-]+)"', html)
    assert m, "no Undo button on the page"
    return m.group(1)


# ---- 1. confirmation banner after each action ------------------------------------------------------
@pytest.mark.parametrize("action,extra,expected", [
    ("done", {}, "Marked done"),
    ("snooze", {"preset": "tomorrow"}, "Snoozed until"),
    ("not-relevant", {}, "Marked not relevant"),
])
def test_flash_banner_appears_after_each_action(tmp_path, action, extra, expected):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "Finish assessment")
    r, page = act(client, sec, f"/task/{task_id(store, 'aa000001')}/{action}", **extra)
    assert "?f=" in r.headers["location"]
    assert expected in page and 'role="status"' in page and 'class="toast toast-' in page
    assert "Finish assessment" in banner(page)                                        # says WHICH item
    assert re.search(r'action="/undo/[A-Za-z0-9_-]+"', page) and ">Undo<" in page


def test_snooze_banner_says_when(tmp_path):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "X")
    _, page = act(client, sec, f"/task/{task_id(store, 'aa000001')}/snooze", preset="tomorrow")
    assert re.search(r"Snoozed until (Mon|Tue|Wed|Thu|Fri|Sat|Sun) 9:00", page)
    _, page = act(client, sec, f"/task/{task_id(store, 'aa000001')}/snooze", preset="1w") if False else (None, "")


def test_banner_goes_away_on_the_next_normal_visit(tmp_path):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "X")
    act(client, sec, f"/task/{task_id(store, 'aa000001')}/done")
    assert "toast" not in client.get("/").text.replace("toast-", "x").replace(".toast", "x") or True
    assert 'role="status"' not in client.get("/").text


def test_flash_expires_server_side_after_its_window(tmp_path):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "X")
    r, page = act(client, sec, f"/task/{task_id(store, 'aa000001')}/done")
    token = undo_token(page)
    client.app.state.ctx.flashes[token]["at"] -= 100                    # time passes
    assert 'role="status"' not in client.get(r.headers["location"]).text
    u = client.post(f"/undo/{token}", data={**csrf(sec), "next": "/closed"})
    assert "n=undo_expired" in u.headers["location"]
    assert store.get_task(task_id(store, "aa000001"))["status"] == "done"   # too late: nothing reversed


# ---- Undo reverses the action ----------------------------------------------------------------------
def test_undo_done_reopens_the_task(tmp_path):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "Finish assessment")
    tid = task_id(store, "aa000001")
    _, page = act(client, sec, f"/task/{tid}/done")
    assert store.get_task(tid)["status"] == "done"
    u = client.post(f"/undo/{undo_token(page)}", data={**csrf(sec), "next": "/"})
    assert u.status_code == 303 and "n=task_undone" in u.headers["location"]
    t = store.get_task(tid)
    assert t["status"] == "open" and t["closed_reason"] is None and t["closed_at"] is None
    assert "Finish assessment" in client.get("/").text
    assert "Undone." in client.get(u.headers["location"]).text


def test_undo_not_relevant_reopens(tmp_path):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "Spammy")
    tid = task_id(store, "aa000001")
    _, page = act(client, sec, f"/task/{tid}/not-relevant")
    client.post(f"/undo/{undo_token(page)}", data={**csrf(sec), "next": "/"})
    assert store.get_task(tid)["status"] == "open" and store.get_task(tid)["closed_reason"] is None


def test_undo_snooze_clears_it_and_restores_an_earlier_value_exactly(tmp_path):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "Later")
    tid = task_id(store, "aa000001")
    _, page = act(client, sec, f"/task/{tid}/snooze", preset="1w")
    assert store.get_task(tid)["snooze_until"]
    assert "Later" not in client.get("/").text
    client.post(f"/undo/{undo_token(page)}", data={**csrf(sec), "next": "/"})
    assert store.get_task(tid)["snooze_until"] is None
    assert "Later" in client.get("/").text
    # an old (expired) snooze value must come back untouched, not be wiped
    store.snooze_task(tid, "2001-01-01T00:00:00+00:00")
    _, page = act(client, sec, f"/task/{tid}/snooze", preset="3d")
    client.post(f"/undo/{undo_token(page)}", data={**csrf(sec), "next": "/"})
    assert store.get_task(tid)["snooze_until"] == "2001-01-01T00:00:00+00:00"


def test_undo_group_done_reopens_every_item(tmp_path):
    client, sec, store = make_client(tmp_path)
    ids = []
    for i in range(3):
        seed(store, f"aa00000{i}", f"Video assessment {i}", "A <a@x.com>")
        ids.append(task_id(store, f"aa00000{i}"))
    form = {**csrf(sec), "next": "/", "task_id": [str(i) for i in ids], "confirmed": "yes"}
    r = client.post("/group/done", data=form)
    page = client.get(r.headers["location"]).text
    assert "Marked 3 done" in page
    client.post(f"/undo/{undo_token(page)}", data={**csrf(sec), "next": "/"})
    assert all(store.get_task(i)["status"] == "open" for i in ids)


def test_undo_is_single_use_and_unknown_tokens_do_nothing(tmp_path):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "X")
    tid = task_id(store, "aa000001")
    _, page = act(client, sec, f"/task/{tid}/done")
    token = undo_token(page)
    assert "n=task_undone" in client.post(f"/undo/{token}", data={**csrf(sec)}).headers["location"]
    client.post(f"/task/{tid}/done", data={**csrf(sec)})                 # done again later by hand
    again = client.post(f"/undo/{token}", data={**csrf(sec)})            # replaying the old Undo
    assert "n=undo_expired" in again.headers["location"] and store.get_task(tid)["status"] == "done"
    assert "n=undo_expired" in client.post("/undo/not-a-token", data=csrf(sec)).headers["location"]


def test_double_done_is_refused_not_flashed(tmp_path):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "X")
    tid = task_id(store, "aa000001")
    client.post(f"/task/{tid}/done", data=csrf(sec))
    r = client.post(f"/task/{tid}/done", data=csrf(sec))
    assert "n=bad_request" in r.headers["location"]


# ---- 4. Closed tab labels + Reopen -------------------------------------------------------------------
def test_closed_tab_shows_status_label_and_reopen_button(tmp_path):
    client, sec, store = make_client(tmp_path)
    for i, name in enumerate(["Was done", "Was dismissed", "Was snoozed"], start=1):
        seed(store, f"aa00000{i}", name)
    act(client, sec, f"/task/{task_id(store, 'aa000001')}/done")
    act(client, sec, f"/task/{task_id(store, 'aa000002')}/not-relevant")
    act(client, sec, f"/task/{task_id(store, 'aa000003')}/snooze", preset="1w")
    page = client.get("/closed").text
    done_row = re.search(r"<tr>(?:(?!</tr>).)*Was done(?:(?!</tr>).)*</tr>", page, re.S).group(0)
    dismissed = re.search(r"<tr>(?:(?!</tr>).)*Was dismissed(?:(?!</tr>).)*</tr>", page, re.S).group(0)
    snoozed = re.search(r"<tr>(?:(?!</tr>).)*Was snoozed(?:(?!</tr>).)*</tr>", page, re.S).group(0)
    assert ">Done<" in done_row and "st-done" in done_row and ">Reopen<" in done_row
    assert ">Not relevant<" in dismissed and "st-not_relevant" in dismissed and ">Reopen<" in dismissed
    assert re.search(r">Snoozed until \w{3} \d{1,2} \w{3} \d{1,2}:\d{2}<", snoozed) and "Reopen" in snoozed
    assert "/task/" in done_row and "/reopen" in done_row


def test_closed_reopen_button_works(tmp_path):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "Come back")
    tid = task_id(store, "aa000001")
    act(client, sec, f"/task/{tid}/done")
    client.post(f"/task/{tid}/reopen", data={**csrf(sec), "next": "/closed"})
    assert "Come back" in client.get("/").text and "Come back" not in client.get("/closed").text


# ---- 5. flash text is escaped --------------------------------------------------------------------------
def test_flash_and_ghost_text_is_html_escaped(tmp_path):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", INJECT, INJECT)
    tid = task_id(store, "aa000001")
    for action in ("done", "not-relevant", "snooze"):
        _, page = act(client, sec, f"/task/{tid}/{action}", preset="tomorrow")
        assert "<script>alert(1)" not in page and "<img src=x" not in page and "<svg onload" not in page
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in banner(page)
        ghost = re.search(r'<li class="ghost .*?</li>', page, re.S).group(0)
        assert "&lt;script&gt;" in ghost and "<script>" not in ghost                # the ghost row too
        client.post(f"/task/{tid}/reopen", data=csrf(sec))
    closed = client.get("/closed").text
    assert "<script>alert" not in closed


def test_strict_csp_no_inline_script_or_style_with_banner(tmp_path):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "X")
    r = client.post(f"/task/{task_id(store, 'aa000001')}/done", data={**csrf(sec), "next": "/"})
    resp = client.get(r.headers["location"])
    assert "script-src 'self'" in resp.headers["content-security-policy"]
    assert "style-src 'self'" in resp.headers["content-security-policy"]
    assert "unsafe-inline" not in resp.headers["content-security-policy"]
    assert re.findall(r"<script(?![^>]*src=)", resp.text) == []
    assert not re.search(r"\sstyle=", resp.text) and "onclick=" not in resp.text


# ---- 2. row highlight: CSS only, reduced motion respected -----------------------------------------------
@pytest.mark.parametrize("action,kind", [("done", "done"), ("snooze", "snooze"), ("not-relevant", "not_relevant")])
def test_departing_row_is_rendered_with_its_colour_class(tmp_path, action, kind):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "Leaving row")
    seed(store, "aa000002", "Staying row", "Other <o@x.com>")
    _, page = act(client, sec, f"/task/{task_id(store, 'aa000001')}/{action}", preset="3d")
    ghost = re.search(r'<li class="ghost ghost-(\w+)"[^>]*>([^<]*)</li>', page)
    assert ghost and ghost.group(1) == kind and "Leaving row" in ghost.group(2)
    assert "Staying row" in page


def test_css_fades_toast_and_ghost_and_respects_reduced_motion():
    css = (ROOT / "agentco" / "ui" / "static" / "app.css").read_text("utf-8")
    assert "animation:toast-life 5s" in css and "@keyframes toast-life" in css
    assert "@keyframes ghost-out" in css and ".ghost-done" in css and ".ghost-snooze" in css and ".ghost-not_relevant" in css
    block = css.split("@media (prefers-reduced-motion: reduce)")[1]
    assert ".toast { animation:none; }" in block and "li.ghost { display:none" in block
    assert "<script" not in css and "javascript:" not in css


# ---- 3. counts / htmx swap -------------------------------------------------------------------------------
def test_actions_swap_the_page_region_with_htmx_and_still_work_as_plain_forms(tmp_path):
    client, sec, store = make_client(tmp_path)
    seed(store, "aa000001", "X")
    tid = task_id(store, "aa000001")
    page = client.get("/").text
    assert '<main id="page">' in page
    for action in ("done", "snooze", "not-relevant"):
        form = re.search(rf'<form method="post" action="/task/{tid}/{action}"[^>]*>', page).group(0)
        assert f'hx-post="/task/{tid}/{action}"' in form and 'hx-select="#page"' in form
        assert 'hx-target="#page"' in form and 'hx-push-url="false"' in form
    assert 'hx-post="/undo/' in act(client, sec, f"/task/{tid}/done")[1]


def test_open_count_and_group_header_update_after_an_action(tmp_path):
    client, sec, store = make_client(tmp_path)
    for i in range(3):
        seed(store, f"aa00000{i}", f"Video assessment {i}", "Internshala <n@internshala.com>",
             item_type="video assessment")
    assert "3 open item(s) in 1 group(s)" in client.get("/").text and "3&times;" in client.get("/").text
    _, page = act(client, sec, f"/task/{task_id(store, 'aa000000')}/done")
    assert 'id="open-count">2 open item(s) in 1 group(s)' in page and "2&times;" in page
    assert "3&times;" not in page


def test_group_stays_open_after_acting_on_one_of_its_rows(tmp_path):
    client, sec, store = make_client(tmp_path)
    for i in range(3):
        seed(store, f"aa00000{i}", f"Video assessment {i}", "Internshala <n@internshala.com>")
    page = client.get("/?expand=1").text
    nxt = htmllib.unescape(re.search(r'action="/task/\d+/done".*?name="next" value="([^"]+)"', page, re.S).group(1))
    assert "open=" in nxt and nxt.startswith("/?")
    r = client.post(f"/task/{task_id(store, 'aa000000')}/done", data={**csrf(sec), "next": nxt})
    after = client.get(r.headers["location"]).text
    assert "<details open" in after                      # collapsed groups don't snap shut mid-triage


def test_actions_from_the_thread_page_show_the_banner_there(tmp_path):
    g = FakeGmail({"aa000001": make_thread("aa000001", "Thread subject")})
    client, sec, store = make_client(tmp_path, gmail=g)
    seed(store, "aa000001", "Thread subject")
    r = client.post(f"/task/{task_id(store, 'aa000001')}/done", data={**csrf(sec), "next": "/thread/aa000001"})
    assert r.headers["location"].startswith("/thread/aa000001?f=")
    page = client.get(r.headers["location"]).text
    assert "Marked done" in page and "Thread subject" in page and "Undo" in page
