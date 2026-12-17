"""Lazy tool discovery: the search_tools meta-tool.

The main agent ships only the CORE_TOOLS schemas on every request (see
Agent.__init__); the rest of the registry is offered by name in the system
prompt. search_tools finds them, hands back the full JSON schema so the model
learns the arguments, and promotes the tool onto its own live tool list so the
NEXT step can call it natively. Calling a lazy tool directly also works:
Agent._run_one auto-promotes it (one wasted round-trip at worst).
"""
from __future__ import annotations

import json

from . import Tool

_DESC = (
    "Find tools that are registered but not loaded yet: this agent ships only a "
    "small core tool list; everything else (delegation, browser, git, web, chat, "
    "jobs, memory, skills, media, ...) is discovered here. Describe what you want "
    "to do in plain words; matching tools are returned with their full JSON "
    "schema and become callable right away. Pass name to load one tool exactly."
)

_PARAMS = {
    "type": "object",
    "properties": {
        "query": {"type": "string",
                  "description": "what you want to do, in plain words"},
        "k": {"type": "integer",
              "description": "max tools to return (default 5, max 8)"},
        "name": {"type": "string",
                 "description": "load one tool by its exact name instead of searching"},
    },
    "required": [],
}


def _agent_for(ctx):
    """The Agent instance running this call: ctx.current_agent_id -> the shared
    live index; a worker's forked ctx carries its own id, so each agent
    discovers tools for itself. last_main_agent is the CLI fallback."""
    try:
        aid = getattr(ctx, "current_agent_id", None)
        idx = getattr(ctx, "agent_index", None) or {}
        a = idx.get(aid) if aid is not None else None
        if a is not None:
            return a
    except Exception:
        pass
    return getattr(ctx, "last_main_agent", None)


def _search(args, ctx):
    name = str(args.get("name") or "").strip()
    query = str(args.get("query") or "").strip()
    if not name and not query:
        return "ERROR: pass a query (what you want to do) or an exact name."
    try:
        k = int(args.get("k") or 5)
    except (TypeError, ValueError):
        k = 5
    k = max(1, min(k, 8))
    agent = _agent_for(ctx)
    if agent is None:
        return "ERROR: no live agent to load tools for."
    own = {t.name for t in agent.tools}
    if name:
        cands = [n for n in (name, name.lower()) if n in ctx.registry.tools]
        picked = [ctx.registry.tools[cands[0]]] if cands else []
    else:
        picked = ctx.registry.search(query, k=k, exclude=own | {"search_tools"})
    if not picked:
        return (f"no tool found for {query or name!r}. Still-hidden tools: "
                + ", ".join(sorted(set(getattr(agent, "_lazy", {})) - own)) + ".")
    loaded = agent._promote(picked)
    out = []
    for t in picked:
        line = f"- {t.name}: {' '.join((t.description or '').split())}"
        if t.name in loaded:
            line += "\n  schema: " + json.dumps(
                {"name": t.name, "parameters": t.params}, ensure_ascii=False)
        out.append(line)
    head = ("loaded — callable on your next step"
            if loaded else "already available to you")
    return head + ":\n" + "\n".join(out)


TOOLS = [Tool("search_tools", _DESC, _PARAMS, _search, "read")]
