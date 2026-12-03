import asyncio
import csv
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentco import config
from agentco.agents.email.agent import _prompt, thread_to_prompt
from agentco.agents.email.triage_model import normalize_triage, task_title
from agentco.digest import build_groups, group_title, load_items, render_digest
from agentco.eval import _as_thread, consistency_runs, find_flips
from agentco.memory import Memory

CSV = Path(__file__).parent.parent / "eval" / "labeled_emails.csv"
NOW = datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc)


def tri(**kw):
    base = {"category": "needs_you", "action_type": "complete_task", "summary": "s", "deadline": None,
            "urgency": "low", "relevance": "low", "item_type": "", "label": "", "reason": "r"}
    return {**base, **kw}


def seed(store, tid, subject, sender="Internshala <n@internshala.com>", **kw):
    t = normalize_triage(tri(**kw))
    store.set_fact("email", f"email:thread:{tid}:triage", {**t, "subject": subject, "from": sender})
    store.create_task("email", task_title(t, subject), ref=f"email:thread:{tid}",
                      payload={"thread_id": tid, "summary": "s", "draft_id": None})


# ---- 1. mass-mail rule + regression ---------------------------------------------------
def test_prompt_has_mass_mail_rule_and_signals_reach_the_model():
    p = _prompt("triage_prompt.md")
    assert "Mass mail rule" in p and "newsletter_noise EVEN IF" in p and "Kit" in p
    thread = {"subject": "x", "last_from_me": False, "messages": [
        {"from": "a@b.c", "date": "", "body": "hi", "bulk_signals": ["List-Unsubscribe header"]}]}
    out = thread_to_prompt(thread)
    assert "List-Unsubscribe header" in out and config.PROFILE in out


def test_webinar_regression_rows_are_in_eval_csv():
    rows = [r for r in csv.DictReader(CSV.open(encoding="utf-8")) if r["tag"] == "regression-webinar"]
    subjects = {r["subject"] for r in rows}
    assert "ahbab - your login link is here" in subjects and "you can still enter now" in subjects
    assert all(r["label"] == "newsletter_noise" and "List-Unsubscribe" in r["bulk_signals"] for r in rows)


@pytest.mark.skipif(os.getenv("AGENTCO_LIVE") != "1", reason="live model call; set AGENTCO_LIVE=1")
def test_webinar_mailer_is_noise_live():
    from agentco.agents.email.agent import classify
    rows = [r for r in csv.DictReader(CSV.open(encoding="utf-8")) if r["tag"] == "regression-webinar"]
    for r in rows:
        for _ in range(3):
            out = asyncio.run(classify(_as_thread(r)))
            assert out["category"] == "newsletter_noise", (r["subject"], out)


# ---- 2. consistency ---------------------------------------------------------------------
def test_consistency_reports_only_flipping_rows():
    rows = [{"id": "a", "from": "x", "subject": "stable", "body": "b", "label": ""},
            {"id": "b", "from": "x", "subject": "flaky", "body": "b", "label": "newsletter_noise"}]
    calls = {"b": 0}

    async def fake(thread):
        if thread["subject"] == "flaky":
            calls["b"] += 1
            return {"category": "needs_you" if calls["b"] == 2 else "newsletter_noise",
                    "action_type": "attend" if calls["b"] == 2 else "none"}
        return {"category": "fyi", "action_type": "none"}

    res = asyncio.run(consistency_runs(rows, 3, classify_fn=fake))
    flips = find_flips(rows, res)
    assert [f["id"] for f in flips] == ["b"]
    assert flips[0]["category_flip"] and "needs_you" in flips[0]["categories"]


# ---- 3. overdue -------------------------------------------------------------------------
def test_overdue_items_go_under_separate_heading_and_can_be_hidden():
    s = Memory(":memory:")
    seed(s, "1", "Assessment A", urgency="high", deadline="2026-11-25T10:00:00")   # future
    seed(s, "2", "Assessment B", urgency="high", deadline="2026-11-18T10:00:00")   # past
    seed(s, "3", "Call C", sender="C <c@x.com>", urgency="high")                  # no deadline
    out = render_digest(s, now=NOW)
    head, _, overdue = out.partition("Overdue")
    assert head.startswith("2 open item(s)") and "Assessment B" not in head
    assert "Assessment A" in head and "Call C" in head
    assert "Assessment B" in overdue and "[OVERDUE]" in overdue
    assert "[HIGH]" not in overdue
    hidden = render_digest(s, now=NOW, hide_overdue=True)
    assert "Assessment B" not in hidden and "1 overdue item(s) hidden" in hidden


# ---- 4. relevance -----------------------------------------------------------------------
def test_group_line_shows_most_relevant_and_expand_sorts_by_relevance():
    s = Memory(":memory:")
    seed(s, "1", "Interview Invite from Alpha for Sales Internship", relevance="low", label="Alpha - sales",
         item_type="internship interview invite", deadline="2026-11-23T09:00:00")
    seed(s, "2", "Interview Invite from Simpli Intern for ML Internship", relevance="high",
         label="Simpli Intern ML", item_type="internship interview invite", deadline="2026-11-28T09:00:00")
    seed(s, "3", "Interview Invite from Beta for Backend SDE Internship", relevance="medium",
         label="Beta backend SDE", item_type="internship interview invite", deadline="2026-11-24T09:00:00")
    line = render_digest(s, now=NOW).splitlines()[1]
    assert "3x Internshala" in line and "most relevant (high): Simpli Intern ML" in line
    expanded = render_digest(s, expand=True, now=NOW).splitlines()
    order = [x for x in expanded if x.strip().startswith("- [")]
    assert [o.split("]")[0].strip("- [") for o in order] == ["high", "medium", "low"]


def test_relevance_not_shown_when_everything_is_low():
    s = Memory(":memory:")
    for i in range(2):
        seed(s, str(i), f"Thing {i} please", item_type="misc request", label=f"t{i}")
    assert "most relevant" not in render_digest(s, now=NOW)


# ---- 5. group title ---------------------------------------------------------------------
def test_group_title_describes_the_group_not_first_words():
    s = Memory(":memory:")
    for i, subj in enumerate(["Interview Invite from Alpha for X", "Interview Invite from Beta for Y"]):
        seed(s, str(i), subj, item_type="internship interview invite")
    g = build_groups(load_items(s))[0]
    assert group_title(g) == "internship interview invite"
    assert "2x Internshala: internship interview invite" in render_digest(s, now=NOW)


def test_group_title_falls_back_to_subject_prefix_for_legacy_items():
    s = Memory(":memory:")
    seed(s, "1", "Video assessment for A")
    seed(s, "2", "Video assessment for B")
    assert group_title(build_groups(load_items(s))[0]) == "Video assessment for…"
