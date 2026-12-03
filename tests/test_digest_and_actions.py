import asyncio
import json
from datetime import datetime, timezone

import agentco.agents.email.agent as agent_mod
from agentco.agents.email.triage_model import (ACTION_LABELS, needs_draft, normalize_triage,
                                               task_title)
from agentco.digest import build_groups, load_items, render_digest, subject_pattern
from agentco.memory import Memory


NOW = datetime(2026, 11, 1, tzinfo=timezone.utc)  # keep digest tests independent of the real date


def tri(category="needs_you", action="reply", deadline=None, urgency="low", **kw):
    return {"category": category, "action_type": action, "summary": "s", "deadline": deadline,
            "urgency": urgency, "reason": "r", **kw}


# ---- action types / drafting ----------------------------------------------------------
def test_only_reply_gets_a_draft():
    assert needs_draft(tri(action="reply"))
    for a in ("complete_task", "attend", "review", "none"):
        assert not needs_draft(tri(action=a))
    assert not needs_draft(tri(category="fyi", action="reply"))  # not needs_you


def test_task_titles_reflect_action():
    assert task_title(tri(action="reply"), "Hi") == "Reply: Hi"
    assert task_title(tri(action="complete_task"), "Video assessment") == "Complete task: Video assessment"
    assert task_title(tri(action="attend"), "Interview") == "Attend: Interview"
    assert set(ACTION_LABELS) == {"reply", "complete_task", "attend", "review", "none"}


def test_normalize_legacy_and_invariants():
    old = normalize_triage({"category": "needs_you", "reply_needed": True})
    assert old["action_type"] == "reply" and old["urgency"] == "low" and old["deadline"] is None
    assert normalize_triage({"category": "needs_you", "reply_needed": False})["action_type"] == "review"
    assert normalize_triage(tri(category="fyi", action="reply"))["action_type"] == "none"


class FakeGmail:
    me = "me@example.com"

    def __init__(self, threads):
        self.threads, self.drafted = threads, []

    def list_thread_ids(self, limit=10, query=""):
        return list(self.threads)

    def get_thread(self, tid):
        return self.threads[tid]

    def thread_has_draft(self, tid):
        return False

    def create_draft(self, tid, body):
        self.drafted.append(tid)
        return "d-" + tid


def _thread(tid, subject, sender):
    return {"id": tid, "subject": subject, "last_from_me": False,
            "messages": [{"from": sender, "date": "", "body": "b"}]}


def test_non_reply_emails_get_no_draft(monkeypatch):
    results = {"T1": tri(action="complete_task", deadline="2026-11-22T08:56:00", urgency="high"),
               "T2": tri(action="reply"), "T3": tri(action="attend")}
    drafts_requested = []

    async def fake_classify(thread):
        return normalize_triage(results[thread["id"]])

    async def fake_draft(store, gmail, tid):
        drafts_requested.append(tid)
        did = gmail.create_draft(tid, "x")
        store.set_fact("email", f"email:thread:{tid}:draft", {"draft_id": did})  # as the real tool does
        return did

    monkeypatch.setattr(agent_mod, "classify", fake_classify)
    monkeypatch.setattr(agent_mod, "draft_reply", fake_draft)
    store = Memory(":memory:")
    gmail = FakeGmail({t: _thread(t, f"Subj {t}", "Jobs <j@x.com>") for t in results})
    asyncio.run(agent_mod.run_triage(store, gmail, limit=10))

    assert drafts_requested == ["T2"] and gmail.drafted == ["T2"]
    titles = {t["ref"]: t["title"] for t in store.list_tasks(owner="email")}
    assert titles["email:thread:T1"].startswith("Complete task:")
    assert titles["email:thread:T3"].startswith("Attend:")
    fact = json.loads(store.get_fact("email:thread:T1:triage")["value"])
    assert fact["deadline"] == "2026-11-22T08:56:00" and fact["urgency"] == "high"

    # re-run is idempotent: nothing reclassified, no second draft
    drafts_requested.clear()
    asyncio.run(agent_mod.run_triage(store, gmail, limit=10))
    assert drafts_requested == [] and gmail.drafted == ["T2"]
    assert len(store.list_tasks(owner="email")) == 3


# ---- digest grouping ------------------------------------------------------------------
def _seed(store, tid, subject, sender, **t):
    triage = normalize_triage(tri(**t))
    store.set_fact("email", f"email:thread:{tid}:triage",
                   {**triage, "subject": subject, "from": sender})
    store.create_task("email", task_title(triage, subject), ref=f"email:thread:{tid}",
                      payload={"thread_id": tid, "summary": "s", "draft_id": None})


def test_digest_groups_similar_threads_and_sorts_by_deadline():
    s = Memory(":memory:")
    ins = "Internshala <noreply@internshala.com>"
    for i in range(24):
        _seed(s, f"I{i}", f"Video assessment for Role {i} at Company {i}", ins,
              action="complete_task", urgency="high",
              deadline=f"2026-11-{22 + i // 12:02d}T{8 + i % 12:02d}:56:00")
    _seed(s, "B1", "Invoice question", "Bob <bob@corp.com>", action="reply",
          urgency="medium", deadline="2026-11-30T10:00:00")
    _seed(s, "C1", "Can we talk?", "Carol <carol@corp.com>", action="reply")  # no deadline

    groups = build_groups(load_items(s))
    assert [len(g.items) for g in groups] == [24, 1, 1]   # 26 threads -> 3 lines
    assert groups[0].earliest_deadline == "2026-11-22T08:56:00"
    assert groups[-1].items[0].thread_id == "C1"           # no deadline sorts last

    text = render_digest(s, now=NOW)
    lines = text.splitlines()
    assert lines[0].startswith("26 open item(s) in 3 group(s)")
    assert len(lines) == 4
    assert "24x Internshala" in lines[1] and "Complete task" in lines[1]
    assert "earliest deadline 22 Nov 08:56" in lines[1]
    assert "Video assessment for" in lines[1]


def test_digest_expand_lists_every_thread():
    s = Memory(":memory:")
    for i in range(3):
        _seed(s, f"X{i}", f"Video assessment {i}", "A <a@x.com>", action="complete_task")
    collapsed = render_digest(s, now=NOW)
    expanded = render_digest(s, expand=True, now=NOW)
    assert len(collapsed.splitlines()) == 2
    assert len(expanded.splitlines()) == 2 + 3 and "thread X0" in expanded


def test_different_senders_or_actions_do_not_group():
    s = Memory(":memory:")
    _seed(s, "1", "Video assessment 1", "A <a@x.com>", action="complete_task")
    _seed(s, "2", "Video assessment 2", "B <b@x.com>", action="complete_task")
    _seed(s, "3", "Video assessment 3", "A <a@x.com>", action="review")
    assert len(build_groups(load_items(s))) == 3


def test_subject_pattern_ignores_digits_and_reply_prefix():
    assert subject_pattern("Re: Video assessment 12 for X") == subject_pattern("Video assessment 99 for Y")
