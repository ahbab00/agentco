"""Memory exposed to agents as MCP tools. Scoped: an agent can only write its own notes."""
from __future__ import annotations

from claude_agent_sdk import tool

from agentco.memory.store import Memory, OwnershipError


def _text(s: str, error: bool = False) -> dict:
    out = {"content": [{"type": "text", "text": s}]}
    if error:
        out["is_error"] = True
    return out


def memory_tools(store: Memory, agent: str, audited):
    """Return SDK tool objects. `audited(name, fn)` wraps a handler with audit logging."""
    note_prefix = f"{agent}:note:"

    async def get_fact(args):
        f = store.get_fact(args["key"])
        return _text(f["value"] if f else "(no such fact)")

    async def set_note(args):
        key = args["key"]
        if not key.startswith(note_prefix):
            return _text(f"Keys must start with {note_prefix!r}", error=True)
        try:
            store.set_fact(agent, key, args["value"], source="agent-note")
        except OwnershipError as e:
            return _text(str(e), error=True)
        return _text("saved")

    return [
        tool("memory_get_fact", "Read a fact from shared memory by exact key.",
             {"key": str})(audited("memory_get_fact", get_fact)),
        tool("memory_set_note", f"Save a note. Key must start with '{note_prefix}'.",
             {"key": str, "value": str})(audited("memory_set_note", set_note)),
    ]
