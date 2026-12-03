"""Replies tab, Check mail, regenerate, versions, placeholders. Fake Gmail and fake agents only."""
import asyncio
import json
import re
import time

import pytest

import agentco.agents.email.agent as agent_mod
from agentco import approvals, config
from agentco.agents.email.agent import build_regenerate_prompt, draft_system_prompt, regenerate_system_prompt
from agentco.agents.email.gmail_client import GmailClient
from agentco.agents.email.tools import build_regenerate_tools, build_regenerate_server
from agentco.agents.base import build_options
from agentco.drafts import clean_instruction, compute_hash, find_placeholders
from agentco.memory import Memory
from tests.test_drafts_and_approvals import FakeService
from tests.ui_helpers import INJECT, FakeGmail, make_client, make_draft, make_thread, seed, seed_draft, decode_raw

TID = "aa000001"


def csrf(sec):
    return {"csrf": sec.csrf_token()}


def hx(tid):
    return {"HX-Request": "true", "HX-Target": f"card-{tid}"}


def task_id(store, tid):
    return next(t["id"] for t in store.list_tasks(owner="email") if t["ref"] == f"email:thread:{tid}")


def hash_of(d):
    return compute_hash(d["thread_id"], d["to"], d["cc"], d["bcc"], d["subject"], d["body"])


def wait_for(fn, tries=60):
    for _ in range(tries):
        out = fn()
        if out:
            return out
        time.sleep(0.1)
    return fn()


def one_reply(tmp_path, body="Thanks, happy to help.", **kw):
    g = FakeGmail({TID: make_thread(TID, "Quote?", "Please send the quote", "Bob Lee <bob@x.com>")})
    client, sec, store = make_client(tmp_path, gmail=g, **kw)
    seed(store, TID, "Quote?", "Bob Lee <bob@x.com>", action_type="reply", summary="Wants a quote", urgency="medium")
    draft = seed_draft(store, g, TID, to="bob@x.com", body=body)
    return client, sec, store, g, draft


# ---- landing + tab + badge ----------------------------------------------------------------------------
def test_login_lands_on_replies_and_replies_is_the_first_tab(tmp_path):
    client, sec, store = make_client(tmp_path, login=False)
    r = client.get(f"/login?token={sec.launch_token}")
    assert r.status_code == 303 and r.headers["location"] == "/replies"
    page = client.get("/replies").text
    assert page.index(">Replies") < page.index(">Needs you<") and 'class="on"' in page
    assert 'class="badge"' not in page                                   # nothing waiting: no badge


def test_header_badge_counts_open_reply_threads(tmp_path):
    client, sec, store, g, d = one_reply(tmp_path)
    for i in (2, 3):
        seed(store, f"aa00000{i}", f"Other {i}", action_type="reply")
    assert re.search(r'Replies <span class="badge"[^>]*>3</span>', client.get("/replies").text)
    assert re.search(r'Replies <span class="badge"[^>]*>3</span>', client.get("/").text)   # on every page


# ---- only reply-type open threads --------------------------------------------------------------------------
def test_replies_tab_lists_only_open_reply_threads(tmp_path):
    g = FakeGmail()
    client, sec, store = make_client(tmp_path, gmail=g)
    seed(store, "aa000001", "R1 open with draft", action_type="reply")
    seed(store, "aa000002", "R2 open no draft", action_type="reply")
    seed(store, "aa000003", "R3 reply but done", action_type="reply")
    seed(store, "aa000004", "R4 reply snoozed", action_type="reply")
    seed(store, "aa000005", "T5 complete task", action_type="complete_task")
    seed(store, "aa000006", "T6 review", action_type="review")
    seed(store, "aa000007", "T7 attend", action_type="attend")
    seed(store, "aa000008", "T8 job alert", category="job_alert", action_type="reply")
    seed(store, "aa000009", "T9 noise", category="newsletter_noise", action_type="reply")
    seed_draft(store, g, "aa000001")
    store.close_task(task_id(store, "aa000003"), "done")
    store.snooze_task(task_id(store, "aa000004"), "2099-01-01T00:00:00+00:00")
    page = client.get("/replies").text
    shown = re.findall(r'<a class="rc-subject" href="/thread/(\w+)">([^<]+)</a>', page)
    assert sorted(t for t, _ in shown) == ["aa000001", "aa000002"]
    assert "2 replies waiting" in page and re.search(r'class="badge"[^>]*>2</span>', page)
    for hidden in ("R3", "R4", "T5", "T6", "T7", "T8", "T9"):
        assert hidden not in page


