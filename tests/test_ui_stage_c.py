"""UI side of real sending: status chip, review screen, typed confirmations, Disable, outcomes.
Uses a fake Gmail: nothing is sent anywhere."""
import base64
import re
import time

import pytest

from agentco import approvals, config
from agentco.agents.email.gmail_client import GmailClient
from tests.ui_helpers import INJECT, FakeGmail, make_client, make_thread, seed, seed_draft

TID = "aa000001"


def csrf(sec):
    return {"csrf": sec.csrf_token()}


def setup(tmp_path, monkeypatch, *, enabled=True, to="bob@x.com", cc="", send_delay=0.3, subject="Re: Quote?",
          body="Sure."):
    if enabled:
        monkeypatch.setenv("AGENTCO_ENABLE_SEND", "1")
    else:
        monkeypatch.delenv("AGENTCO_ENABLE_SEND", raising=False)
    g = FakeGmail({TID: make_thread(TID, "Quote?", "Please send the quote", "Bob <bob@x.com>")})
    g.threads[TID]["messages"][0]["cc"] = "Carol <carol@x.com>"
    client, sec, store = make_client(tmp_path, gmail=g, send_delay=send_delay)
    seed(store, TID, "Quote?", action_type="reply")
    draft = seed_draft(store, g, TID, to=to, cc=cc, subject=subject, body=body)
    return client, sec, store, g, draft


def hash_of(client, draft):
    page = client.get(f"/thread/{TID}/review").text
    return re.search(r'name="shown_hash" value="([0-9a-f]{64})"', page).group(1)


def approve(client, sec, draft, typed=None):
    data = {**csrf(sec), "shown_hash": hash_of(client, draft)}
    if typed is not None:
        data["typed"] = typed
    return client.post(f"/thread/{TID}/approve", data=data)


def wait_done(store, tries=60):
    for _ in range(tries):
        a = approvals.latest_for_thread(store, TID)
        if a and a["status"] not in ("pending", "sending"):
            return a
        time.sleep(0.1)
    return approvals.latest_for_thread(store, TID)


# ---- header status chip ----------------------------------------------------------------------------------
def test_header_chip_off_is_dry_run_without_disable_button(tmp_path, monkeypatch):
    client, *_ = setup(tmp_path, monkeypatch, enabled=False)
    for path in ("/", "/audit", f"/thread/{TID}", f"/thread/{TID}/review"):
        page = client.get(path).text
        assert 'class="send-chip send-off"' in page and "Sending: OFF (dry run)" in page, path
        assert "Disable sending now" not in page and "send-on" not in page


def test_header_chip_on_is_distinct_and_has_disable_button(tmp_path, monkeypatch):
    client, *_ = setup(tmp_path, monkeypatch, enabled=True)
    page = client.get("/").text
    assert 'class="send-chip send-on"' in page and "Sending: ON" in page and "Disable sending now" in page
    assert "OFF (dry run)" not in page
    css = (config.ROOT / "agentco" / "ui" / "static" / "app.css").read_text("utf-8")
    assert ".send-on { background:#d92d20" in css and ".send-off {" in css   # different colours


# ---- review screen --------------------------------------------------------------------------------------
def test_review_shows_exact_recipients_subject_body_and_hash(tmp_path, monkeypatch):
    client, sec, store, g, draft = setup(tmp_path, monkeypatch, to="Bob <bob@x.com>", cc="carol@x.com",
                                         subject="Re: The quote", body="Line one\nLine two")
    page = client.get(f"/thread/{TID}/review").text
    assert "Bob &lt;bob@x.com&gt;" in page and "carol@x.com" in page
    assert "Re: The quote" in page and "Line one\nLine two" in page
    assert re.search(r"<code class=\"hash\">[0-9a-f]{64}</code>", page)
    assert "<strong>2</strong> of max 5" in page and "<code>bob@x.com</code>" in page
    assert "Confirm these recipients" not in page                         # all participants: nothing to type


