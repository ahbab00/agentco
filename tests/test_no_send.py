"""Proves the email agent has no way to send email or touch the machine."""
import ast
import asyncio
from pathlib import Path

import agentco
from agentco.agents.base import BUILTIN_TOOLS, build_options
from agentco.agents.email.gmail_client import GmailClient
from agentco.agents.email.tools import SERVER_NAME, build_email_server
from agentco.memory import Memory

PKG = Path(agentco.__file__).parent


class FakeGmail:
    me = "me@example.com"

    def get_thread(self, tid):
        return {"id": tid, "messages": [], "subject": "", "last_from_me": False}

    def thread_has_draft(self, tid):
        return False

    def create_draft(self, tid, body):
        return "d1"


def _server_and_allowed():
    return build_email_server(Memory(":memory:"), FakeGmail())


def test_allowed_tools_are_exactly_gmail_read_draft_and_memory():
    _, allowed = _server_and_allowed()
    assert sorted(allowed) == sorted(f"mcp__{SERVER_NAME}__{n}" for n in [
        "gmail_read_thread", "gmail_create_draft", "memory_get_fact", "memory_set_note"])
    assert not any("send" in a.lower() for a in allowed)


def test_options_disable_all_builtin_tools():
    server, allowed = _server_and_allowed()
    opts = build_options(system_prompt="x", model="m", mcp_servers={SERVER_NAME: server},
                         allowed_tools=allowed)
    assert opts.tools == []                      # no built-ins exposed
    for t in ("Bash", "Read", "Write", "Edit", "WebFetch", "Task"):
        assert t in opts.disallowed_tools and t in BUILTIN_TOOLS
    assert opts.strict_mcp_config is True
    assert not set(opts.allowed_tools) & set(BUILTIN_TOOLS)
    assert opts.setting_sources == []


def test_triage_run_has_no_tools_at_all():
    opts = build_options(system_prompt="x", model="m")
    assert opts.tools == [] and opts.allowed_tools == [] and opts.mcp_servers == {}


def test_gmail_client_exposes_no_send_method():
    public = [n for n in dir(GmailClient) if not n.startswith("_")]
    assert not [n for n in public if "send" in n.lower()], public


def test_no_gmail_send_api_call_anywhere_in_source():
    """No `.send(` / `.send_message` / drafts().send / messages().send in the codebase."""
    offenders = []
    # Agent-side code only: backend modules (sender/approvals/ui) are covered by
    # tests/test_sender_isolation.py, which proves agents cannot reach them.
    agent_side = (list((PKG / "agents").rglob("*.py")) + list((PKG / "memory").rglob("*.py"))
                  + [PKG / "eval.py", PKG / "drafts.py"])
    for path in agent_side:
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr.lower() in {"send", "send_message", "import_"}:
                offenders.append(f"{path.name}:{node.lineno}.{node.attr}")
            if isinstance(node, ast.FunctionDef) and "send" in node.name.lower():
                offenders.append(f"{path.name}:{node.lineno} def {node.name}")
    assert offenders == []


def test_create_draft_tool_is_idempotent():
    from agentco.agents.email.tools import build_email_tools

    store = Memory(":memory:")
    created = []

    class G(FakeGmail):
        def create_draft(self, tid, body):
            created.append(tid)
            return "d1"

    draft = next(t for t in build_email_tools(store, G()) if t.name == "gmail_create_draft")

    async def go():
        return (await draft.handler({"thread_id": "T1", "body": "hi"}),
                await draft.handler({"thread_id": "T1", "body": "hi again"}))

    r1, r2 = asyncio.run(go())
    assert "Draft created" in r1["content"][0]["text"]
    assert "already exists" in r2["content"][0]["text"]
    assert created == ["T1"]          # only one real draft
    assert store.list_audit()         # and every call was audited