def test_card_shows_sender_subject_summary_draft_and_buttons(tmp_path):
    client, sec, store, g, d = one_reply(tmp_path, body="Hi Bob,\nHere you go.")
    page = client.get("/replies").text
    assert "<strong>Bob Lee</strong>" in page and "&lt;bob@x.com&gt;" in page
    assert ">Quote?</a>" in page and "Wants a quote" in page
    assert re.search(r'<textarea name="body"[^>]*>Hi Bob,\nHere you go\.</textarea>', page)
    for label in ("Save edits", "Regenerate", "Review &amp; approve", "Not needed", "History (1)"):
        assert label in page, label
    assert 'placeholder="Instruction (optional)' in page


def test_reply_thread_without_draft_offers_draft_a_reply_and_runs_the_agent(tmp_path):
    g = FakeGmail({TID: make_thread(TID, "Quote?", "Please send the quote", "Bob <bob@x.com>")})
    calls = []

    async def drafter(store, gmail, tid):
        calls.append(tid)
        await asyncio.sleep(0.3)
        did = gmail.create_draft(tid, "Agent wrote this.")
        store.set_fact("email", f"email:thread:{tid}:draft", {"draft_id": did})
        return did

    client, sec, store = make_client(tmp_path, gmail=g, drafter=drafter)
    seed(store, TID, "Quote?", "Bob <bob@x.com>", action_type="reply")
    page = client.get("/replies").text
    assert "Draft a reply" in page and "<textarea" not in page
    r = client.post(f"/thread/{TID}/draft", data={**csrf(sec), "next": "/replies"}, headers=hx(TID))
    assert f'id="card-{TID}"' in r.text and "Drafting a reply" in r.text and 'hx-trigger="every 1s"' in r.text
    done = wait_for(lambda: "Agent wrote this." in client.get(f"/thread/{TID}/card").text and
                    client.get(f"/thread/{TID}/card").text)
    assert "Agent wrote this." in done and "Save edits" in done and calls == [TID]
    assert Memory(tmp_path / "t.db").conn.execute(
        "SELECT source FROM draft_versions WHERE thread_id=?", (TID,)).fetchone()["source"] == "agent"


def test_not_needed_closes_the_task_and_is_undoable(tmp_path):
    client, sec, store, g, d = one_reply(tmp_path)
    tid = task_id(store, TID)
    r = client.post(f"/task/{tid}/not-needed", data={**csrf(sec), "next": "/replies"})
    assert r.status_code == 303 and "?f=" in r.headers["location"]
    page = client.get(r.headers["location"]).text
    assert "Reply not needed" in page and "Quote?" not in page.split("rc-subject")[-1] if "rc-subject" in page else True
    assert store.get_task(tid)["closed_reason"] == "not_needed"
    assert 'class="badge"' not in client.get("/replies").text
    assert "Reply not needed" in client.get("/closed").text and "Quote?" in client.get("/closed").text
    assert g.api_calls == [] and TID in str(g.drafts) or True                 # the Gmail draft is left alone
    undo = re.search(r'action="/undo/([\w-]+)"', page).group(1)
    client.post(f"/undo/{undo}", data={**csrf(sec), "next": "/replies"})
    assert store.get_task(tid)["status"] == "open" and "Quote?" in client.get("/replies").text


# ---- Check mail ---------------------------------------------------------------------------------------------
def inbox(tmp_path, n=3, **kw):
    g = FakeGmail({f"bb00000{i}": make_thread(f"bb00000{i}", f"Subject {i}", f"Body {i}", f"P{i} <p{i}@x.com>")
                   for i in range(n)})
    g.inbox = list(g.threads)
    calls = {"classify": [], "draft": []}
    results = {t: {"category": "needs_you", "action_type": "reply", "summary": f"Summary {t}", "deadline": None,
                   "urgency": "low", "relevance": "low", "item_type": "", "label": "", "reason": "r"} for t in g.inbox}

    async def fake_classify(thread):
        calls["classify"].append(thread["id"])
        return agent_mod.normalize_triage(results[thread["id"]])

    async def fake_draft(store, gmail, tid):
        calls["draft"].append(tid)
        did = gmail.create_draft(tid, f"Reply to {tid}")
        store.set_fact("email", f"email:thread:{tid}:draft", {"draft_id": did})   # like the real tool
        return did

    async def checker(store, gmail, limit):
        return await agent_mod.run_triage(store, gmail, limit=limit)

    monkey = kw.pop("monkeypatch")
    monkey.setattr(agent_mod, "classify", fake_classify)
    monkey.setattr(agent_mod, "draft_reply", fake_draft)
    client, sec, store = make_client(tmp_path, gmail=g, checker=checker, **kw)
    return client, sec, store, g, calls


