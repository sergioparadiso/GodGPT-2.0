"""Dynamic tools from configured MCP servers (godgpt/mcp.py client).

Every tool an enabled MCP server advertises becomes a registry Tool named
`mcp_<server>__<tool>`. Listing schemas spawns each server once (handshake +
tools/list, then cached on the instance); calling a tool reuses the live
process. A server that fails never raises into the agent loop — the model
just gets an 'ERROR: ...' string.
"""
from __future__ import annotations

import re
import sys

from . import Tool


def _clean(s: str) -> str:
    return re.sub(r"[^a-z0-9_]", "_", str(s or "").lower())


def _make_tool(server, spec: dict) -> Tool:
    """One MCP tool spec -> registry Tool. server is a factory (lazy: no spawn
    until the tool is actually called or schemas are built)."""
    raw_name = str(spec.get("name") or "").strip()
    tname = f"mcp_{_clean(server.name)}__{_clean(raw_name)}"
    desc = str(spec.get("description") or "").strip()
    description = f"[MCP {server.name}] {desc}"[:600] if desc else f"[MCP {server.name}] {raw_name}"
    schema = spec.get("inputSchema")
    if not isinstance(schema, dict) or schema.get("type") != "object":
        schema = {"type": "object", "properties": {}}
    ann = spec.get("annotations") or {}
    level = "read" if isinstance(ann, dict) and ann.get("readOnlyHint") is True else "write"

    def fn(args, ctx, _srv=server, _raw=raw_name):
        try:
            return _srv.call_tool(_raw, args or {})
        except Exception as e:                       # McpError or anything weirder
            return f"ERROR: {type(e).__name__}: {e}"

    return Tool(tname, description, schema, fn, level)


def mcp_tools(cfg) -> list:
    """Tools from every enabled MCP server; [] when none configured (cheap:
    get_servers only builds handles, the first list_tools spawns + caches)."""
    from ..mcp import get_servers
    out: list = []
    for srv in get_servers(cfg).values():
        try:
            specs = srv.list_tools()
        except Exception as e:
            print(f"[mcp] server {srv.name!r}: tools/list failed: {e}", file=sys.stderr)
            continue
        for spec in specs:
            try:
                out.append(_make_tool(srv, spec))
            except Exception:
                continue
    return out