def test_button_label_changes_with_sending_state(tmp_path, monkeypatch):
    client, *_ = setup(tmp_path, monkeypatch, enabled=False, send_delay=30)
    assert ">Approve (dry run)<" in client.get(f"/thread/{TID}/review").text
    on, *_ = setup(tmp_path / "on", monkeypatch, enabled=True, send_delay=30)
    page = on.get(f"/thread/{TID}/review").text
    assert ">Approve &amp; send in 30s<" in page and "Sending is ON" in page
    seven, *_ = setup(tmp_path / "seven", monkeypatch, enabled=True, send_delay=7)
    assert ">Approve &amp; send in 7s<" in seven.get(f"/thread/{TID}/review").text


def test_draft_panel_shows_the_configured_delay_not_a_fixed_30(tmp_path, monkeypatch):
    client, *_ = setup(tmp_path, monkeypatch, enabled=False, send_delay=7)
    page = client.get(f"/thread/{TID}").text
    assert "7-second countdown" in page and "30-second" not in page
    on, *_ = setup(tmp_path / "on", monkeypatch, enabled=True, send_delay=12)
    assert "12-second countdown" in on.get(f"/thread/{TID}").text


def test_review_page_escapes_everything_and_needs_a_session(tmp_path, monkeypatch):
    client, sec, store, g, draft = setup(tmp_path, monkeypatch, subject=INJECT, body=INJECT, to=INJECT)
    page = client.get(f"/thread/{TID}/review").text
    assert "<script>alert" not in page and "<img src=x" not in page and "<svg onload" not in page
    assert "&lt;script&gt;alert(1)" in page
    anon, _, _ = make_client(tmp_path / "anon", login=False)
    assert anon.get(f"/thread/{TID}/review").status_code == 403


# ---- typed confirmation of new recipients ---------------------------------------------------------------
def test_new_recipient_must_be_typed_exactly_before_approval(tmp_path, monkeypatch):
    client, sec, store, g, draft = setup(tmp_path, monkeypatch, to="bob@x.com, Stranger <stranger@evil.com>")
    page = client.get(f"/thread/{TID}/review").text
    assert "Confirm these recipients" in page and "<code>stranger@evil.com</code>" in page
    assert "not a participant in this thread" in page and 'name="typed"' in page
    for typed in (None, [""], ["strange@evil.com"], ["stranger@evil.org"], ["bob@x.com"]):
        r = approve(client, sec, draft, typed=typed)
        assert r.status_code == 303 and "/review" in r.headers["location"] and "n=need_confirm" in r.headers["location"]
        assert approvals.latest_for_thread(store, TID) is None            # nothing was approved


def test_typing_the_exact_address_approves_and_it_is_recorded(tmp_path, monkeypatch):
    client, sec, store, g, draft = setup(tmp_path, monkeypatch, send_delay=60,
                                         to="bob@x.com, Stranger <stranger@evil.com>")
    r = approve(client, sec, draft, typed=["  Stranger@Evil.com ", "unrelated@else.com"])
    assert "n=approved" in r.headers["location"]
    a = approvals.latest_for_thread(store, TID)
    assert a["status"] == "pending" and a["confirmed_json"] == '["stranger@evil.com"]'   # only what was required
    client.app.state.ctx.pending.cancel_all()


def test_noreply_recipient_needs_typed_confirmation_too(tmp_path, monkeypatch):
    client, sec, store, g, draft = setup(tmp_path, monkeypatch, send_delay=60, to="noreply@jobs.com")
    g.threads[TID]["messages"][0]["from"] = "Jobs <noreply@jobs.com>"
    assert "no-reply style address" in client.get(f"/thread/{TID}/review").text
    assert "n=need_confirm" in approve(client, sec, draft).headers["location"]
    assert "n=approved" in approve(client, sec, draft, typed=["noreply@jobs.com"]).headers["location"]
    client.app.state.ctx.pending.cancel_all()