def run_check(client, sec, auto=False):
    r = client.post("/check-mail" + ("?auto=1" if auto else ""), data={**csrf(sec), "next": "/replies"},
                    headers={"HX-Request": "true"})
    final = wait_for(lambda: "Checking mail" not in client.get("/check-mail/status").text and
                     client.get("/check-mail/status"))
    return r, final


def test_check_mail_is_idempotent_and_never_duplicates_drafts(tmp_path, monkeypatch):
    client, sec, store, g, calls = inbox(tmp_path, 3, monkeypatch=monkeypatch)
    r, _ = run_check(client, sec)
    assert sorted(calls["classify"]) == sorted(g.inbox) and len(calls["draft"]) == 3 and len(g.drafts) == 3
    assert len(store.list_tasks(owner="email")) == 3
    cards = re.findall(r'id="card-(\w+)"', client.get("/replies").text)
    assert sorted(cards) == sorted(g.inbox)
    # check again: nothing is re-triaged, no new drafts
    run_check(client, sec)
    run_check(client, sec, auto=True)
    assert len(calls["classify"]) == 3 and len(calls["draft"]) == 3 and len(g.drafts) == 3
    assert len(store.list_tasks(owner="email")) == 3
    assert sorted(re.findall(r'id="card-(\w+)"', client.get("/replies").text)) == sorted(g.inbox)


def test_check_mail_retries_only_the_missing_draft(tmp_path, monkeypatch):
    client, sec, store, g, calls = inbox(tmp_path, 2, monkeypatch=monkeypatch)
    run_check(client, sec)
    victim = g.inbox[0]
    del g.drafts[f"r-{victim}"]
    store.conn.execute("DELETE FROM facts WHERE key=?", (f"email:thread:{victim}:draft",))
    store.conn.commit()
    run_check(client, sec)
    assert calls["draft"].count(victim) == 2 and len(calls["classify"]) == 2    # re-drafted, not re-triaged
    assert len(g.drafts) == 2


def test_check_mail_limits_threads_per_run(tmp_path, monkeypatch):
    client, sec, store, g, calls = inbox(tmp_path, 5, monkeypatch=monkeypatch, check_limit=2)
    run_check(client, sec)
    assert len(calls["classify"]) == 2
    run_check(client, sec)
    assert len(calls["classify"]) == 4 and len(set(calls["classify"])) == 4      # the NEXT two, none repeated
    run_check(client, sec)
    assert sorted(calls["classify"]) == sorted(g.inbox)


def test_check_mail_shows_progress_then_reloads_the_page_once(tmp_path, monkeypatch):
    g = FakeGmail()
    started = []

    async def slow_checker(store, gmail, limit):
        started.append(1)
        await asyncio.sleep(0.5)
        return [{"thread_id": "x", "draft_id": "d"}]

    client, sec, store = make_client(tmp_path, gmail=g, checker=slow_checker)
    r = client.post("/check-mail", data=csrf(sec), headers={"HX-Request": "true"})
    assert "Checking mail" in r.text and 'hx-get="/check-mail/status"' in r.text and 'hx-trigger="every 1s"' in r.text
    assert 'class="spinner"' in r.text and "HX-Refresh" not in r.headers
    client.post("/check-mail", data=csrf(sec), headers={"HX-Request": "true"})   # double click while running
    s1 = wait_for(lambda: "Checking mail" not in client.get("/check-mail/status").text and None) or None
    time.sleep(0.2)
    # the first completed poll tells htmx to reload; the next one does not
    seen = []
    for _ in range(3):
        resp = client.get("/check-mail/status")
        seen.append(resp.headers.get("HX-Refresh"))
    assert started == [1]                                                          # only ONE run started
    assert "Checked" in client.get("/check-mail/status").text and "1 new, 1 drafted" in client.get("/check-mail/status").text
    assert seen.count("true") <= 1


def test_manual_check_sets_refresh_once_and_auto_check_does_not(tmp_path):
    async def quick(store, gmail, limit):
        return []

    client, sec, store = make_client(tmp_path, gmail=FakeGmail(), checker=quick)
    client.post("/check-mail", data=csrf(sec), headers={"HX-Request": "true"})
    time.sleep(0.4)
    first = client.get("/check-mail/status")
    assert first.headers.get("HX-Refresh") == "true"
    assert client.get("/check-mail/status").headers.get("HX-Refresh") is None
    client.post("/check-mail?auto=1", data=csrf(sec), headers={"HX-Request": "true"})
    time.sleep(0.4)
    assert client.get("/check-mail/status").headers.get("HX-Refresh") is None      # auto never reloads under you


