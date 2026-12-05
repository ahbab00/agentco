"""The sending module must be unreachable from anything an agent can import."""
import ast
from pathlib import Path

import agentco

PKG = Path(agentco.__file__).parent
FORBIDDEN = {"agentco.sender", "agentco.approvals", "agentco.recipients", "agentco.attachments", "agentco.sendcontrol"}
SEND_ATTRS = {"send", "send_message"}


def _module_name(path: Path) -> str:
    parts = list(path.relative_to(PKG.parent).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _imports(path: Path) -> set[str]:
    mod = _module_name(path)
    pkg = mod if path.name == "__init__.py" else mod.rpartition(".")[0]
    out = set()
    for node in ast.walk(ast.parse(path.read_text("utf-8"))):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = pkg.split(".")
                anchor = anchor[: len(anchor) - (node.level - 1)]
                base = ".".join(anchor + ([node.module] if node.module else []))
            out.add(base)
            out |= {f"{base}.{a.name}" for a in node.names}
    return {i for i in out if i.startswith("agentco")}


def _graph() -> dict[str, set[str]]:
    mods = {_module_name(p): p for p in PKG.rglob("*.py")}
    g = {}
    for name, p in mods.items():
        deps = set()
        for imp in _imports(p):
            parts = imp.split(".")  # keep the longest real module prefix
            while parts and ".".join(parts) not in mods:
                parts.pop()
            if parts:
                deps.add(".".join(parts))
        g[name] = deps
    return g


def _reachable(start, g):
    seen, stack = set(), list(start)
    while stack:
        m = stack.pop()
        if m not in seen:
            seen.add(m)
            stack.extend(g.get(m, ()))
    return seen


def test_sender_not_reachable_from_agent_modules():
    g = _graph()
    agents = {m for m in g if m.startswith(("agentco.agents", "agentco.memory", "agentco.eval"))}
    assert agents, "scan found no agent modules (scanner broken?)"
    leaked = {m for m in _reachable(agents, g) if m in FORBIDDEN or m.startswith("agentco.ui")}
    assert leaked == set(), f"agent-side modules can reach: {leaked}"


def test_outreach_writer_cannot_reach_contacts_or_any_send_path():
    """The outreach agent writes text only: it must not reach the outreach store / service (email addresses), the
    contacts table, the approvals or the sender, nor the UI (which can create Gmail drafts)."""
    g = _graph()
    writer = {m for m in g if m.startswith("agentco.agents.outreach")}
    assert "agentco.agents.outreach.writer" in writer
    reach = _reachable(writer, g)
    leaked = {m for m in reach if m in FORBIDDEN or m.startswith(("agentco.ui", "agentco.outreach")) or m == "agentco.contacts"}
    assert leaked == set(), f"the outreach writer can reach: {leaked}"
    assert "agentco.recipients" in _reachable({"agentco.outreach.service"}, g)        # the backend DOES reach the send side


def test_scanner_actually_follows_imports():
    g = _graph()
    assert "agentco.agents.email.gmail_client" in _reachable({"agentco.agents.email.agent"}, g)
    assert "agentco.memory.store" in _reachable({"agentco.agents.email.tools"}, g)
    # and it would catch a leak: the UI really does reach the digest module
    assert "agentco.digest" in _reachable({"agentco.ui.app"}, g)
    assert "agentco.sender" in _reachable({"agentco.ui.app"}, g)        # the backend DOES reach it...
    assert "agentco.approvals" in _reachable({"agentco.sender"}, g)


def test_no_dynamic_imports_in_agent_modules():
    files = list((PKG / "agents").rglob("*.py")) + list((PKG / "memory").rglob("*.py"))
    for p in files:
        src = p.read_text("utf-8")
        assert "importlib.import_module" not in src and "__import__" not in src, p.name
        assert "sender" not in " ".join(_imports(p)), p.name


def test_send_calls_exist_only_in_sender_module():
    offenders = []
    for p in PKG.rglob("*.py"):
        if p.name == "sender.py":
            continue
        for node in ast.walk(ast.parse(p.read_text("utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr in SEND_ATTRS:
                offenders.append(f"{p.relative_to(PKG)}:{node.lineno} .{node.attr}")
    assert offenders == []