def test_too_many_recipients_is_refused_at_approval(tmp_path, monkeypatch):
    many = ", ".join(f"p{i}@x.com" for i in range(6))
    client, sec, store, g, draft = setup(tmp_path, monkeypatch, send_delay=60, to=many)
    g.threads[TID]["messages"][0]["cc"] = many
    assert "over the limit of 5" in client.get(f"/thread/{TID}/review").text
    r = client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": hash_of(client, draft),
                                                     "typed": [f"p{i}@x.com" for i in range(6)]})
    assert "n=too_many_recipients" in r.headers["location"]
    assert approvals.latest_for_thread(store, TID) is None


# ---- end to end through the UI ---------------------------------------------------------------------------
def test_end_to_end_send_shows_sent_on_thread_page_and_audit(tmp_path, monkeypatch):
    client, sec, store, g, draft = setup(tmp_path, monkeypatch, send_delay=0.3)
    assert "n=approved" in approve(client, sec, draft).headers["location"]
    page = client.get(f"/thread/{TID}").text
    assert "Sending in" in page and "Undo" in page                        # visible countdown while pending
    a = wait_done(store)
    assert a["status"] == "sent" and len(g.send_calls) == 1
    page = client.get(f"/thread/{TID}").text
    assert "<strong>Sent</strong> to bob@x.com" in page and "sent-1" in page and "confirmed in Sent folder" in page
    assert "Review &amp; approve" not in page                              # nothing left to approve
    audit = client.get("/audit").text
    assert "sent message sent-1" in audit and "confirmed in Sent" in audit
    assert store.list_tasks(owner="email")[0]["status"] == "done"


def test_page_submitted_twice_sends_once(tmp_path, monkeypatch):
    client, sec, store, g, draft = setup(tmp_path, monkeypatch, send_delay=0.3)
    h = hash_of(client, draft)
    r1 = client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": h})
    r2 = client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": h})
    assert "n=approved" in r1.headers["location"] and "n=pending_exists" in r2.headers["location"]
    wait_done(store)
    time.sleep(0.5)
    assert len(g.send_calls) == 1
    assert store.conn.execute("SELECT count(*) FROM approvals").fetchone()[0] == 1


def test_blocked_outcome_and_reason_are_shown_on_thread_and_audit(tmp_path, monkeypatch):
    client, sec, store, g, draft = setup(tmp_path, monkeypatch, send_delay=0.3)
    approve(client, sec, draft)
    draft["body"] = "Edited in Gmail during the countdown"
    a = wait_done(store)
    assert a["status"] == "blocked" and g.send_calls == []
    page = client.get(f"/thread/{TID}").text
    assert "<strong>Blocked:</strong>" in page and "hash mismatch" in page
    assert "hash mismatch" in client.get("/audit").text
    assert store.list_tasks(owner="email")[0]["status"] == "open"


def test_failed_outcome_shows_outcome_unknown(tmp_path, monkeypatch):
    client, sec, store, g, draft = setup(tmp_path, monkeypatch, send_delay=0.3)
    g.send_error = ConnectionError("reset")
    approve(client, sec, draft)
    a = wait_done(store)
    assert a["status"] == "failed"
    page = client.get(f"/thread/{TID}").text
    assert "<strong>Failed:</strong>" in page and "outcome unknown, check the Sent folder" in page
    assert "outcome unknown" in client.get("/audit").text
    assert len(g.send_calls) == 1


def test_dry_run_when_sending_is_off_end_to_end(tmp_path, monkeypatch):
    client, sec, store, g, draft = setup(tmp_path, monkeypatch, enabled=False, send_delay=0.3)
    approve(client, sec, draft)
    a = wait_done(store)
    assert a["status"] == "dryrun" and g.send_calls == [] and g.api_calls == []
    assert "Dry run, nothing was sent" in client.get(f"/thread/{TID}").text