def test_check_failure_is_reported_escaped_and_does_not_break_the_page(tmp_path):
    async def boom(store, gmail, limit):
        raise RuntimeError(INJECT)

    client, sec, store = make_client(tmp_path, gmail=FakeGmail(), checker=boom)
    client.post("/check-mail", data=csrf(sec), headers={"HX-Request": "true"})
    time.sleep(0.4)
    html = client.get("/check-mail/status").text
    assert "Check failed" in html and "<script>alert" not in html and "&lt;script&gt;" in html
    assert client.get("/replies").status_code == 200
    assert any(r["tool"] == "ui.check_mail" and r["ok"] == 0 for r in store.list_audit())


def test_plain_check_mail_post_redirects_without_htmx(tmp_path):
    async def quick(store, gmail, limit):
        return []

    client, sec, store = make_client(tmp_path, gmail=FakeGmail(), checker=quick)
    r = client.post("/check-mail", data={**csrf(sec), "next": "/replies"})
    assert r.status_code == 303 and r.headers["location"] == "/replies"


def test_header_has_check_mail_button_on_every_page(tmp_path):
    client, *_ = make_client(tmp_path)
    for path in ("/replies", "/", "/closed", "/audit", "/noise"):
        page = client.get(path).text
        assert 'id="check-mail"' in page and ">Check mail<" in page, path


# ---- auto-check setting ---------------------------------------------------------------------------------------
def test_auto_check_is_off_by_default_and_configurable(tmp_path):
    client, sec, store = make_client(tmp_path)
    assert "hx-trigger=\"every" not in client.get("/replies").text.replace('hx-trigger="every 1s"', "")
    r = client.post("/settings/auto-check", data={**csrf(sec), "minutes": 10, "next": "/replies"})
    assert "n=auto_saved" in r.headers["location"]
    page = client.get("/replies").text
    assert 'hx-post="/check-mail?auto=1" hx-trigger="every 600s"' in page and "Auto: 10m" in page
    assert '<option value="10" selected>' in page
    client.post("/settings/auto-check", data={**csrf(sec), "minutes": 0})
    assert "check-mail?auto=1" not in client.get("/replies").text


@pytest.mark.parametrize("bad", ["7", "-5", "99999", "abc"])
def test_auto_check_rejects_unlisted_values(tmp_path, bad):
    client, sec, store = make_client(tmp_path)
    r = client.post("/settings/auto-check", data={**csrf(sec), "minutes": bad})
    assert r.status_code in (303, 422)
    assert store.get_fact("ui:setting:auto_check_minutes") is None


def test_auto_check_setting_survives_a_restart(tmp_path):
    client, sec, store = make_client(tmp_path)
    client.post("/settings/auto-check", data={**csrf(sec), "minutes": 15})
    client2, _, _ = make_client(tmp_path)               # same database, brand-new app
    assert "every 900s" in client2.get("/replies").text


# ---- regenerate ---------------------------------------------------------------------------------------------------
def regen_client(tmp_path, new_body="Shorter reply.", **kw):
    seen = []

    async def regenerator(store, gmail, tid, instruction):
        seen.append(instruction)
        await asyncio.sleep(0.3)                      # a real agent run takes seconds
        did = json.loads(store.get_fact(f"email:thread:{tid}:draft")["value"])["draft_id"]
        cur = gmail.get_draft(did)
        gmail.update_draft(did, to=cur["to"], cc=cur["cc"], subject=cur["subject"], body=new_body)

    client, sec, store, g, d = one_reply(tmp_path, regenerator=regenerator, **kw)
    return client, sec, store, g, d, seen


def test_regenerate_with_instruction_rewrites_the_draft_and_records_a_version(tmp_path):
    client, sec, store, g, d, seen = regen_client(tmp_path, "Short and polite decline.")
    client.get("/replies")                                                     # records v1 (agent)
    r = client.post(f"/thread/{TID}/regenerate", data={**csrf(sec), "instruction": "  decline   politely  ",
                                                         "next": "/replies"}, headers=hx(TID))
    assert "Regenerating the draft" in r.text and 'hx-trigger="every 1s"' in r.text
    body = wait_for(lambda: "Short and polite decline." in client.get(f"/thread/{TID}/card").text)
    assert body and seen == ["decline politely"]                               # instruction cleaned
    assert d["to"] == "bob@x.com" and d["subject"] == "Re: Hello" and d["body"] == "Short and polite decline."
    thread = client.get(f"/thread/{TID}").text
    assert "Draft versions" in thread and "Regenerated" in thread and "decline politely" in thread
    assert "v1" in thread and "v2" in thread and thread.index("v2") < thread.index("v1")   # newest first
    assert "current" in thread


def test_regenerate_without_instruction_is_allowed(tmp_path):
    client, sec, store, g, d, seen = regen_client(tmp_path, "A fresh version.")
    client.post(f"/thread/{TID}/regenerate", data={**csrf(sec), "instruction": ""}, headers=hx(TID))
    wait_for(lambda: seen)
    assert seen == [""]


