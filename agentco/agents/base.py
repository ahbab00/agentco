"""Shared agent runner: one place that locks down what an agent can do."""
from __future__ import annotations

import json
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

# Every Claude Code built-in tool, explicitly denied. `tools=[]` already removes
# them; this list is belt-and-braces and is asserted in tests.
BUILTIN_TOOLS = [
    "Bash", "BashOutput", "KillShell", "Read", "Write", "Edit", "MultiEdit", "NotebookEdit",
    "Glob", "Grep", "WebFetch", "WebSearch", "Task", "Agent", "TodoWrite", "SlashCommand",
    "ExitPlanMode", "Skill",
]


def build_options(*, system_prompt: str, model: str, mcp_servers: dict | None = None,
                  allowed_tools: list[str] | None = None, schema: dict | None = None,
                  max_turns: int = 8) -> ClaudeAgentOptions:
    return ClaudeAgentOptions(
        system_prompt=system_prompt,
        model=model,
        tools=[],                              # no built-in tools at all
        disallowed_tools=list(BUILTIN_TOOLS),  # explicit deny, too
        allowed_tools=list(allowed_tools or []),
        mcp_servers=mcp_servers or {},
        strict_mcp_config=True,                # ignore any MCP config on this machine
        setting_sources=[],                    # don't load user/project settings or CLAUDE.md
        max_turns=max_turns,
        output_format={"type": "json_schema", "schema": schema} if schema else None,
    )


async def run_agent(*, prompt: str, **kwargs: Any) -> dict:
    """Run one agent invocation. Returns {'text','structured','cost','is_error'}."""
    options = build_options(**kwargs)
    result: ResultMessage | None = None
    async for msg in query(prompt=prompt, options=options):
        if isinstance(msg, ResultMessage):
            result = msg
    if result is None:
        raise RuntimeError("agent produced no result")
    structured = getattr(result, "structured_output", None)
    text = getattr(result, "result", "") or ""
    if structured is None and kwargs.get("schema") and text:
        try:
            structured = json.loads(text[text.index("{"): text.rindex("}") + 1])
        except ValueError:
            structured = None
    return {"text": text, "structured": structured,
            "cost": getattr(result, "total_cost_usd", None),
            "is_error": bool(getattr(result, "is_error", False))}