def test_send_history_lists_every_outcome(tmp_path, monkeypatch):
    client, sec, store, g, draft = setup(tmp_path, monkeypatch, send_delay=0.3)
    approve(client, sec, draft)
    draft["body"] = "changed"
    wait_done(store)
    assert "Send history (1)" in client.get(f"/thread/{TID}").text


# ---- Undo and Disable sending now ------------------------------------------------------------------------
def test_undo_cancels_a_pending_real_send(tmp_path, monkeypatch):
    client, sec, store, g, draft = setup(tmp_path, monkeypatch, send_delay=0.5)
    approve(client, sec, draft)
    aid = approvals.latest_for_thread(store, TID)["id"]
    client.post(f"/send/{aid}/undo", data=csrf(sec))
    time.sleep(1.0)
    assert approvals.get(store, aid)["status"] == "cancelled" and g.send_calls == []


def test_disable_sending_now_cancels_pending_and_turns_sending_off(tmp_path, monkeypatch):
    client, sec, store, g, draft = setup(tmp_path, monkeypatch, send_delay=0.6)
    approve(client, sec, draft)
    aid = approvals.latest_for_thread(store, TID)["id"]
    assert "Sending: ON" in client.get("/").text
    r = client.post("/send/disable", data=csrf(sec))
    assert r.status_code == 303 and "n=sending_disabled" in r.headers["location"]
    a = approvals.get(store, aid)
    assert a["status"] == "cancelled" and "sending disabled by user" in a["error"]
    time.sleep(1.2)                                                         # past the original send time
    assert g.send_calls == [] and approvals.get(store, aid)["status"] == "cancelled"
    page = client.get(r.headers["location"]).text
    assert "Sending: OFF (dry run)" in page and "Disable sending now" not in page
    assert "Sending is now OFF until the server restarts" in page
    assert any(x["tool"] == "sending.disabled" for x in store.list_audit())
    assert client.post("/send/disable", data=csrf(sec)).status_code == 303   # idempotent


def test_after_disable_a_new_approval_is_only_a_dry_run(tmp_path, monkeypatch):
    client, sec, store, g, draft = setup(tmp_path, monkeypatch, send_delay=0.3)
    client.post("/send/disable", data=csrf(sec))
    approve(client, sec, draft)
    assert wait_done(store)["status"] == "dryrun" and g.send_calls == []


def test_disable_requires_csrf_and_a_session(tmp_path, monkeypatch):
    client, sec, store, g, draft = setup(tmp_path, monkeypatch)
    assert client.post("/send/disable").status_code == 403
    assert client.post("/send/disable", data={"csrf": "x"}).status_code == 403
    assert client.post("/send/disable", data=csrf(sec), headers={"origin": "http://evil.com"}).status_code == 403
    assert "Sending: ON" in client.get("/").text                            # still on
    anon, asec, _, _, _ = setup(tmp_path / "a", monkeypatch)
    anon2, _, _ = make_client(tmp_path / "b", login=False)
    assert anon2.post("/send/disable", data={"csrf": asec.csrf_token()}).status_code == 403


# ---- the real GmailClient: Cc is exposed so the recipient guard sees it, and it still cannot send ------------
class _E:
    def __init__(self, v):
        self.v = v

    def execute(self):
        return self.v


class FakeThreadService:
    def users(self): return self
    def threads(self): return self
    def getProfile(self, userId): return _E({"emailAddress": "Me@X.com"})

    def get(self, userId, id, format=None):
        hdr = [{"name": "From", "value": "Bob <bob@x.com>"}, {"name": "To", "value": "me@x.com"},
               {"name": "Cc", "value": "Carol <carol@x.com>"}, {"name": "Subject", "value": "Hi"}]
        data = base64.urlsafe_b64encode(b"hello").decode()
        return _E({"messages": [{"id": "m1", "payload": {"mimeType": "text/plain", "headers": hdr,
                                                         "body": {"data": data}}}]})