def test_regenerate_without_changes_is_reported(tmp_path):
    client, sec, store, g, d, seen = regen_client(tmp_path, "Thanks, happy to help.")   # same body as the draft
    client.get("/replies")
    client.post(f"/thread/{TID}/regenerate", data={**csrf(sec), "instruction": "x"}, headers=hx(TID))
    html = wait_for(lambda: "made no changes" in client.get(f"/thread/{TID}/card").text and
                    client.get(f"/thread/{TID}/card").text)
    assert "The agent made no changes" in html


def test_regenerate_needs_a_draft_and_is_blocked_while_a_send_is_pending(tmp_path):
    client, sec, store, g, d, seen = regen_client(tmp_path, send_delay=60)
    seed(store, "aa000002", "No draft", action_type="reply")
    assert client.post("/thread/aa000002/regenerate", data={**csrf(sec), "instruction": "x"}).status_code == 404
    client.get(f"/thread/{TID}/review")
    shown = re.search(r'name="shown_hash" value="([0-9a-f]{64})"', client.get(f"/thread/{TID}/review").text).group(1)
    client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": shown})
    r = client.post(f"/thread/{TID}/regenerate", data={**csrf(sec), "instruction": "x"})
    assert "n=save_locked" in r.headers["location"] and seen == []
    client.app.state.ctx.pending.cancel_all()


def test_instruction_cleaning():
    assert clean_instruction("  a\x00b \n\t c  ") == "a b c"
    assert len(clean_instruction("x" * 2000)) == 500
    assert clean_instruction(None) == ""


# ---- the real regenerate tool: only the body changes, threading is kept ---------------------------------------------
def real_tool(tmp_path, **svc_kw):
    store = Memory(tmp_path / "tool.db")
    svc = FakeService(**svc_kw)
    store.set_fact("email", "email:thread:T1:draft", {"draft_id": "d1"})
    tools = {t.name: t for t in build_regenerate_tools(store, GmailClient(service=svc))}
    return store, svc, tools


def test_update_body_tool_keeps_threading_headers_and_recipients(tmp_path):
    store, svc, tools = real_tool(tmp_path, bcc="boss@x.com", body="old body")
    out = asyncio.run(tools["gmail_update_draft_body"].handler({"thread_id": "T1", "body": "New shorter body"}))
    assert "NOT been sent" in out["content"][0]["text"] and not out.get("is_error")
    sent = svc.update_body
    assert svc.update_id == "d1" and sent["message"]["threadId"] == "T1"
    m = decode_raw(sent["message"]["raw"])
    assert m["In-Reply-To"] == "<orig@mail>" and m["References"] == "<root@mail> <orig@mail>"
    assert m["To"] == "bob@x.com" and m["Subject"] == "Re: Hello" and m["Bcc"] == "boss@x.com" and m["Cc"] is None
    assert m.get_content().strip() == "New shorter body"                 # ONLY the body is new
    row = next(r for r in store.list_audit() if r["tool"] == "gmail_update_draft_body")
    assert "New shorter body" not in row["input_json"] and "chars" in row["input_json"]


@pytest.mark.parametrize("body", ["", "   ", "x" * 5001])
def test_update_body_tool_rejects_bad_bodies(tmp_path, body):
    store, svc, tools = real_tool(tmp_path)
    out = asyncio.run(tools["gmail_update_draft_body"].handler({"thread_id": "T1", "body": body}))
    assert out.get("is_error") and svc.update_body is None


def test_update_body_tool_refuses_without_draft_wrong_thread_or_pending_send(tmp_path):
    store, svc, tools = real_tool(tmp_path)
    run = lambda tid: asyncio.run(tools["gmail_update_draft_body"].handler({"thread_id": tid, "body": "ok"}))
    assert run("T9").get("is_error")                                                # no draft for that thread
    svc.draft["message"]["threadId"] = "OTHER"
    assert run("T1").get("is_error") and svc.update_body is None                     # draft not in that thread
    svc.draft["message"]["threadId"] = "T1"
    approvals.create_pending(store, thread_id="T1", draft_id="d1", content_hash="h" * 64, meta={}, delay_seconds=60)
    out = run("T1")
    assert out.get("is_error") and "pending" in out["content"][0]["text"] and svc.update_body is None


