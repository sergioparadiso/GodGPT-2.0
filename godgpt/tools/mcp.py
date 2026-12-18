"""Dynamic tools from configured MCP servers (godgpt/mcp.py client).

Every tool an enabled MCP server advertises becomes a registry Tool named
`mcp_<server>__<tool>`. Listing schemas spawns each server once (handshake +
tools/list, then cached on the instance); calling a tool reuses the live
process. A server that fails never raises into the agent loop — the model
just gets an 'ERROR: ...' string (with the server's stderr tail under it).

Each Tool carries `_mcp_server` so serve.py can drop exactly the tools of a
server that left the config (see drop_server_tools) when mcp_servers is saved.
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
            out = _srv.call_tool(_raw, args or {})
        except Exception as e:                       # McpError or anything weirder
            return f"ERROR: {type(e).__name__}: {e}"
        if isinstance(out, dict) and out.get("attachments"):
            # the registry's attachment format: hand the media to the agent loop
            # the same way read_image does, or the model never sees the image
            _attach(ctx, out["attachments"])
        return out

    tool = Tool(tname, description, schema, fn, level)
    tool._mcp_server = str(server.name)              # tags for drop_server_tools
    tool._mcp_key = tuple(getattr(server, "key", (str(server.name), "")))
    return tool


def _attach(ctx, attachments) -> None:
    """Queue image attachments on the running agent (ctx.pending_attachments)
    and show them to the user through the UI's media event. Best effort: a ctx
    without the plumbing (a bare call in a test) just skips it."""
    if ctx is None:
        return
    try:
        atts = getattr(ctx, "pending_attachments", None)
        if atts is None:
            atts = ctx.pending_attachments = []
        for a in attachments:
            if isinstance(a, dict) and a.get("type") == "image":
                atts.append(dict(a))
    except Exception:
        pass
    ui = getattr(ctx, "ui", None)
    emit = getattr(ui, "media", None)
    for a in attachments:
        if not (isinstance(a, dict) and a.get("data_url")):
            continue
        try:
            if callable(emit):
                emit(str(a.get("note") or "mcp image"), str(a["data_url"]))
        except Exception:
            pass


def mcp_tools(cfg) -> list:
    """Tools from every enabled MCP server; [] when none configured (cheap:
    get_servers only builds handles, the first list_tools then spawns)."""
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


def mcp_current(cfg) -> dict:
    """{name: McpServer} of the servers whose tools may live in a registry now
    ({} when MCP is unavailable — then nothing is ever dropped)."""
    try:
        from ..mcp import get_servers
        return dict(get_servers(cfg))
    except Exception:
        return {}


def drop_server_tools(registry, cfg) -> list:
    """Remove registry tools that no longer match the config: their server was
    disabled or deleted, OR its command/args/env changed (its Tool still closes
    over the superseded instance, so it must go before extend_registry re-adds
    the same names bound to the fresh process). Returns the dropped names;
    touches only tools tagged by _make_tool, so core/plugin tools are safe."""
    live = mcp_current(cfg)
    keep_names = {_clean(n) for n in live}
    keep_keys = {tuple(getattr(s, "key", ())) for s in live.values()}
    dropped = []
    for name, t in list(registry.tools.items()):
        srv = getattr(t, "_mcp_server", None)
        if srv is None:
            continue                               # core/plugin tool: never touched
        if _clean(srv) not in keep_names:
            pass                                   # server gone / disabled
        elif getattr(t, "_mcp_key", None) is not None \
                and tuple(t._mcp_key) not in keep_keys:
            pass                                   # same name, new launch config
        else:
            continue
        registry.tools.pop(name, None)
        dropped.append(name)
    return sorted(dropped)
