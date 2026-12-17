"""Tool registry.

Lazy tool discovery: CORE_TOOLS names are the tools whose full schemas ride
on EVERY request (cfg.tool_search); the rest is offered by name in the system
prompt and pulled in with the search_tools meta-tool.

A Tool is: name, one-line description (small models read these carefully — keep
them honest), a tiny JSON schema, a level used by the approval policy, and a
callable fn(args, ctx) -> str | dict. Returning a dict {"text", "attachments"}
lets a tool attach media (images) to the conversation.
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass

# id of the tool call running on THIS thread: agent._run_one sets it around
# tool.fn; run_command checks it against POST /api/tool/bg requests.
CALL_ID: ContextVar = ContextVar("godgpt_tool_call_id", default="")

# Always-loaded tool names (see Agent.__init__ and tools/toolsearch.py).
# The everyday loop: see, search, read, run, edit, plan. Everything else
# (task, browser, chat, jobs, git_*, web_*, rag, memory, skills, media,
# ask_user, restart_server) is one search_tools call away.
CORE_TOOLS = ("read_file", "list_dir", "glob_files", "search_text",
              "grep_files", "grep_code", "run_command", "read_image",
              "write_file", "edit_file", "todo", "search_tools")


@dataclass
class Tool:
    name: str
    description: str
    params: dict                    # JSON-schema-ish: {"type":"object","properties":{...},"required":[...]}
    fn: object                      # fn(args: dict, ctx) -> str | {"text": str, "attachments": list}
    level: str = "read"             # read (auto) | write (approval) | shell (approval) | media (approval)


class Registry:
    def __init__(self):
        self.tools: dict[str, Tool] = {}

    def register(self, *tools: Tool):
        for t in tools:
            self.tools[t.name] = t

    def get(self, name: str) -> Tool | None:
        return self.tools.get(name)

    def names(self) -> list[str]:
        return sorted(self.tools)

    def pick(self, names: list[str] | None) -> list[Tool]:
        if names is None:
            return [self.tools[n] for n in self.names()]
        return [self.tools[n] for n in names if n in self.tools]

    def schemas(self, names=None) -> list[dict]:
        """Native function-calling schema list (Ollama and OpenAI accept this
        shape). names=None -> every registered tool, else only those names."""
        tools = (list(self.tools.values()) if names is None
                 else [self.tools[n] for n in names if n in self.tools])
        return [{"type": "function",
                 "function": {"name": t.name, "description": t.description, "parameters": t.params}}
                for t in tools]

    def search(self, query: str, k: int = 5, exclude=None) -> list:
        """Rank tools for a query: name hits beat description hits, then
        alphabetical. Returns Tool objects (best first)."""
        q = str(query or "").lower()
        words = [w for w in q.replace(",", " ").split() if w]
        exclude = set(exclude or ())
        scored = []
        for name, t in self.tools.items():
            if name in exclude:
                continue
            nl = name.lower()
            dl = (t.description or "").lower()
            s = 0
            if q and q in nl:
                s += 6
            for w in words:
                if w in nl:
                    s += 3
                if w in dl:
                    s += 1
            scored.append((-s, name, t))
        scored.sort(key=lambda x: (x[0], x[1]))
        return [t for neg, _n, t in scored[:k] if neg < 0]


def extend_registry(registry, cfg) -> list[str]:
    """Add config-driven tools (MCP server tools) to a built registry.
    Returns the names added; a broken MCP setup can never break the session."""
    added: list[str] = []
    try:
        from .mcp import mcp_tools
        for t in mcp_tools(cfg):
            if t.name in registry.tools:
                continue
            registry.tools[t.name] = t
            added.append(t.name)
    except Exception:
        pass
    return added


def default_registry(cfg=None) -> Registry:
    from . import files, search, shell, todo, task, rag, media as media_tools
    from . import memory as memory_tools
    from . import server as server_tools, git as git_tools, web as web_tools
    from . import skills as skill_tools
    from . import chat as chat_tools
    from . import jobs as jobs_tools
    from . import ask as ask_tools
    from . import browser as browser_tools
    r = Registry()
    from . import toolsearch
    r.register(*files.TOOLS, *search.TOOLS, *shell.TOOLS, *todo.TOOLS, *task.TOOLS,
               *rag.TOOLS, *media_tools.TOOLS, *memory_tools.TOOLS,
               *server_tools.TOOLS, *git_tools.TOOLS, *web_tools.TOOLS,
               *skill_tools.TOOLS, *chat_tools.TOOLS, *jobs_tools.TOOLS,
               *ask_tools.TOOLS, *browser_tools.TOOLS, *toolsearch.TOOLS)
    if cfg is not None:
        extend_registry(r, cfg)
    return r