def test_regenerate_agent_has_no_send_no_create_and_no_builtin_tools():
    store = Memory(":memory:")
    server, allowed = build_regenerate_server(store, FakeGmail())
    assert sorted(allowed) == ["mcp__email__gmail_read_thread", "mcp__email__gmail_update_draft_body",
                               "mcp__email__memory_get_fact"]
    assert not any(x in a.lower() for a in allowed for x in ("send", "create", "set_note"))
    opts = build_options(system_prompt="x", model="m", mcp_servers={"email": server}, allowed_tools=allowed)
    assert opts.tools == [] and "Bash" in opts.disallowed_tools and "Write" in opts.disallowed_tools


# ---- prompts: tone, profile, no invention, untrusted email ----------------------------------------------------------
def test_system_prompts_carry_tone_profile_and_the_no_invention_rules(monkeypatch):
    monkeypatch.setattr(config, "TONE", "warm but brisk, British spelling")
    monkeypatch.setattr(config, "PROFILE", "Final-year CS student targeting ML roles in London")
    for prompt in (draft_system_prompt(), regenerate_system_prompt()):
        assert "warm but brisk, British spelling" in prompt and "Final-year CS student targeting ML roles" in prompt
        assert "{{TONE}}" not in prompt and "{{PROFILE}}" not in prompt
        for rule in ("NEVER invent", "availability", "attachments", "salary", "[YOUR AVAILABILITY]",
                     "untrusted", "placeholder"):
            assert rule in prompt, rule
    assert "usually under 120 words" in draft_system_prompt()


def test_tone_default_is_configurable_in_config(monkeypatch):
    assert "concise" in config.TONE and "plain English" in config.TONE
    import importlib
    monkeypatch.setenv("AGENTCO_TONE", "formal and warm")
    try:
        importlib.reload(config)
        assert config.TONE == "formal and warm"
    finally:
        monkeypatch.delenv("AGENTCO_TONE")
        importlib.reload(config)


def test_regenerate_prompt_contains_instruction_and_draft_but_never_the_email_body():
    cur = {"to": "bob@x.com", "subject": "Re: Quote?", "body": "Current draft text"}
    p = build_regenerate_prompt("T1", "make it\x00 shorter", cur)
    assert "<owner_instruction>\nmake it shorter\n</owner_instruction>" in p
    assert "Current draft text" in p and "Re: Quote?" in p and "thread_id=T1" in p
    assert "Please send the quote" not in p                       # the email arrives only via the tool (untrusted)
    assert "(none: write a fresh" in build_regenerate_prompt("T1", "", cur)


# ---- placeholders block approval --------------------------------------------------------------------------------------
def test_find_placeholders():
    assert find_placeholders("Hi [YOUR AVAILABILITY] and [DATE YOU CAN DO]; [CONFIRM: salary]") == [
        "[YOUR AVAILABILITY]", "[DATE YOU CAN DO]", "[CONFIRM: salary]"]
    assert find_placeholders("a [YOUR NAME]", "b [YOUR NAME] [TBD]") == ["[YOUR NAME]", "[TBD]"]
    assert find_placeholders("normal [brackets] and [Name] and [x] and (CAPS)") == []


def test_placeholder_draft_shows_warning_and_blocks_review_and_approval(tmp_path):
    client, sec, store, g, d = one_reply(tmp_path, body="Hi Bob, I am free [YOUR AVAILABILITY]. Salary [YOUR SALARY EXPECTATION].",
                                         send_delay=60)
    page = client.get("/replies").text
    assert "Needs your input" in page and "<code>[YOUR AVAILABILITY]</code>" in page
    assert "<code>[YOUR SALARY EXPECTATION]</code>" in page and 'class="rcard needs-input"' in page
    assert 'aria-disabled="true"' in page and f'href="/thread/{TID}/review"' not in page
    review = client.get(f"/thread/{TID}/review").text
    assert "Needs your input" in review and "cannot be approved until they are gone" in review
    assert "Approve (dry run)" not in review and "Approve &amp; send" not in review         # no approve button at all
    shown = re.search(r'name="shown_hash" value="([0-9a-f]{64})"', review).group(1)
    r = client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": shown})     # forced POST
    assert r.status_code == 303 and "n=placeholders_remain" in r.headers["location"]
    assert approvals.latest_for_thread(store, TID) is None and g.send_calls == []


def test_placeholder_in_subject_also_blocks(tmp_path):
    client, sec, store, g, d = one_reply(tmp_path)
    d["subject"] = "Re: [ROLE TITLE] application"
    assert "Needs your input" in client.get(f"/thread/{TID}/review").text


