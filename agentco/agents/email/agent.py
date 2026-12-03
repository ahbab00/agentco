"""Email agent: triage (Haiku, no tools) then draft replies (Sonnet, Gmail+memory tools only)."""
from __future__ import annotations

import json
import logging
from datetime import datetime
from importlib import resources

from agentco import config
from agentco.agents.base import run_agent
from agentco.agents.email.gmail_client import GmailClient
from agentco.drafts import clean_instruction
from agentco.agents.email.tools import (SERVER_NAME, build_email_server, build_regenerate_server)
from agentco.agents.email.triage_model import (CATEGORIES, TRIAGE_SCHEMA, needs_draft,
                                                normalize_triage, task_title)
from agentco.memory.store import Memory

log = logging.getLogger("agentco.email")
AGENT = "email"
NL = chr(10)


def _prompt(name: str) -> str:
    return resources.files("agentco.agents.email").joinpath(name).read_text("utf-8")


def _with_owner_settings(text: str) -> str:
    """Fill in the owner's tone and profile from config (AGENTCO_TONE / AGENTCO_PROFILE)."""
    return text.replace("{{TONE}}", config.TONE).replace("{{PROFILE}}", config.PROFILE)


def draft_system_prompt() -> str:
    return _with_owner_settings(_prompt("draft_prompt.md"))


def regenerate_system_prompt() -> str:
    return _with_owner_settings(_prompt("regenerate_prompt.md"))


def build_regenerate_prompt(thread_id: str, instruction: str, current: dict) -> str:
    """The user message for a regeneration. The original email is NOT included here: the agent reads
    it with gmail_read_thread, so it always arrives as tool output (untrusted data)."""
    instr = clean_instruction(instruction) or "(none: write a fresh, better version)"
    return NL.join([
        f"Rewrite the reply draft for thread_id={thread_id}.", "",
        "<owner_instruction>", instr, "</owner_instruction>", "",
        "<current_draft>",
        f"To: {current.get('to', '')}",
        f"Subject: {current.get('subject', '')}", "",
        current.get("body", ""), "</current_draft>"])


def thread_to_prompt(thread: dict) -> str:
    msgs = thread["messages"][-config.MAX_MESSAGES_PER_THREAD:]
    signals = sorted({sig for m in msgs for sig in m.get("bulk_signals", [])})
    parts = [f"Owner's career targets: {config.PROFILE}",
             f"Today's date/time: {datetime.now().astimezone().isoformat(timespec='minutes')}",
             f"Subject: {thread['subject']}",
             f"Bulk-mail signals: {', '.join(signals) if signals else 'none detected'}",
             f"Last message sent by the mailbox owner: {'yes' if thread['last_from_me'] else 'no'}"]
    for m in msgs:
        parts.append(f"--- message ---\nFrom: {m['from']}\nDate: {m['date']}\n\n{m['body']}")
    return "<email_thread>\n" + "\n".join(parts) + "\n</email_thread>\nClassify this thread."


async def classify(thread: dict) -> dict:
    """Haiku call with NO tools. Returns the triage dict."""
    res = await run_agent(
        prompt=thread_to_prompt(thread), system_prompt=_prompt("triage_prompt.md"),
        model=config.TRIAGE_MODEL, schema=TRIAGE_SCHEMA, max_turns=3)
    out = res["structured"]
    if res["is_error"] or not out or out.get("category") not in CATEGORIES:
        raise RuntimeError(f"triage failed: {res['text'][:200]!r}")
    return normalize_triage(out)


async def draft_reply(store: Memory, gmail: GmailClient, thread_id: str) -> str | None:
    """Sonnet call with only Gmail read/draft + memory tools. Returns draft id or None."""
    server, allowed = build_email_server(store, gmail)
    await run_agent(
        prompt=f"Draft a reply for thread_id={thread_id}.",
        system_prompt=draft_system_prompt(), model=config.DRAFT_MODEL,
        mcp_servers={SERVER_NAME: server}, allowed_tools=allowed, max_turns=8)
    fact = store.get_fact(f"email:thread:{thread_id}:draft")
    return json.loads(fact["value"])["draft_id"] if fact else None


