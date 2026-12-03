"""The UI sending switch: memory-only state with an expiry, a two-step confirmation, live checks in the sender,
cancel-on-OFF/expiry, environment precedence, audit, isolation. Fake Gmail and a fake clock: nothing is sent."""
import ast
import re
import time
from pathlib import Path

import pytest

import agentco
from agentco import approvals, sendcontrol
from agentco.drafts import DraftSnapshot
from agentco.memory import Memory
from agentco.sender import Limits, Sender
from agentco.sendcontrol import SendLocked, SendSwitch
from tests.ui_helpers import FakeGmail, make_client, make_thread, seed, seed_draft

PKG = Path(agentco.__file__).parent
TID = "aa000001"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


@pytest.fixture(autouse=True)
def env_unset(monkeypatch):
    monkeypatch.delenv("AGENTCO_ENABLE_SEND", raising=False)


def csrf(sec):
    return {"csrf": sec.csrf_token()}


def switch(clock=None):
    return SendSwitch(clock=clock or Clock(), auto_timer=False)


def env(tmp_path, sw=None, delay=300, **kw):
    g = FakeGmail({TID: make_thread(TID, "Quote?", "Please send the quote", "Bob <bob@x.com>")})
    sw = sw or switch()
    client, sec, store = make_client(tmp_path, gmail=g, switch=sw, send_delay=delay, **kw)
    seed(store, TID, "Quote?", action_type="reply")
    seed_draft(store, g, TID, to="bob@x.com", body="Sure, here it is.")
    return client, sec, store, g, sw


def turn_on(client, sec, duration="30"):
    page = client.post("/send/enable", data=csrf(sec))
    nonce = re.search(r'name="nonce" value="([^"]+)"', page.text).group(1)
    return client.post("/send/enable", data={**csrf(sec), "duration": duration, "confirm": "yes", "nonce": nonce})


def shown_hash(client):
    return re.search(r'name="shown_hash" value="([0-9a-f]{64})"', client.get(f"/thread/{TID}/review").text).group(1)


def approve(client, sec):
    return client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": shown_hash(client)})


def latest(store):
    return approvals.latest_for_thread(store, TID)


def make_due(store, aid):
    store.conn.execute("UPDATE approvals SET execute_at='2000-01-01T00:00:00+00:00' WHERE id=?", (aid,))
    store.conn.commit()


def audit_tools(store):
    return [(a["tool"], a["output_summary"]) for a in store.list_audit(200) if a["tool"].startswith("sending.")]


# ---- starts OFF, state is never stored ------------------------------------------------------------------------------------------
def test_every_launch_starts_with_sending_off_whatever_happened_before(tmp_path):
    client, sec, store, g, sw = env(tmp_path)
    assert turn_on(client, sec, "app").status_code == 303 and sw.enabled()
    assert "Sending: ON until you close the app" in client.get("/replies").text
    sw2 = switch()                                                      # a new launch on the SAME database
    client2, sec2, store2 = make_client(tmp_path, gmail=g, switch=sw2)
    assert sw2.enabled() is False and SendSwitch().enabled() is False
    page = client2.get("/replies").text
    assert "Sending: OFF (dry run)" in page and "Turn sending ON" in page and "send-on" not in page
    resets = [a for a in store2.list_audit(50) if a["tool"] == "sending.reset_at_start"]
    assert len(resets) == 2 and "OFF" in resets[0]["output_summary"]       # one row per launch


def test_the_state_is_never_written_to_the_database_or_a_file(tmp_path):
    client, sec, store, g, sw = env(tmp_path)
    before = sorted(p.name for p in tmp_path.rglob("*") if p.is_file())
    turn_on(client, sec, "app")
    assert sorted(p.name for p in tmp_path.rglob("*") if p.is_file()) == before          # no file created
    assert store.conn.execute("SELECT count(*) FROM facts WHERE lower(key) LIKE '%send%'").fetchone()[0] == 0
    dump = " ".join(str(tuple(r)) for t in ("facts", "tasks", "decisions", "approvals")
                    for r in store.conn.execute(f"SELECT * FROM {t}"))
    assert "enabled" not in dump.lower()
    src = (PKG / "sendcontrol.py").read_text("utf-8")
    assert "sqlite3" not in src and "open(" not in src and "write_text" not in src and "Memory" not in src