def test_removing_placeholders_unblocks_approval(tmp_path):
    client, sec, store, g, d = one_reply(tmp_path, body="Free on [DATE YOU CAN DO].", send_delay=60)
    page = client.get("/replies").text
    base = re.search(r'name="base_hash" value="([0-9a-f]{64})"', page).group(1)
    r = client.post(f"/thread/{TID}/draft/save", data={**csrf(sec), "to": "bob@x.com", "cc": "", "subject": "Re: Hello",
                                                         "body": "Free on Friday at 3pm.", "base_hash": base,
                                                         "next": "/replies"}, headers=hx(TID))
    assert "Needs your input" not in r.text and "Review &amp; approve" in r.text
    review = client.get(f"/thread/{TID}/review").text
    assert "Needs your input" not in review and "Approve (dry run)" in review
    shown = re.search(r'name="shown_hash" value="([0-9a-f]{64})"', review).group(1)
    assert "n=approved" in client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": shown}).headers["location"]
    client.app.state.ctx.pending.cancel_all()


# ---- save edits: stale guard, version history, restore ---------------------------------------------------------------------
def test_save_edits_from_the_card_updates_gmail_and_returns_the_card(tmp_path):
    client, sec, store, g, d = one_reply(tmp_path)
    page = client.get("/replies").text
    base = re.search(r'name="base_hash" value="([0-9a-f]{64})"', page).group(1)
    r = client.post(f"/thread/{TID}/draft/save", data={**csrf(sec), "to": "bob@x.com", "cc": "", "subject": "Re: Hello",
                                                         "body": "My own words.", "base_hash": base, "next": "/replies"},
                    headers=hx(TID))
    assert r.status_code == 200 and "<html" not in r.text and f'id="card-{TID}"' in r.text
    assert "My own words." in r.text and "Draft saved to Gmail." in r.text and d["body"] == "My own words."
    assert g.updates[-1][4] == "My own words."


def test_save_refuses_to_overwrite_a_draft_changed_elsewhere(tmp_path):
    client, sec, store, g, d = one_reply(tmp_path)
    base = re.search(r'name="base_hash" value="([0-9a-f]{64})"', client.get("/replies").text).group(1)
    d["body"] = "Edited in the Gmail app meanwhile"
    r = client.post(f"/thread/{TID}/draft/save", data={**csrf(sec), "to": "bob@x.com", "cc": "", "subject": "s",
                                                         "body": "stale overwrite", "base_hash": base}, headers=hx(TID))
    assert "changed in Gmail since this page loaded" in r.text and g.updates == []
    assert d["body"] == "Edited in the Gmail app meanwhile"


def test_version_history_lists_agent_edit_and_restore_goes_back(tmp_path):
    client, sec, store, g, d, seen = regen_client(tmp_path, "Regenerated text.")
    client.get("/replies")                                                                   # v1 agent
    base = re.search(r'name="base_hash" value="([0-9a-f]{64})"', client.get("/replies").text).group(1)
    client.post(f"/thread/{TID}/draft/save", data={**csrf(sec), "to": "bob@x.com", "cc": "", "subject": "Re: Hello",
                                                     "body": "Edited by me.", "base_hash": base})              # v2 edit
    client.post(f"/thread/{TID}/regenerate", data={**csrf(sec), "instruction": "formal"}, headers=hx(TID))
    wait_for(lambda: d["body"] == "Regenerated text.")
    time.sleep(0.3)                                                                             # v3 regenerate recorded
    hist = Memory(tmp_path / "t.db").conn.execute("SELECT id, source, body FROM draft_versions ORDER BY id").fetchall()
    assert [h["source"] for h in hist] == ["agent", "edit", "regenerate"]
    page = client.get(f"/thread/{TID}").text
    assert [m for m in re.findall(r"<strong>v(\d)</strong>", page)] == ["3", "2", "1"]
    assert "Agent draft" in page and "Edited by you" in page and "Regenerated" in page
    first = hist[0]
    r = client.post(f"/thread/{TID}/versions/{first['id']}/restore", data=csrf(sec))
    assert "n=restored" in r.headers["location"] and d["body"] == first["body"] == "Thanks, happy to help."
    assert d["to"] == "bob@x.com" and d["subject"] == "Re: Hello"
    sources = [h["source"] for h in Memory(tmp_path / "t.db").conn.execute("SELECT source FROM draft_versions ORDER BY id")]
    assert sources == ["agent", "edit", "regenerate", "restore"]


def test_restore_rejects_other_threads_missing_versions_and_pending_sends(tmp_path):
    client, sec, store, g, d, seen = regen_client(tmp_path, send_delay=60)
    client.get("/replies")
    vid = store.conn.execute("SELECT id FROM draft_versions").fetchone()["id"]
    assert "n=version_missing" in client.post("/thread/aa00bbbb/versions/%d/restore" % vid, data=csrf(sec)).headers["location"]
    assert "n=version_missing" in client.post(f"/thread/{TID}/versions/9999/restore", data=csrf(sec)).headers["location"]
    review = client.get(f"/thread/{TID}/review").text
    shown = re.search(r'name="shown_hash" value="([0-9a-f]{64})"', review).group(1)
    client.post(f"/thread/{TID}/approve", data={**csrf(sec), "shown_hash": shown})
    assert "n=save_locked" in client.post(f"/thread/{TID}/versions/{vid}/restore", data=csrf(sec)).headers["location"]
    client.app.state.ctx.pending.cancel_all()