async def regenerate_draft(store: Memory, gmail: GmailClient, thread_id: str, instruction: str = "") -> None:
    """Sonnet rewrites the BODY of the thread's existing draft per the owner's instruction.
    Tools: read thread, update draft body, read memory. No send, no new drafts, no recipient changes."""
    fact = store.get_fact(f"email:thread:{thread_id}:draft")
    if not fact:
        raise RuntimeError("this thread has no draft to regenerate")
    draft_id = json.loads(fact["value"])["draft_id"]
    current = gmail.get_draft(draft_id)
    server, allowed = build_regenerate_server(store, gmail)
    res = await run_agent(
        prompt=build_regenerate_prompt(thread_id, instruction, current),
        system_prompt=regenerate_system_prompt(), model=config.DRAFT_MODEL,
        mcp_servers={SERVER_NAME: server}, allowed_tools=allowed, max_turns=8)
    if res["is_error"]:
        raise RuntimeError(f"regeneration failed: {res['text'][:200]!r}")


def _fatal(e: Exception) -> bool:
    """A failure that will hit every thread (Claude / Gmail login expired, no network): stop the run and say so."""
    from agentco import net
    return net.error_kind(e) is not None


async def run_triage(store: Memory, gmail: GmailClient, *, limit: int = 10,
                     dry_run: bool = False, query: str = "in:inbox", progress=None) -> list[dict]:
    """Triage up to `limit` not-yet-processed threads. Idempotent. `progress(done, total)` is called before each
    thread. A login or network failure stops the run with that error instead of skipping every thread."""
    results: list[dict] = []
    todo = []
    for tid in gmail.list_thread_ids(limit=max(limit * 5, 50), query=query):
        if len(todo) >= limit:
            break
        prior = store.get_fact(f"email:thread:{tid}:triage")
        has_draft = store.get_fact(f"email:thread:{tid}:draft") is not None
        if prior and not (needs_draft(normalize_triage(json.loads(prior["value"]))) and not has_draft):
            continue  # fully processed
        todo.append(tid)
    for n, tid in enumerate(todo, start=1):
        if progress:
            progress(n, len(todo))
        prior = store.get_fact(f"email:thread:{tid}:triage")
        thread = gmail.get_thread(tid)
        try:
            triage = normalize_triage(json.loads(prior["value"])) if prior else await classify(thread)
        except Exception as e:
            log.error("thread %s: %s", tid, e)
            if _fatal(e):
                raise
            continue
        row = {"thread_id": tid, "subject": thread["subject"], **triage, "draft_id": None}

        if dry_run:
            row["draft_id"] = "(dry-run: would draft)" if needs_draft(triage) else None
            results.append(row)
            continue

        if not prior:
            store.set_fact(AGENT, f"email:thread:{tid}:triage", {
                **triage, "subject": thread["subject"],
                "from": thread["messages"][-1]["from"]}, source="haiku-triage")
        if needs_draft(triage):
            try:
                row["draft_id"] = await draft_reply(store, gmail, tid)
            except Exception as e:
                log.error("thread %s: drafting failed: %s", tid, e)
                if _fatal(e):
                    raise
        if triage["category"] == "needs_you":
            store.create_task(AGENT, task_title(triage, thread["subject"]),
                              ref=f"email:thread:{tid}",
                              payload={"thread_id": tid, "summary": triage["summary"],
                                       "action_type": triage["action_type"],
                                       "deadline": triage["deadline"],
                                       "urgency": triage["urgency"],
                                       "draft_id": row["draft_id"]})
        log.info("triaged %s -> %s", tid, triage["category"])
        results.append(row)
    return results