# ---- the confirmation step -----------------------------------------------------------------------------------------------------
def test_a_direct_post_without_the_confirmation_fields_never_turns_sending_on(tmp_path):
    client, sec, store, g, sw = env(tmp_path)
    r = client.post("/send/enable", data=csrf(sec))
    assert r.status_code == 200 and "Turn sending ON?" in r.text and "will really be sent" in r.text
    assert not sw.enabled()
    for fields in ({"duration": "30", "confirm": "yes"},                                  # no nonce
                   {"duration": "30", "confirm": "yes", "nonce": "forged"},                # wrong nonce
                   {"duration": "30", "nonce": "x"}, {"confirm": "yes", "nonce": "x"}):    # missing fields
        assert client.post("/send/enable", data={**csrf(sec), **fields}).status_code in (200, 400)
        assert not sw.enabled(), fields


def test_the_confirm_page_offers_the_four_durations_with_30_minutes_as_default(tmp_path):
    client, sec, store, g, sw = env(tmp_path)
    page = client.post("/send/enable", data=csrf(sec)).text
    for label in ("15 minutes", "30 minutes", "1 hour", "until I close the app"):
        assert label in page
    assert re.search(r'value="30"\s+checked', page) and 'name="confirm"' in page and "required" in page
    assert "memory only" in page


@pytest.mark.parametrize("duration,seconds", [("15", 900), ("30", 1800), ("60", 3600), ("app", None)])
def test_each_duration(tmp_path, duration, seconds):
    client, sec, store, g, sw = env(tmp_path)
    assert turn_on(client, sec, duration).status_code == 303
    st = sw.status()
    assert st["enabled"] and st["remaining"] == seconds and st["until_close"] is (seconds is None)


def test_the_confirmation_token_is_single_use_and_a_bad_duration_changes_nothing(tmp_path):
    client, sec, store, g, sw = env(tmp_path)
    page = client.post("/send/enable", data=csrf(sec)).text
    nonce = re.search(r'name="nonce" value="([^"]+)"', page).group(1)
    r = client.post("/send/enable", data={**csrf(sec), "duration": "999", "confirm": "yes", "nonce": nonce})
    assert r.status_code == 400 and not sw.enabled()
    r = client.post("/send/enable", data={**csrf(sec), "duration": "30", "confirm": "yes", "nonce": nonce})   # that token is spent
    assert r.status_code == 200 and not sw.enabled()
    assert turn_on(client, sec).status_code == 303 and sw.enabled()
    client.post("/send/disable", data=csrf(sec))
    nonce2 = re.search(r'name="nonce" value="([^"]+)"', client.post("/send/enable", data=csrf(sec)).text).group(1)
    client.post("/send/enable", data={**csrf(sec), "duration": "15", "confirm": "yes", "nonce": nonce2})
    again = client.post("/send/enable", data={**csrf(sec), "duration": "15", "confirm": "yes", "nonce": nonce2})  # replay
    assert again.status_code == 200