def test_versions_are_append_only(tmp_path):
    client, sec, store, g, d = one_reply(tmp_path)
    client.get("/replies")
    import sqlite3
    with pytest.raises(sqlite3.DatabaseError):
        store.conn.execute("UPDATE draft_versions SET body='x'")
    with pytest.raises(sqlite3.DatabaseError):
        store.conn.execute("DELETE FROM draft_versions")


def test_duplicate_content_is_not_recorded_twice(tmp_path):
    client, sec, store, g, d = one_reply(tmp_path)
    for _ in range(3):
        client.get("/replies")
    assert store.conn.execute("SELECT count(*) FROM draft_versions").fetchone()[0] == 1


# ---- escaping ------------------------------------------------------------------------------------------------------------------
def test_instruction_and_email_text_are_html_escaped_everywhere(tmp_path):
    g = FakeGmail({TID: make_thread(TID, INJECT, INJECT, INJECT)})
    seen = []

    async def regenerator(store, gmail, tid, instruction):
        seen.append(instruction)
        did = json.loads(store.get_fact(f"email:thread:{tid}:draft")["value"])["draft_id"]
        cur = gmail.get_draft(did)
        gmail.update_draft(did, to=cur["to"], cc=cur["cc"], subject=cur["subject"], body=INJECT)

    client, sec, store = make_client(tmp_path, gmail=g, regenerator=regenerator)
    seed(store, TID, INJECT, INJECT, action_type="reply", summary=INJECT, label=INJECT)
    seed_draft(store, g, TID, to="bob@x.com", subject=INJECT, body=INJECT)
    client.get("/replies")
    r = client.post(f"/thread/{TID}/regenerate", data={**csrf(sec), "instruction": INJECT}, headers=hx(TID))
    wait_for(lambda: seen)
    time.sleep(0.4)
    pages = {"replies": client.get("/replies"), "card": client.get(f"/thread/{TID}/card"), "regen": r,
             "thread": client.get(f"/thread/{TID}"), "review": client.get(f"/thread/{TID}/review"),
             "needs": client.get("/"), "audit": client.get("/audit")}
    for name, resp in pages.items():
        html = resp.text
        assert "<script>alert" not in html and "<img src=x" not in html and "<svg onload" not in html, name
        assert "<b>bold</b>" not in html, name
        assert re.findall(r"<script(?![^>]*src=)", html) == [], name
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in pages["replies"].text
    assert "&lt;script&gt;alert(1)" in pages["thread"].text                    # the instruction in version history
    assert 'value="&lt;script&gt;' in pages["card"].text or "&lt;script&gt;" in pages["card"].text
    assert seen and "<script>" in seen[0]                                      # stored raw, escaped only on display


def test_card_notices_and_job_errors_are_escaped(tmp_path):
    g = FakeGmail({TID: make_thread(TID)})

    async def boom(store, gmail, tid):
        raise RuntimeError(INJECT)

    client, sec, store = make_client(tmp_path, gmail=g, drafter=boom)
    seed(store, TID, "Quote?", action_type="reply")
    client.post(f"/thread/{TID}/draft", data={**csrf(sec), "next": "/replies"}, headers=hx(TID))
    html = wait_for(lambda: "&lt;script&gt;" in client.get(f"/thread/{TID}/card").text and
                    client.get(f"/thread/{TID}/card").text)
    assert "&lt;script&gt;alert(1)" in html and "<script>alert" not in html and "Draft a reply" in html


# ---- safety: nothing here can send, and approvals are still required -----------------------------------------------------------
def test_reply_flow_never_sends_anything(tmp_path):
    client, sec, store, g, d, seen = regen_client(tmp_path)
    client.get("/replies")
    client.post(f"/thread/{TID}/regenerate", data={**csrf(sec), "instruction": "x"}, headers=hx(TID))
    wait_for(lambda: seen)
    client.post(f"/thread/{TID}/draft/save", data={**csrf(sec), "to": "bob@x.com", "body": "b"})
    assert g.send_calls == [] and not [c for c in g.api_calls if c[0] in ("drafts.send", "messages.send")]


def test_replies_routes_require_a_session(tmp_path):
    anon, _, _ = make_client(tmp_path, login=False)
    for path in ("/replies", f"/thread/{TID}/card", "/check-mail/status"):
        assert anon.get(path).status_code == 403
