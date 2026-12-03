"""The email agent's complete tool set: Gmail read/draft + scoped memory. Nothing else."""
from __future__ import annotations

import json

from claude_agent_sdk import create_sdk_mcp_server, tool

from agentco.agents.email.gmail_client import GmailClient
from agentco.memory.mcp_tools import _text, memory_tools
from agentco.memory.store import Memory

AGENT = "email"
SERVER_NAME = "email"


def build_email_server(store: Memory, gmail: GmailClient):
    """Return (mcp_server, allowed_tool_names)."""
    tools = build_email_tools(store, gmail)
    server = create_sdk_mcp_server(name=SERVER_NAME, version="1.0.0", tools=tools)
    return server, [f"mcp__{SERVER_NAME}__{t.name}" for t in tools]


def build_email_tools(store: Memory, gmail: GmailClient) -> list:

    def audited(name, fn):
        async def wrapper(args):
            try:
                out = await fn(args)
            except Exception as e:  # surface to the agent, never crash the run
                store.audit(AGENT, name, args, f"EXC {e}", ok=False)
                return _text(f"{name} failed: {e}", error=True)
            summary = out["content"][0]["text"] if out.get("content") else ""
            store.audit(AGENT, name, args, summary, ok=not out.get("is_error"))
            return out
        return wrapper

    async def read_thread(args):
        t = gmail.get_thread(args["thread_id"])
        return _text(json.dumps(t, ensure_ascii=False))

    async def create_draft(args):
        tid, body = args["thread_id"], args["body"]
        key = f"email:thread:{tid}:draft"
        if store.get_fact(key) or gmail.thread_has_draft(tid):
            return _text("A draft already exists for this thread. Nothing created.")
        draft_id = gmail.create_draft(tid, body)
        store.set_fact(AGENT, key, {"draft_id": draft_id}, source="gmail")
        return _text(f"Draft created (id {draft_id}). It has NOT been sent.")

    return [
        tool("gmail_read_thread", "Read a Gmail thread (all messages, headers, bodies).",
             {"thread_id": str})(audited("gmail_read_thread", read_thread)),
        tool("gmail_create_draft",
             "Create a reply DRAFT on a thread. Does not send. One draft per thread.",
             {"thread_id": str, "body": str})(audited("gmail_create_draft", create_draft)),
        *memory_tools(store, AGENT, audited),
    ]


MAX_BODY = 5000


def build_regenerate_server(store: Memory, gmail: GmailClient):
    """Narrow tool set for rewriting an existing draft's body: read the thread, replace the body,
    read memory. (No create-draft, no recipient changes, and of course no send.)"""
    tools = build_regenerate_tools(store, gmail)
    server = create_sdk_mcp_server(name=SERVER_NAME, version="1.0.0", tools=tools)
    return server, [f"mcp__{SERVER_NAME}__{t.name}" for t in tools]


def build_regenerate_tools(store: Memory, gmail: GmailClient) -> list:
    def audited(name, fn):
        async def wrapper(args):
            try:
                out = await fn(args)
            except Exception as e:
                store.audit(AGENT, name, args, f"EXC {e}", ok=False)
                return _text(f"{name} failed: {e}", error=True)
            store.audit(AGENT, name, {k: (v if k != "body" else f"<{len(v)} chars>") for k, v in args.items()},
                        out["content"][0]["text"] if out.get("content") else "", ok=not out.get("is_error"))
            return out
        return wrapper

    async def read_thread(args):
        return _text(json.dumps(gmail.get_thread(args["thread_id"]), ensure_ascii=False))

    async def update_body(args):
        tid, body = args["thread_id"], (args["body"] or "").replace("\r\n", "\n").strip()
        if not body or len(body) > MAX_BODY:
            return _text(f"body must be 1-{MAX_BODY} characters", error=True)
        fact = store.get_fact(f"email:thread:{tid}:draft")
        if not fact:
            return _text("this thread has no draft to update", error=True)
        if store.conn.execute("SELECT 1 FROM approvals WHERE thread_id=? AND status IN ('pending','sending')",
                              (tid,)).fetchone():
            return _text("a send is pending for this thread; the draft cannot be changed now", error=True)
        draft_id = json.loads(fact["value"])["draft_id"]
        cur = gmail.get_draft(draft_id)
        if cur["thread_id"] != tid:
            return _text("that draft is not in this thread", error=True)
        # Only the BODY changes: to/cc/subject (and threadId, In-Reply-To, References, Bcc, which
        # update_draft carries over) stay exactly as they are.
        gmail.update_draft(draft_id, to=cur["to"], cc=cur["cc"], subject=cur["subject"], body=body)
        return _text("Draft body updated. It has NOT been sent.")

    return [
        tool("gmail_read_thread", "Read a Gmail thread (all messages, headers, bodies).",
             {"thread_id": str})(audited("gmail_read_thread", read_thread)),
        tool("gmail_update_draft_body", "Replace the BODY of this thread's existing reply draft. Recipients, "
             "subject and threading are unchanged. Does not send.",
             {"thread_id": str, "body": str})(audited("gmail_update_draft_body", update_body)),
        *memory_tools(store, AGENT, audited)[:1],      # memory_get_fact only (read-only)
    ]