def test_session_csrf_and_origin_are_required_like_every_other_post(tmp_path):
    client, sec, store, g, sw = env(tmp_path)
    anon, asec, _ = make_client(tmp_path / "anon", login=False)
    for path in ("/send/enable", "/send/disable"):
        assert anon.post(path, data=csrf(asec)).status_code == 403                        # no session cookie
        assert client.post(path).status_code == 403                                       # no CSRF token
        assert client.post(path, data={"csrf": "nope"}).status_code == 403
        assert client.post(path, data=csrf(sec), headers={"origin": "http://evil.com"}).status_code == 403
        assert client.post(path, data=csrf(sec), headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert client.get("/send/enable").status_code in (404, 405)                           # state changes are POST only
    assert not sw.enabled()


# ---- the chip -------------------------------------------------------------------------------------------------------------------
def test_chip_shows_the_live_countdown_and_the_disable_button(tmp_path):
    clk = Clock()
    client, sec, store, g, sw = env(tmp_path, switch(clk))
    off = client.get("/replies").text
    assert "Sending: OFF (dry run)" in off and 'action="/send/enable"' in off and "Disable sending now" not in off
    turn_on(client, sec, "30")
    on = client.get("/replies").text
    assert 'class="send-chip send-on"' in on and "Sending: ON, 30 min left" in on and "Disable sending now" in on
    assert 'data-seconds-left="1800"' in on and "Turn sending ON" not in on
    clk.advance(6 * 60)
    assert "Sending: ON, 24 min left" in client.get("/replies").text                      # the example in the request
    clk.advance(24 * 60 - 45)
    assert "Sending: ON, 45s left" in client.get("/replies").text


def test_chip_when_it_stays_on_until_the_app_closes(tmp_path):
    client, sec, store, g, sw = env(tmp_path)
    turn_on(client, sec, "app")
    page = client.get("/replies").text
    assert "Sending: ON until you close the app" in page and "data-seconds-left" not in page


# ---- expiry ----------------------------------------------------------------------------------------------------------------------
def test_expiry_switches_off_and_cancels_a_pending_send_without_executing_it(tmp_path):
    clk = Clock()
    client, sec, store, g, sw = env(tmp_path, switch(clk))
    turn_on(client, sec, "15")
    assert approve(client, sec).status_code == 303
    a = latest(store)
    assert a["status"] == "pending" and '"live": true' in a["payload_json"].lower()
    assert client.app.state.ctx.pending._timers                                            # its countdown timer is armed
    clk.advance(15 * 60 + 1)
    assert sw.check_expiry() is True and sw.enabled() is False
    a = latest(store)
    assert a["status"] == "cancelled" and "time ran out" in a["error"]
    assert client.app.state.ctx.pending._timers == {}                                       # the timer was cancelled too
    assert g.send_calls == [] and g.api_calls == [] or all(c[0] != "drafts.send" for c in g.api_calls)
    page = client.get("/replies").text
    assert "Sending: OFF (dry run)" in page and "Turn sending ON" in page


def test_expiry_is_noticed_on_the_next_request_even_without_the_timer(tmp_path):
    clk = Clock()
    client, sec, store, g, sw = env(tmp_path, switch(clk))
    turn_on(client, sec, "15")
    approve(client, sec)
    clk.advance(901)
    client.get("/replies")                                                                   # rendering the header looks at the live state
    assert latest(store)["status"] == "cancelled"
    assert [t for t, _ in audit_tools(store)].count("sending.expired") == 1                 # exactly once


def test_expiry_while_nothing_is_pending_still_writes_the_audit_entry(tmp_path):
    clk = Clock()
    client, sec, store, g, sw = env(tmp_path, switch(clk))
    turn_on(client, sec, "15")
    clk.advance(901)
    assert sw.enabled() is False
    expired = [s for t, s in audit_tools(store) if t == "sending.expired"]
    assert len(expired) == 1 and "15 minutes" in expired[0] and "0 pending" in expired[0]


def test_real_timer_is_a_daemon_that_disable_cancels():
    sw = SendSwitch(auto_timer=True)
    sw.enable("15")
    t = sw._timer
    assert t is not None and t.daemon is True
    sw.disable()
    t.join(2)
    assert sw._timer is None and not t.is_alive()


# ---- OFF during the countdown --------------------------------------------------------------------------------------------------
def test_disable_during_the_countdown_cancels_the_send_and_is_audited(tmp_path):
    client, sec, store, g, sw = env(tmp_path)
    turn_on(client, sec, "30")
    approve(client, sec)
    aid = latest(store)["id"]
    r = client.post("/send/disable", data=csrf(sec))
    assert r.status_code == 303 and "n=sending_disabled" in r.headers["location"] and not sw.enabled()
    a = approvals.get(store, aid)
    assert a["status"] == "cancelled" and "sending disabled by user" in a["error"]
    assert client.app.state.ctx.pending._timers == {} and g.send_calls == []
    tools = audit_tools(store)
    assert any(t == "sending.disabled" and "1 pending send(s) cancelled" in s for t, s in tools)


def test_turning_it_on_again_after_disable_works_and_disable_wins_over_the_env_var(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCO_ENABLE_SEND", "1")
    client, sec, store, g, sw = env(tmp_path)
    assert sw.enabled() is True and "Sending: ON (set by configuration)" in client.get("/replies").text
    client.post("/send/disable", data=csrf(sec))
    assert sw.enabled() is False                                                              # the env var is overridden...
    assert "Sending: OFF (dry run)" in client.get("/replies").text
    assert SendSwitch().enabled() is True                                                     # ...until the process restarts
    assert turn_on(client, sec, "15").status_code == 303 and sw.enabled() is True             # an explicit, confirmed ON still works


# ---- the sender looks at the LIVE state ------------------------------------------------------------------------------------------
def direct(tmp_path, sw, live=True):
    g = FakeGmail({TID: make_thread(TID, "Quote?", "Please send the quote", "Bob <bob@x.com>")})
    db = tmp_path / "s.db"
    store = Memory(db)
    seed(store, TID, "Quote?", action_type="reply")
    d = seed_draft(store, g, TID, to="bob@x.com", body="Sure.")
    snap = DraftSnapshot.from_gmail(g.get_draft("d1"))
    meta = {"to": "bob@x.com", "cc": "", "bcc": "", "subject": d["subject"], "attachments": []}
    if live is not None:
        meta["live"] = live
    aid = approvals.create_pending(store, thread_id=TID, draft_id="d1", content_hash=snap.content_hash, meta=meta, delay_seconds=0)
    return g, store, Sender(db, g, sw, Limits()), aid


def test_sender_cancels_when_sending_went_off_before_the_countdown_ended(tmp_path):
    sw = switch()
    sw.enable("30")
    g, store, sender, aid = direct(tmp_path, sw)
    sw.disable()                                                                               # no listener here: the sender must notice by itself
    assert sender.execute(aid) == "cancelled"
    a = approvals.get(store, aid)
    assert a["status"] == "cancelled" and "switched off before the countdown ended" in a["error"] and g.send_calls == []


def test_a_send_never_goes_out_after_expiry(tmp_path):
    clk = Clock()
    sw = switch(clk)
    sw.enable("15")
    g, store, sender, aid = direct(tmp_path, sw)
    clk.advance(15 * 60 + 1)
    assert sender.execute(aid) == "cancelled" and g.send_calls == []


def test_expiry_during_the_preflight_is_caught_right_before_drafts_send(tmp_path):
    clk = Clock()
    sw = switch(clk)
    sw.enable("15")
    g, store, sender, aid = direct(tmp_path, sw)
    clk.advance(15 * 60 - 1)                                                                   # still ON when the countdown ends...
    real = g.get_draft

    def slow_get(draft_id):
        clk.advance(5)                                                                          # ...but the Gmail round trip crosses the expiry
        return real(draft_id)
    g.get_draft = slow_get
    assert sender.execute(aid) == "cancelled" and g.send_calls == []
    assert "before it was sent" in approvals.get(store, aid)["error"]


def test_with_sending_on_the_whole_pipeline_still_sends_exactly_once(tmp_path):
    sw = switch()
    sw.enable("30")
    g, store, sender, aid = direct(tmp_path, sw)
    assert sender.execute(aid) == "sent" and len(g.send_calls) == 1
    assert sender.execute(aid) is None and len(g.send_calls) == 1


def test_the_existing_safeguards_still_apply_when_sending_is_on_from_the_ui(tmp_path):
    sw = switch()
    sw.enable("30")
    g, store, sender, aid = direct(tmp_path, sw)
    g.drafts["d1"]["body"] = "Changed after approval"                                         # hash check
    assert sender.execute(aid) == "blocked" and "hash mismatch" in approvals.get(store, aid)["error"] and g.send_calls == []


# ---- a dry run stays a dry run ---------------------------------------------------------------------------------------------------------
def test_an_approval_made_while_sending_was_off_is_never_upgraded_to_a_real_send(tmp_path):
    client, sec, store, g, sw = env(tmp_path)
    approve(client, sec)
    a = latest(store)
    assert a["status"] == "pending" and '"live": false' in a["payload_json"].lower()
    turn_on(client, sec, "30")                                                                  # ON during the countdown
    make_due(store, a["id"])
    assert client.app.state.ctx.sender.execute(a["id"]) == "dryrun"
    a = approvals.get(store, a["id"])
    assert a["status"] == "dryrun" and "approved while sending was OFF" in a["error"] and g.send_calls == []


def test_dry_run_message_and_approve_again_flow(tmp_path):
    client, sec, store, g, sw = env(tmp_path, delay=0)
    approve(client, sec)                                                                         # sending OFF: dry run
    for _ in range(60):
        if latest(store)["status"] == "dryrun":
            break
        time.sleep(0.1)
    assert latest(store)["status"] == "dryrun"
    msg = "Dry run: sending was OFF when you approved. Approve again to send for real"
    assert msg not in client.get("/replies").text and msg not in client.get(f"/thread/{TID}").text   # sending is still OFF
    turn_on(client, sec, "30")
    card, thread = client.get("/replies").text, client.get(f"/thread/{TID}").text
    for page in (card, thread):
        assert msg in page and f'href="/thread/{TID}/review"' in page and ">Approve again<" in page
    review = client.get(f"/thread/{TID}/review")                                                 # one click: the normal review screen
    assert review.status_code == 200 and "Sending is ON" in review.text and "Approve &amp; send in 0s" in review.text
    h = re.search(r'name="shown_hash" value="([0-9a-f]{64})"', review.text).group(1)
    g.drafts["d1"]["body"] = "Edited in Gmail meanwhile"                                          # a new hash check applies
    stale = client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": h})
    assert "n=draft_changed" in stale.headers["location"] and g.send_calls == []
    assert approve(client, sec).status_code == 303                                               # approve again: new approval, new countdown
    for _ in range(60):
        if latest(store)["status"] == "sent":
            break
        time.sleep(0.1)
    a = latest(store)
    assert a["status"] == "sent" and len(g.send_calls) == 1 and '"live": true' in a["payload_json"].lower()
    assert len(approvals.history_for_thread(store, TID)) == 2


def test_the_dry_run_message_also_appears_on_a_composed_email(tmp_path):
    from tests.test_compose import compose_env
    from tests.test_compose import generate
    sw = switch()
    client, sec, store, g, calls = compose_env(tmp_path, switch=sw, send_delay=0)
    r = generate(client, sec)
    tid = r.headers["location"].rsplit("/", 1)[1]
    h = re.search(r'name="shown_hash" value="([0-9a-f]{64})"', client.get(f"/thread/{tid}/review").text).group(1)
    client.post(f"/thread/{tid}/approve", data={**csrf(sec), "shown_hash": h, "typed": ["dana@clientco.com"]})
    for _ in range(60):
        if approvals.latest_for_thread(store, tid)["status"] == "dryrun":
            break
        time.sleep(0.1)
    sw.enable("30")
    page = client.get(f"/compose/{tid}").text
    assert "Dry run: sending was OFF when you approved. Approve again to send for real" in page and "Approve again" in page


# ---- environment precedence --------------------------------------------------------------------------------------------------------
def test_env_zero_locks_the_toggle_off(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCO_ENABLE_SEND", "0")
    client, sec, store, g, sw = env(tmp_path)
    page = client.get("/replies").text
    assert "Sending locked OFF by configuration" in page and "Turn sending ON" not in page and "Disable sending now" not in page
    assert 'action="/send/enable"' not in page
    r = client.post("/send/enable", data=csrf(sec))
    assert r.status_code == 409 and "locked OFF by configuration" in r.text and "Turn sending ON</button>" not in r.text
    r = client.post("/send/enable", data={**csrf(sec), "duration": "30", "confirm": "yes", "nonce": "x"})
    assert r.status_code == 409 and not sw.enabled()
    with pytest.raises(SendLocked):
        sw.enable("30")
    assert sw.status()["locked"] is True and sw.enabled() is False
    assert "locked OFF by configuration" in client.get("/audit").text


def test_env_zero_set_after_the_ui_turned_sending_on_wins(tmp_path, monkeypatch):
    client, sec, store, g, sw = env(tmp_path)
    turn_on(client, sec, "30")
    assert sw.enabled()
    monkeypatch.setenv("AGENTCO_ENABLE_SEND", "0")
    assert sw.enabled() is False


def test_env_one_still_works_as_before(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCO_ENABLE_SEND", "1")
    client, sec, store, g, sw = env(tmp_path, delay=0)
    st = sw.status()
    assert st["enabled"] and st["source"] == "env" and st["remaining"] is None and st["locked"] is False
    approve(client, sec)
    for _ in range(60):
        if latest(store)["status"] == "sent":
            break
        time.sleep(0.1)
    assert latest(store)["status"] == "sent" and len(g.send_calls) == 1


@pytest.mark.parametrize("value", ["", "true", "yes", "2", " 1"])
def test_only_exactly_1_and_0_mean_something(monkeypatch, value):
    monkeypatch.setenv("AGENTCO_ENABLE_SEND", value)
    sw = switch()
    assert sw.env_mode() == "unset" and sw.enabled() is False
    sw.enable("15")
    assert sw.enabled() is True


# ---- audit ---------------------------------------------------------------------------------------------------------------------------
def test_every_on_off_expiry_and_reset_is_audited_with_its_duration(tmp_path):
    clk = Clock()
    client, sec, store, g, sw = env(tmp_path, switch(clk))
    turn_on(client, sec, "30")
    client.post("/send/disable", data=csrf(sec))
    turn_on(client, sec, "15")
    clk.advance(901)
    sw.check_expiry()
    turn_on(client, sec, "app")
    rows = [a for a in store.list_audit(100) if a["tool"].startswith("sending.")]
    tools = [a["tool"] for a in reversed(rows)]
    assert tools == ["sending.reset_at_start", "sending.enabled", "sending.disabled", "sending.enabled",
                     "sending.expired", "sending.enabled"]
    summaries = [a["output_summary"] for a in reversed(rows)]
    assert "30 minutes" in summaries[1] and "15 minutes" in summaries[3] and "after 15 minutes" in summaries[4]
    assert "until I close the app" in summaries[5]
    assert all(a["ts"] for a in rows)                                                           # every entry has its time


def test_the_audit_tab_shows_the_state_and_the_recent_changes(tmp_path):
    clk = Clock()
    client, sec, store, g, sw = env(tmp_path, switch(clk))
    page = client.get("/audit").text
    assert "Right now:" in page and "OFF (dry run)" in page and "sending.reset_at_start" in page
    turn_on(client, sec, "30")
    page = client.get("/audit").text
    assert "ON, 30 min left" in page and "sending.enabled" in page and "kept in memory only" in page
    client.post("/send/disable", data=csrf(sec))
    page = client.get("/audit").text
    assert "OFF (dry run)" in page and "sending.disabled" in page


# ---- isolation ---------------------------------------------------------------------------------------------------------------------------
def test_the_switch_is_covered_by_the_import_scan_and_unreachable_from_agents():
    from tests import test_sender_isolation as iso
    assert "agentco.sendcontrol" in iso.FORBIDDEN
    g = iso._graph()
    assert "agentco.sendcontrol" in g and "agentco.sendcontrol" in iso._reachable({"agentco.sender"}, g)
    agents = {m for m in g if m.startswith(("agentco.agents", "agentco.memory", "agentco.eval"))}
    assert "agentco.sendcontrol" not in iso._reachable(agents, g)
    assert "agentco.ui.routes_sending" not in iso._reachable(agents, g)


def test_send_calls_exist_only_in_sender_and_sendcontrol_has_none():
    offenders = []
    for p in PKG.rglob("*.py"):
        if p.name == "sender.py":
            continue
        for node in ast.walk(ast.parse(p.read_text("utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr in {"send", "send_message"}:
                offenders.append(f"{p.name}:{node.lineno}")
    assert offenders == []
    assert sendcontrol.SendSwitch is __import__("agentco.sender", fromlist=["SendSwitch"]).SendSwitch      # one class, re-exported