def test_gmail_client_exposes_cc_and_my_address():
    g = GmailClient(service=FakeThreadService())
    t = g.get_thread("t1")
    assert t["messages"][0]["cc"] == "Carol <carol@x.com>" and g.my_address() == "me@x.com"
    assert not [n for n in dir(GmailClient) if "send" in n.lower()]


# ---- send-selftest ----------------------------------------------------------------------------------------------
def run_selftest(monkeypatch, tmp_path, g, *argv, enabled=True):
    from agentco import cli
    if enabled:
        monkeypatch.setenv("AGENTCO_ENABLE_SEND", "1")
    else:
        monkeypatch.delenv("AGENTCO_ENABLE_SEND", raising=False)
    monkeypatch.setattr("agentco.agents.email.gmail_client.GmailClient", lambda: g)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "cli.db")
    return cli.main(["send-selftest", *argv])


def test_selftest_sends_one_harmless_message_to_only_the_confirmed_address(tmp_path, monkeypatch, capsys):
    g = FakeGmail()
    made = []
    orig = g.create_standalone_draft
    g.create_standalone_draft = lambda to, subject, body: made.append((to, subject, body)) or orig(to, subject, body)
    rc = run_selftest(monkeypatch, tmp_path, g, "--to", "Me2@Gmail.com", "--confirm-address", "me2@gmail.com")
    out = capsys.readouterr().out
    assert made == [("me2@gmail.com", "agentco send self-test", made[0][2])]      # ONE draft, ONE recipient
    assert "harmless test message" in made[0][2] and "No action needed" in made[0][2]
    assert rc == 0 and "outcome: sent" in out and "sent message id: sent-1" in out and "confirmed in Sent" in out
    assert len(g.send_calls) == 1
    assert {c[0] for c in g.api_calls} == {"drafts.send", "messages.get"}
    from agentco.memory import Memory
    a = Memory(tmp_path / "cli.db").conn.execute("SELECT * FROM approvals").fetchone()
    assert a["status"] == "sent" and a["confirmed_json"] == '["me2@gmail.com"]'


@pytest.mark.parametrize("argv,enabled", [
    (["--to", "me2@gmail.com", "--confirm-address", "me2@gmail.com"], False),   # sending not enabled
    (["--to", "me2@gmail.com"], True),                                          # address not confirmed
    (["--to", "me2@gmail.com", "--confirm-address", "other@gmail.com"], True),  # confirmation differs
    (["--to", "a@x.com,b@x.com", "--confirm-address", "a@x.com,b@x.com"], True),  # more than one address
    (["--to", "not-an-address", "--confirm-address", "not-an-address"], True),
])
def test_selftest_refuses_without_explicit_enablement_and_confirmation(tmp_path, monkeypatch, capsys, argv, enabled):
    g = FakeGmail()
    rc = run_selftest(monkeypatch, tmp_path, g, *argv, enabled=enabled)
    assert rc == 2 and "REFUSED" in capsys.readouterr().out
    assert g.api_calls == [] and g.drafts == {}                                   # no draft created, nothing sent


def test_selftest_goes_through_the_normal_checks_so_rate_limits_apply(tmp_path, monkeypatch, capsys):
    from agentco.memory import Memory
    from datetime import datetime, timezone
    m = Memory(tmp_path / "cli.db")
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    for _ in range(5):
        m.conn.execute("INSERT INTO approvals(agent,action,status,created_at,resolved_at) "
                       "VALUES ('user','send_draft','sent',?,?)", (now, now))
    m.conn.commit()
    g = FakeGmail()
    rc = run_selftest(monkeypatch, tmp_path, g, "--to", "me2@gmail.com", "--confirm-address", "me2@gmail.com")
    out = capsys.readouterr().out
    assert rc == 1 and "blocked" in out and "rate limit" in out and g.send_calls == []
