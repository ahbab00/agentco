"""Compose agent: writes subject + body from a topic and description. Structured output only.

This module deliberately has NO Gmail import and NO tools: the agent cannot read or change anything
in a mailbox, and it is never given the recipients. The backend (agentco/ui/compose_ops.py)
validates what it returns and creates / updates the Gmail draft itself.
"""
from __future__ import annotations

import logging
from importlib import resources

from agentco import config
from agentco.agents.base import run_agent
from agentco.drafts import clean_instruction

log = logging.getLogger("agentco.compose")
NL = chr(10)

COMPOSE_SCHEMA = {
    "type": "object",
    "properties": {"subject": {"type": "string"}, "body": {"type": "string"}},
    "required": ["subject", "body"],
    "additionalProperties": False,
}


def compose_system_prompt() -> str:
    text = resources.files("agentco.agents.email").joinpath("compose_prompt.md").read_text("utf-8")
    return text.replace("{{TONE}}", config.TONE).replace("{{PROFILE}}", config.PROFILE)


def build_compose_prompt(topic: str, description: str) -> str:
    """User message. Note: NO recipients anywhere in it."""
    return NL.join(["Write the email.", "", "<topic>", topic, "</topic>", "",
                    "<description>", description, "</description>"])


def build_rewrite_prompt(topic: str, description: str, current: dict, instruction: str) -> str:
    instr = clean_instruction(instruction) or "(none: write a fresh, better version)"
    return NL.join([
        "Rewrite the email below following the owner's instruction. Return the full new subject and body.", "",
        "<topic>", topic, "</topic>", "",
        "<description>", description, "</description>", "",
        "<current_email>", f"Subject: {current.get('subject', '')}", "", current.get("body", ""),
        "</current_email>", "",
        "<owner_instruction>", instr, "</owner_instruction>"])


async def _run(prompt: str) -> dict:
    res = await run_agent(prompt=prompt, system_prompt=compose_system_prompt(), model=config.DRAFT_MODEL,
                          schema=COMPOSE_SCHEMA, max_turns=3)          # no tools, no MCP servers
    out = res["structured"]
    if res["is_error"] or not isinstance(out, dict) or "subject" not in out or "body" not in out:
        raise RuntimeError(f"the compose agent returned no usable email: {res['text'][:200]!r}")
    return {"subject": out["subject"], "body": out["body"]}


async def compose_email(topic: str, description: str) -> dict:
    """-> {'subject': str, 'body': str} (NOT yet validated)."""
    return await _run(build_compose_prompt(topic, description))


async def rewrite_email(topic: str, description: str, current: dict, instruction: str) -> dict:
    return await _run(build_rewrite_prompt(topic, description, current, instruction))
