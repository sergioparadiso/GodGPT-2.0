"""Command/logic helpers extracted from serve.py (behavior-preserving split).

What lives here: the module-level, self-contained server logic that used to sit
between serve.py's imports and `class ServeUI` — the slash-command dispatcher,
chat/session lifecycle (fork/close/inbox), the config read/apply/persist trio,
agent-row/board payloads, the origin/CSRF gate and the run-parking helper. They
were pure functions of their arguments (no access to ServeUI or the HTTP
handler), so they move verbatim; serve.py re-imports every name at module
level, so `from .serve import fork_session` / `serve._apply_config(...)` and
the selftest/dev call sites keep working unchanged.

What still lives in serve.py and why: `ServeUI` (the Agent UI protocol -> SSE
broadcaster these payloads describe), the HTTP request handler class `H` and
`run_server` (the wiring that owns the chats registry, locks and restart
state), plus `_code_watch`/`_code_watcher`/`rs_running` — the dev-mode
auto-restart loop, which keeps a module-global mtime snapshot and only makes
sense next to run_server's restart machinery. Those three are the natural
follow-up candidate (a serve_restart.py), not this module's subject.

This module must never import serve (circular): everything it needs arrives as
arguments, exactly as before.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.request
from pathlib import Path

from .config import _EP_FIELDS

_CFG_LOCK = threading.Lock()   # serializes _apply_config + _persist_config

_PROVIDERS = ("ollama", "openai", "claude-cli", "free")
_TOOL_MODES = ("auto", "native", "prompt")
_SAFETIES = ("ask", "auto", "yolo")
_ROLE_RE = re.compile(r"^[a-z0-9_-]{1,32}$")   # role/profile names in /api/config

def _restart_watchdog(chats: dict, restart_state: dict, deadline: float = 20.0,
                      poll: float = 0.2, on_still_pending=None) -> int:
    """A scheduled restart must not wait forever on a long run in some chat:
    after `deadline` seconds, interrupt every still-busy chat so its worker
    ends the run and the restart proceeds. Returns how many chats were stopped.

    on_still_pending (serve.py passes exit_for_restart): the interrupts only
    reach WORKER runs. If the run slot is held by a NON-worker claim (slash
    command, session ops) ui.busy is true but there is nothing to interrupt,
    and if that claim releases through a path that never exits we would sit in
    restart-pending limbo forever. One-shot delayed check after the stop loop:
    still pending and nothing busy -> take the exit path ourselves (it is
    one-shot, so racing the worker's finally is harmless)."""
    t0 = time.time()
    while restart_state.get("reason") and time.time() - t0 < deadline:
        time.sleep(poll)
    if not restart_state.get("reason"):
        return 0
    n = 0
    for c in list(chats.values()):
        if c["ui"].busy or getattr(c["ui"], "unattended_active", False):
            try:
                c["ui"].info("restart deadline reached — stopping this run now")
            except Exception:
                pass
            c["restart_stop"] = True   # the worker may hand its budget over
            c["ctx"].interrupt.set()
            n += 1
    if on_still_pending is not None:
        def _late_check():
            try:
                if not restart_state.get("reason") or restart_state.get("exiting"):
                    return
                for c in list(chats.values()):
                    if (c["ui"].busy or getattr(c["ui"], "unattended_active", False)
                            or c.get("finishing")):
                        return    # a real run is wrapping up; its finally exits
                threading.Thread(target=on_still_pending, daemon=True).start()
            except Exception:
                pass
        t = threading.Timer(3.0, _late_check)
        t.daemon = True
        t.start()
    return n


def _state_payload(ctx, ui) -> dict:
    """GET /api/state: the header chips + busy/unattended truth. unattended
    lets the webview re-check its box after a restart resumed the autopilot."""
    from .agent import base_endpoint
    ep, ov = base_endpoint(ctx), _active_override(ctx)     # this chat's, not the project's
    # the model that actually served the last request (free router failover):
    # the chip shows this instead of the configured 'auto'/'free' placeholder
    served = None
    actual_ctx = None
    try:
        # the main agent's own record wins (provider_for('main') is a DIFFERENT
        # cached provider: the main agent runs role 'default')
        # a value recorded under another provider/model (the user switched
        # since) is stale: show nothing, the chip falls back to ep.model
        sb, stale = "", False
        cur = (ep.provider, ep.base_url, ep.model)
        try:
            ref = getattr(ui, "agent_ref", None)
            ag = ref() if callable(ref) else None
            if ag is not None:
                sb = str(getattr(ag, "_served_by", "") or "")
                sf = getattr(ag, "_served_for", None)
                if sb and sf is not None and tuple(sf) != cur:
                    sb, stale = "", True
        except Exception:
            sb = ""
        # the fallbacks only describe the free pool, and only its CURRENT pin
        if not sb and not stale and ep.provider == "free":
            sb = str(getattr(ui, "last_served_by", "") or "")
        if not sb and not stale and ep.provider == "free":
            for prov in list((getattr(ctx, "_provs", None) or {}).values()):
                if getattr(getattr(prov, "ep", None), "model", ep.model) != ep.model:
                    continue
                lu = getattr(prov, "last_used", None)
                if lu:
                    sb = f"{lu[0]}/{lu[1]}"
                    break
        served = sb or None
        # for free router: the actual context window is the pool's minimum
        if ep.provider == "free":
            from .free_router import pool_window
            actual_ctx = pool_window(ctx.cfg)
    except Exception:
        pass
    return {"root": str(ctx.root), "safety": ctx.safety, **_think_state(ctx),
            "plan_mode": bool(getattr(ctx, "plan_mode", False)),
            "provider": ep.provider, "base_url": ep.base_url,
            "model": ep.model, "served_by": served, "tool_mode": ep.tool_mode,
            "vision": bool(ep.vision), "busy": ui.busy,
            "unattended": bool(getattr(ui, "unattended_active", False)),
            "swarm": bool(getattr(ui, "swarm_active", False)),
            "stats": ui.snapshot_stats(),
            "tools": ctx.registry.names(),
            # swarm fan-out frames still open (ServeUI.batch_progress): a reload
            # mid-swarm repaints the board from these instead of waiting for the
            # next worker to finish
            "batches": _batches_payload(ui),
            "actual_ctx": actual_ctx,
            "model_override": ov is not None,
            "profile": (ov or {}).get("profile")}


def _batches_payload(ui) -> list:
    """The swarm batches a chat still has in flight (ServeUI.batches); any UI
    without the method — a CLI or test double — simply reports none."""
    try:
        fn = getattr(ui, "batches", None)
        rows = fn() if callable(fn) else []
    except Exception:
        return []
    return rows if isinstance(rows, list) else []


def _roles_payload(cfg) -> dict:
    """cfg.roles for the Settings panel: same shape, but an api_key never leaves
    the server — it becomes has_api_key so the field can say "set" without leaking."""
    out = {}
    for name, over in (getattr(cfg, "roles", {}) or {}).items():
        if not isinstance(over, dict):
            continue
        row = dict(over)
        if "api_key" in row:
            row["has_api_key"] = bool(row.pop("api_key"))
        out[str(name)] = row
    return out


def _free_payload(cfg) -> dict:
    """The free pool's settings for the page. The keys never leave the
    server: only which preset ids have one (free_keys_set)."""
    fk, fa = getattr(cfg, "free_keys", None), getattr(cfg, "free_accounts", None)
    return {"free_keys_set": sorted(str(n) for n, k in fk.items() if k) if isinstance(fk, dict) else [],
            "free_accounts": dict(fa) if isinstance(fa, dict) else {},
            "free_order": list(getattr(cfg, "free_order", None) or []),
            "free_exclude": list(getattr(cfg, "free_exclude", None) or []),
            "free_models": _dict_attr(cfg, "free_models")}


def _config_payload(ctx, ui) -> dict:
    """Everything the Settings panel shows. The api_key itself never leaves
    the server — only has_api_key, so the field can say "set" without leaking."""
    from .config import all_warnings
    cfg = ctx.cfg
    ep = cfg.endpoint
    out = {"ok": True,
           "file": getattr(cfg, "_file", "") or "",
           "provider": ep.provider, "base_url": ep.base_url, "model": ep.model,
           "tool_mode": ep.tool_mode, "vision": bool(ep.vision),
           "has_api_key": bool(ep.api_key),
           "num_ctx": cfg.num_ctx, "max_tokens": cfg.max_tokens,
           "max_steps": cfg.max_steps, "worker_max_steps": cfg.worker_max_steps,
           "resume_session": bool(getattr(cfg, "resume_session", True)),
           "temperature": cfg.temperature, "request_timeout": cfg.request_timeout,
           "keep_alive": cfg.keep_alive, "claude_command": cfg.claude_command,
           "think": _think_level(getattr(cfg, "think", None)),
           "claude_enabled": bool(getattr(cfg, "claude_enabled", False)),
           "self_improve": bool(getattr(cfg, "self_improve", True)),
           "parallel_reads": bool(getattr(cfg, "parallel_reads", True)),
           "orchestrator_model": getattr(cfg, "orchestrator_model", "") or "",
           "auto_rag": bool(getattr(cfg, "auto_rag", True)),
           "max_workers": getattr(cfg, "max_workers", 4),
           "max_delegate_depth": getattr(cfg, "max_delegate_depth", 1),
           "max_total_workers": getattr(cfg, "max_total_workers", 0),
           "worker_roles": getattr(cfg, "worker_roles", {}) or {},
           "mcp_servers": getattr(cfg, "mcp_servers", {}) or {},
           "roles": _roles_payload(cfg),
           "fallback_models": list(getattr(cfg, "fallback_models", []) or []),
           "safety": ctx.safety, "root": str(ctx.root), "busy": ui.busy,
           "warnings": all_warnings(cfg, ctx.root),
           "config_sources": _config_sources(cfg)}
    out.update(_free_payload(cfg))
    try:   # paired phones serving a model: picker names only (pairing.phone_roles)
        from .pairing import phone_roles
        out["phone_models"] = sorted(phone_roles())
    except Exception:
        out["phone_models"] = []
    try:
        from . import profiles
        out.update(profiles.payload(ctx))
    except (OSError, ValueError):
        pass                    # no home directory: the page shows no profiles
    note = getattr(ctx, "_mcp_note", "")   # one-shot: dropped mcp_servers entries
    if note:
        ctx._mcp_note = ""  # type: ignore[attr-defined]
        out["note"] = note
    return out


def _apply_config(ctx, body) -> list:
    """Whitelisted live update of the shared cfg/Ctx (agents fork it by
    reference, so workers feel it too). Returns the keys touched; raises
    ValueError with a human message on anything out of range."""
    # Two-phase: every assignment below (cfg.x = / ep.x = / ctx.x = /
    # setattr) lands in `ops` through _Stage and is applied only after ALL
    # checks passed, so a 400 leaves the live config untouched (e.g.
    # {"api_key": "sk-new", "num_ctx": 5} used to make the key live, then 400).
    ops: list = []

    class _Stage:
        def __init__(self, target):
            object.__setattr__(self, "_t", target)

        def __getattr__(self, k):
            return getattr(object.__getattribute__(self, "_t"), k)

        def __setattr__(self, k, v):
            ops.append((object.__getattribute__(self, "_t"), k, v))

    cfg = _Stage(ctx.cfg)
    ep = _Stage(ctx.cfg.endpoint)
    ctx = _Stage(ctx)
    touched = []

    def need(cond, msg):
        if not cond:
            raise ValueError(msg)

    def num(key):
        v = body[key]
        need(isinstance(v, (int, float)) and not isinstance(v, bool),
             f"{key} must be a number")
        return v

    if "provider" in body:
        v = str(body["provider"] or "").strip()
        need(v in _PROVIDERS, f"provider must be one of {'/'.join(_PROVIDERS)}")
        ep.provider = v
        touched.append("provider")
    if "tool_mode" in body:
        v = str(body["tool_mode"] or "").strip()
        need(v in _TOOL_MODES, f"tool_mode must be one of {'/'.join(_TOOL_MODES)}")
        ep.tool_mode = v
        touched.append("tool_mode")
    for key in ("base_url", "model"):
        if key in body:
            v = str(body[key] or "").strip()
            # model:'' is meaningful: auto = the server's own default model
            need(bool(v) or key == "model"
                 or str(body.get("provider") or ctx.cfg.endpoint.provider) == "free",
                 f"{key} cannot be empty")
            setattr(ep, key, v)
            touched.append(key)
    if "api_key" in body:
        v = str(body["api_key"] or "")
        if v:  # blank means "keep what's set"; clearing is a file edit
            ep.api_key = v
            touched.append("api_key")
    if "vision" in body:
        ep.vision = bool(body["vision"])
        touched.append("vision")
    if "claude_command" in body:
        v = str(body["claude_command"] or "").strip()
        need(bool(v), "claude_command cannot be empty")
        cfg.claude_command = v
        touched.append("claude_command")
    if "claude_enabled" in body:
        cfg.claude_enabled = bool(body["claude_enabled"])
        touched.append("claude_enabled")
    if "safety" in body:
        v = str(body["safety"] or "").strip()
        need(v in _SAFETIES, f"safety must be one of {'/'.join(_SAFETIES)}")
        ctx.safety = v          # live for the running tree…
        cfg.safety = v          # …and for agents created later
        touched.append("safety")
    if "plan_mode" in body:
        ctx.plan_mode = bool(body["plan_mode"])   # read-only research toggle
        touched.append("plan_mode")
    if "num_ctx" in body:
        n = int(num("num_ctx"))
        need(1024 <= n <= 8_000_000, "num_ctx must be between 1024 and 8000000")
        cfg.num_ctx = n
        ep.context = n          # one knob: keep both views in sync (config.load does this)
        touched.append("num_ctx")
    if "max_tokens" in body:
        n = int(num("max_tokens"))
        need(0 <= n <= 1_000_000, "max_tokens must be 0 (server default) .. 1000000")
        cfg.max_tokens = n
        touched.append("max_tokens")
    if "max_steps" in body:
        n = int(num("max_steps"))
        need(1 <= n <= 100_000, "max_steps must be between 1 and 100000")
        cfg.max_steps = n       # the main agent re-reads this at every run()
        touched.append("max_steps")
    if "worker_max_steps" in body:
        n = int(num("worker_max_steps"))
        need(1 <= n <= 100_000, "worker_max_steps must be between 1 and 100000")
        cfg.worker_max_steps = n
        touched.append("worker_max_steps")
    if "max_workers" in body:
        n = int(num("max_workers"))
        need(1 <= n <= 32, "max_workers must be between 1 and 32")
        cfg.max_workers = n
        touched.append("max_workers")
    if "max_delegate_depth" in body:
        n = int(num("max_delegate_depth"))
        need(1 <= n <= 4, "max_delegate_depth must be between 1 and 4")
        cfg.max_delegate_depth = n
        touched.append("max_delegate_depth")
    if "max_total_workers" in body:
        n = int(num("max_total_workers"))
        need(0 <= n <= 256, "max_total_workers must be 0 (unlimited) .. 256")
        cfg.max_total_workers = n
        touched.append("max_total_workers")
    if "resume_session" in body:
        cfg.resume_session = bool(body["resume_session"])
        touched.append("resume_session")
    if "temperature" in body:
        f = float(num("temperature"))
        need(0.0 <= f <= 2.0, "temperature must be between 0 and 2")
        cfg.temperature = f
        touched.append("temperature")
    if "request_timeout" in body:
        f = float(num("request_timeout"))
        need(5 <= f <= 3600, "request_timeout must be between 5 and 3600 seconds")
        cfg.request_timeout = f
        touched.append("request_timeout")
    if "keep_alive" in body:
        v = str(body["keep_alive"] or "").strip()
        need(bool(v), "keep_alive cannot be empty (try 5m, or 0 to free the model at once)")
        cfg.keep_alive = v
        touched.append("keep_alive")
    if "think" in body:
        from .config import parse_think
        lv = parse_think(body["think"])      # ValueError = a 400, like need()
        cfg.think = None if lv == "auto" else lv
        touched.append("think")
    if "self_improve" in body:
        cfg.self_improve = bool(body["self_improve"])
        touched.append("self_improve")
    if "parallel_reads" in body:
        cfg.parallel_reads = bool(body["parallel_reads"])
        touched.append("parallel_reads")
    if "orchestrator_model" in body:
        cfg.orchestrator_model = str(body["orchestrator_model"] or "").strip()
        touched.append("orchestrator_model")
    if "auto_rag" in body:
        cfg.auto_rag = bool(body["auto_rag"])
        touched.append("auto_rag")
    if "roles" in body:
        # role/profile -> partial endpoint overrides; only _EP_FIELDS keys, values
        # stringified, names worker/summarizer/orchestrator or ^[a-z0-9_-]{1,32}$
        v = body["roles"]
        need(isinstance(v, dict), "roles must be an object of role -> fields")
        clean = {}
        for rname, over in v.items():
            rname = str(rname or "").strip()
            need(_ROLE_RE.match(rname) is not None,
                 f"role name {rname!r} must match ^[a-z0-9_-]{{1,32}}$")
            need(isinstance(over, dict), f"role {rname} must be an object")
            one = {}
            old = ctx.cfg.roles.get(rname) if isinstance(ctx.cfg.roles, dict) else None
            if isinstance(old, dict) and "api_key" in old and "api_key" not in over:
                one["api_key"] = old["api_key"]     # never sent to the page: absent = keep
            for k, val in over.items():
                if k == "has_api_key":              # the page echoing _roles_payload
                    continue
                need(k in _EP_FIELDS, f"role {rname}: unknown field {k!r}")
                one[k] = "" if val is None else str(val).strip()
                if k in ("provider", "base_url", "context") and not one[k]:
                    del one[k]                      # blank = as the main model
            if "provider" in one:
                need(_norm_provider(one["provider"]) in _PROVIDERS,
                     f"role {rname}: provider must be one of {'/'.join(_PROVIDERS)}")
            if "context" in one:
                try:
                    n = int(float(one["context"]))
                except (ValueError, OverflowError):
                    n = -1
                need(n == 0 or 1024 <= n <= 8_000_000,
                     f"role {rname}: context must be between 1024 and 8000000 (blank = as the main model)")
            clean[rname] = one
        cfg.roles = clean
        touched.append("roles")
    if "fallback_models" in body:
        v = body["fallback_models"]
        need(isinstance(v, list), "fallback_models must be a list of model ids")
        need(len(v) <= 8, "fallback_models takes at most 8 model ids")
        fm = []
        for m in v:
            m = str(m or "").strip()
            need(bool(m), "fallback_models entries must be non-empty strings")
            fm.append(m)
        cfg.fallback_models = fm
        touched.append("fallback_models")
    if "mcp_servers" in body:
        # MCP servers: {name: {command, args, env, enabled}}. Shallow validation:
        # an entry without a non-empty string command is dropped (the dropped
        # names ride back as a one-shot note in the POST response, see
        # _config_payload) instead of refusing the whole save.
        v = body["mcp_servers"]
        need(isinstance(v, dict), "mcp_servers must be an object of name -> {command, ...}")
        clean, dropped = {}, []
        for sname, spec in v.items():
            sname = str(sname or "").strip()
            if (not sname or not isinstance(spec, dict)
                    or not isinstance(spec.get("command"), str)
                    or not spec["command"].strip()):
                dropped.append(sname or "?")
                continue
            args, env = spec.get("args"), spec.get("env")
            clean[sname] = {
                "command": spec["command"].strip(),
                "args": [str(a) for a in args] if isinstance(args, list) else [],
                "env": {str(k): str(x) for k, x in env.items()} if isinstance(env, dict) else {},
                "enabled": bool(spec.get("enabled", True)),
            }
        cfg.mcp_servers = clean
        ctx._mcp_note = (  # type: ignore[attr-defined]
            "mcp_servers: dropped " + ", ".join(dropped)
            + " (each entry needs a non-empty string command)") if dropped else ""
        touched.append("mcp_servers")
    if any(k in body for k in ("free_keys", "free_accounts", "free_order", "free_exclude", "free_models")):
        # provider 'free': ids must be catalog presets. free_keys/free_accounts
        # merge: {id: 'value'} sets, {id: ''} or null deletes, absent ids stay
        from . import providers as _pv
        known = {p["id"] for p in _pv.catalog()}
        for key in ("free_keys", "free_accounts"):
            if key not in body:
                continue
            v = body[key]
            need(isinstance(v, dict), f"{key} must be an object of preset id -> string")
            old = getattr(ctx.cfg, key, None)
            new = dict(old) if isinstance(old, dict) else {}
            for pid, val in v.items():
                pid = str(pid or "").strip().lower()
                need(pid in known, f"{key}: unknown preset id {pid!r} (see GET /api/providers)")
                need(val is None or isinstance(val, str), f"{key}.{pid} must be a string (or null to remove)")
                val = (val or "").strip()
                if key == "free_accounts" and val:
                    need(_pv._NEED_VAL.fullmatch(val) is not None,
                         f"free_accounts.{pid} must be letters, digits, '-' or '_'")
                if val:
                    new[pid] = val
                else:
                    new.pop(pid, None)
            ops.append((cfg, key, new))   # applied with the rest once every check passed
            touched.append(key)
        for key in ("free_order", "free_exclude"):
            if key not in body:
                continue
            v = body[key]
            need(isinstance(v, list), f"{key} must be a list of preset ids")
            ids = []
            for pid in v:
                need(isinstance(pid, str), f"{key} entries must be preset id strings")
                pid = pid.strip().lower()
                need(pid in known, f"{key}: unknown preset id {pid!r} (see GET /api/providers)")
                if pid not in ids:
                    ids.append(pid)
            ops.append((cfg, key, ids))
            touched.append(key)
        if "free_models" in body:
            # merge per preset: {id: [model ids]} sets that priority, {id: []}
            # or null resets it to the built-in order, absent ids stay
            from .free_router import clean_models
            v = body["free_models"]
            need(isinstance(v, dict), "free_models must be an object of preset id -> list of model ids")
            old = getattr(ctx.cfg, "free_models", None)
            new = {str(k).strip().lower(): list(x) for k, x in old.items()
                   if isinstance(x, list)} if isinstance(old, dict) else {}
            for pid, lst in v.items():
                pid = str(pid or "").strip().lower()
                need(pid in known, f"free_models: unknown preset id {pid!r} (see GET /api/providers)")
                need(lst is None or (isinstance(lst, list) and all(isinstance(x, str) for x in lst)),
                     f"free_models.{pid} must be a list of model id strings (or null to reset)")
                lst = clean_models(lst or [])
                if lst:
                    new[pid] = lst
                else:
                    new.pop(pid, None)
            ops.append((cfg, "free_models", new))
            touched.append("free_models")
    need(touched, "nothing to change")
    for target, k, v in ops:   # every check passed: apply all at once
        setattr(target, k, v)
    return touched


def mcp_status_rows(ctx) -> list:
    """GET /api/mcp body: every configured MCP server, disabled and not-yet-
    started ones included (see godgpt/mcp.status). Never raises."""
    try:
        from . import mcp as _mcp
        return _mcp.status(getattr(ctx, "cfg", None))
    except Exception:
        return []


def mcp_restart(ctx, name: str) -> tuple:
    """(ok, error) for POST /api/mcp/restart: close one server's process; the
    next request spawns it with the CURRENT config (so restarting a server that
    was never started is fine — it simply answers 'not running yet'). An unknown
    name is the real error: the panel must see which names exist."""
    key = str(name or "").strip()
    try:
        from . import mcp as _mcp
        spec = getattr(getattr(ctx, "cfg", None), "mcp_servers", None) or {}
        if isinstance(spec, dict) and key not in spec:
            known = ", ".join(sorted(str(n) for n in spec)) or "(none configured)"
            return False, f"no MCP server {key!r} — configured: {known}"
        return _mcp.restart_server(key)
    except Exception as e:                        # never 500 a settings panel
        return False, f"{type(e).__name__}: {e}"


def mcp_refresh_note(ctx) -> str:
    """The one-shot note _apply_config left after a save that touched
    mcp_servers (dropped / invalid entries); "" when everything was kept.
    Consumes it, so a later GET /api/config does not repeat it."""
    note = str(getattr(ctx, "_mcp_note", "") or "")
    try:
        ctx._mcp_note = ""                        # type: ignore[attr-defined]
    except Exception:
        pass
    return note


def _agent_tools_sync(agent, added: list, dropped: list) -> None:
    """Reflect a registry refresh in an ALREADY BUILT agent: promote the new
    tools into its kit, pull the dropped ones out, rebuild the system prompt.
    Best effort — a mismatch just means the tools land on the agent's next
    rebuild, which is what happened before this existed."""
    if agent is None:
        return
    try:
        reg = getattr(agent.ctx, "registry", None)
        if added and reg is not None:
            agent._promote([reg.tools[n] for n in added if n in getattr(reg, "tools", {})])
        if dropped:
            gone = set(dropped)
            agent.tools = [t for t in agent.tools if t.name not in gone]
            agent.schemas = [s for s in agent.schemas
                             if s.get("function", {}).get("name") not in gone]
            if isinstance(getattr(agent, "_lazy", None), dict):
                for n in gone:
                    agent._lazy.pop(n, None)
        if added or dropped:
            from . import prompt as _prompt
            agent.system = _prompt.build_system(
                agent.ctx, agent.tools, worker=bool(getattr(agent, "worker", False)),
                extra=getattr(agent, "_extra_system", "") or "",
                lazy=getattr(agent, "_lazy", None))
    except Exception:
        pass


_MCP_REBUILD_LOCK = __import__("threading").Lock()   # one registry rebuild at a time
_MCP_REBUILD_GRACE = 3.0     # s a request waits for the rebuild before answering


def refresh_mcp_live(ctx, chats: dict, chats_lock=None, broadcast: bool = True,
                     rebuild: bool = True) -> list:
    """mcp_servers changed (config save, /mcp restart): rebuild EVERY live
    chat's registry — new servers' tools in, removed/disabled servers' tools
    out — sync each chat's built agent, then broadcast the new "mcp" frame and
    return the status rows. Status is read LAST: building a registry spawns the
    servers, so only now do the rows say what is running. One broken chat never
    stops the others.

    rebuild=False is the STATUS-ONLY path (a server reported a failure): no
    registry work at all, because listing tools would spawn the very server
    that just failed and fire this hook again — an endless loop."""
    from .tools import extend_registry
    from .tools.mcp import drop_server_tools

    def _items():
        if chats_lock is not None:
            with chats_lock:
                return list((chats or {}).values())
        return list((chats or {}).values())

    import threading

    def _rebuild():
        for c in _items():
            try:
                cctx = c.get("ctx")
                if cctx is None:
                    continue
                cfg = getattr(cctx, "cfg", None) or getattr(ctx, "cfg", None)
                reg = getattr(cctx, "registry", None)
                if reg is not None:
                    dropped = drop_server_tools(reg, cfg)
                    added = extend_registry(reg, cfg) or []
                    _agent_tools_sync(c.get("state", {}).get("agent"), added, dropped)
            except Exception:
                continue

    def _send(rows):
        for c in _items():
            try:
                cui = c.get("ui")
                if cui is None:
                    continue
                cui.mcp_status(rows)
                cui._broadcast("mcp", {"servers": [dict(r) for r in rows]})
            except Exception:
                continue

    if rebuild:
        # spawn + tools/list may take 30 s per server: the request thread
        # (POST /api/config, /api/mcp/restart) waits a short grace at most.
        # A slow rebuild finishes on its own thread and broadcasts the 'mcp'
        # frame itself, so the panel still turns green when it is ready.
        done = threading.Event()
        late = {"on": False}

        def _bg():
            try:
                with _MCP_REBUILD_LOCK:
                    _rebuild()
            except Exception:
                pass
            finally:
                done.set()
                if late["on"] and broadcast:
                    try:
                        _send(mcp_status_rows(ctx))
                    except Exception:
                        pass

        threading.Thread(target=_bg, name="godgpt-mcp-rebuild", daemon=True).start()
        if not done.wait(_MCP_REBUILD_GRACE):
            late["on"] = True
    rows = mcp_status_rows(ctx)
    if broadcast:
        _send(rows)
    return rows


def mcp_text_status(ctx) -> str:
    """/mcp as plain text: one line per configured server."""
    rows = mcp_status_rows(ctx)
    if not rows:
        return ('no MCP servers configured — add them under "mcp_servers" in '
                "godgpt.json, then /mcp again")
    lines = []
    for r in rows:
        state = "running" if r.get("running") else ("disabled" if not r.get("enabled")
                                                    else "stopped")
        bit = (f"pid {r.get('pid')}, {r.get('tools')} tools, "
               f"{r.get('calls')} calls, {r.get('failures')} failed"
               if r.get("running") else f"{r.get('tools')} tools cached")
        lines.append(f"- {r.get('name')}: {state} ({bit})")
        if r.get("last_error"):
            lines.append(f"    last error: {str(r['last_error'])[:300]}")
        elif r.get("stderr_tail"):
            lines.append("    stderr: " + str(r["stderr_tail"]).splitlines()[-1][:300])
    lines.append("restart one: /mcp restart <name>")
    return "\n".join(lines)


def _quarantine_corrupt(path: str) -> str:
    """Move unparseable config bytes aside to <path>.corrupt.bak so the next
    write can never overwrite them. Windows: another process may hold the
    file for a moment — retry briefly (rag.py's rotation idiom) before
    falling back to a best-effort copy (the refusing caller leaves the
    original in place either way, so the bytes survive a failed rename too).
    Returns the backup path."""
    bak = path + ".corrupt.bak"
    if os.path.exists(bak):     # never overwrite an earlier quarantine
        n = 1
        while os.path.exists(f"{path}.corrupt-{n}.bak"):
            n += 1
        older = f"{path}.corrupt-{n}.bak"
        try:
            os.replace(bak, older)
        except OSError:
            bak = older         # the old one is locked: use the free name
    for _try in range(3):
        try:
            os.replace(path, bak)
            return bak
        except OSError:
            time.sleep(0.05)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as src, \
                open(bak, "w", encoding="utf-8") as dst:
            dst.write(src.read())
    except OSError:
        pass
    return bak


def _load_config_for_merge(path: str, quarantine: bool = True) -> dict:
    """Read the JSON file the persist read-modify-write merges into.
    Missing file (FileNotFoundError ONLY) -> {} (a fresh write is what the
    caller wants). Any other read error (a Windows lock from antivirus or
    another process) is retried briefly, then raises ValueError: treating it
    as "no file" let the caller's write replace the whole file. Read as
    utf-8-sig: a file saved with a BOM is valid JSON, not damage.
    Unparseable (or non-object) JSON raises ValueError: merging into {} and
    writing would silently destroy rag_sources/model/api_key. quarantine=True
    (write paths) first moves the bytes to <path>.corrupt.bak; a read-only
    caller (GET /api/config) passes False — opening Settings must never move
    the user's file."""
    raw, err = None, None
    for _try in range(5):
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                raw = fh.read()
            break
        except FileNotFoundError:
            return {}                  # no file yet: nothing to preserve
        except UnicodeDecodeError:
            raw = ""                   # not text: damaged, handled below
            break
        except OSError as e:
            err = e
            time.sleep(0.1)
    if raw is None:
        raise ValueError(f"cannot read config file {path} ({err}); refusing to overwrite it")
    try:
        loaded = json.loads(raw)
    except ValueError:
        loaded = None
    if not isinstance(loaded, dict):
        if not quarantine:
            raise ValueError(f"config file {path} is not a valid JSON object — "
                             f"fix it; it was left untouched")
        bak = _quarantine_corrupt(path)
        raise ValueError(
            f"config file {path} is not a JSON object — original moved to "
            f"{bak}; refusing to overwrite it")
    return loaded


def trust_folder(ctx, on: bool = True) -> str:
    """/trust and /trust off: may this folder's plugins, hooks, MCP servers and
    pre-approved tools run? Remembered in the USER file. Returns the answer."""
    from .config import all_warnings, folder_trusted, load as _load, trust_key, user_file
    cfg, uf = ctx.cfg, user_file()
    if uf is None:
        return "cannot remember it: no home directory"
    pf = str(getattr(cfg, "_project_file", "") or "")
    with _CFG_LOCK:
        before = all_warnings(cfg, ctx.root)
        u = _load_config_for_merge(str(uf)) if uf.is_file() else {}
        allt = dict(u["project_trust"]) if isinstance(u.get("project_trust"), dict) else {}
        old = dict(allt)
        for key, names in ((trust_key(ctx.root), ("code",)), (trust_key(pf) if pf else "", ("accepted",))):
            t = dict(allt[key]) if isinstance(allt.get(key), dict) else {}
            if on and "code" in names:
                t["code"] = True
            elif not on:
                for n in names:
                    t.pop(n, None)
            if t:
                allt[key] = t
            else:
                allt.pop(key, None)
        if allt != old:
            uf.parent.mkdir(parents=True, exist_ok=True)
            u["project_trust"] = allt
            _write_json(str(uf), u)
        if getattr(cfg, "_layers", None) is not None:
            # only these: a session's /model or /yes is not this command's business
            try:
                new = _load(getattr(cfg, "_config_arg", "") or None, getattr(cfg, "_overrides", None),
                            root=getattr(cfg, "_root_arg", "") or None)
            except SystemExit as e:
                return f"remembered, but re-reading the config failed: {e}"
            dropped = set(cfg.allowed_tools or []) - set(new.allowed_tools or [])
            for a in ("mcp_servers", "claude_command", "allowed_tools", "_blocked",
                      "_untrusted", "_layers"):
                setattr(cfg, a, getattr(new, a, None))
            ctx.session_allow.difference_update(dropped)
            ctx.session_allow.update(cfg.allowed_tools or [])
    if not on:
        return ("this folder is no longer trusted: its hooks are off now, plugins and MCP "
                "servers that already run stop when the server restarts")
    from .plugins import load_into
    from .tools import extend_registry
    ctx.registry._plugins_done = False
    added = extend_registry(ctx.registry, cfg) or []
    if getattr(cfg, "plugins", True):
        added = list(added) + load_into(ctx.registry, ctx.root)
    if not folder_trusted(ctx.root):
        return "could not remember it"
    was = [w for w in before if w not in all_warnings(cfg, ctx.root)]
    return ("this folder is trusted: its plugins, hooks, MCP servers and pre-approved tools may run"
            + (f" (new tools: {', '.join(added)})" if added else "")
            + (". Other open chats get new tools after a restart" if was else "")
            + ". Undo with /trust off")


def _merge_allowed_tools(cfg, added=None) -> str:
    """Persist ONLY allowed_tools (/allow in the CLI and the chat): _persist_config
    would rewrite the whole managed key set from this process's cfg, which in
    a second terminal clobbers a live serve's model/safety/api_key.
    Raises ValueError (after quarantining the bytes) on a corrupt file."""
    from pathlib import Path
    path = str(getattr(cfg, "_file", "") or "")
    if not path:
        try:
            path = str(Path.home() / ".godgpt" / "config.json")
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        except (OSError, RuntimeError):
            return ""
    data = _load_config_for_merge(path)
    cur = list(getattr(cfg, "allowed_tools", []) or [])
    if added is not None and isinstance(data.get("allowed_tools"), list):
        # rules of an untrusted project are not live, but they are not ours to delete
        cur = data["allowed_tools"] + [r for r in added if r not in data["allowed_tools"]]
    pf, uf = str(getattr(cfg, "_project_file", "") or ""), str(getattr(cfg, "_user_file", "") or "")
    if added and pf and uf and _same_path(path, pf) and not _same_path(uf, pf):
        from .config import code_token      # typed by the user: accepted for this project
        _record_trust(uf, pf, "", [], [code_token("allowed_tools", r) for r in added])
    data["allowed_tools"] = cur
    tmp = path + f".{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, path)
    return path


def _managed_values(cfg, safety) -> dict:
    """The managed top-level keys exactly as a save writes them (JSON names,
    config.MANAGED_KEYS). api_key is included raw: callers decide where it goes."""
    import copy   # deep: a before-snapshot must not alias the live roles/mcp dicts
    ep = cfg.endpoint
    return copy.deepcopy({"provider": ep.provider, "base_url": ep.base_url, "model": ep.model,
            "tool_mode": ep.tool_mode, "vision": bool(ep.vision),
            "num_ctx": int(cfg.num_ctx), "context": int(ep.context or cfg.num_ctx),
            "safety": safety, "temperature": cfg.temperature,
            "max_tokens": cfg.max_tokens, "request_timeout": cfg.request_timeout,
            "max_steps": int(cfg.max_steps),
            "worker_max_steps": int(cfg.worker_max_steps),
            "max_workers": int(getattr(cfg, "max_workers", 4)),
            "max_delegate_depth": int(getattr(cfg, "max_delegate_depth", 1)),
            "max_total_workers": int(getattr(cfg, "max_total_workers", 0)),
            "worker_roles": getattr(cfg, "worker_roles", {}) or {},
            "mcp_servers": getattr(cfg, "mcp_servers", {}) or {},
            "resume_session": bool(getattr(cfg, "resume_session", True)),
            "keep_alive": cfg.keep_alive, "claude_command": cfg.claude_command,
            "think": _think_saved(cfg),
            "claude_enabled": bool(getattr(cfg, "claude_enabled", False)),
            "self_improve": bool(getattr(cfg, "self_improve", True)),
            "parallel_reads": bool(getattr(cfg, "parallel_reads", True)),
            "orchestrator_model": getattr(cfg, "orchestrator_model", "") or "",
            "auto_rag": bool(getattr(cfg, "auto_rag", True)),
            "tool_search": bool(getattr(cfg, "tool_search", True)),
            "core_tools": list(getattr(cfg, "core_tools", []) or []),
            "roles": getattr(cfg, "roles", {}) or {},
            "fallback_models": list(getattr(cfg, "fallback_models", []) or []),
            "allowed_tools": list(getattr(cfg, "allowed_tools", []) or []),
            "free_keys": _dict_attr(cfg, "free_keys"),
            "free_accounts": _dict_attr(cfg, "free_accounts"),
            "free_order": list(getattr(cfg, "free_order", None) or []),
            "free_exclude": list(getattr(cfg, "free_exclude", None) or []),
            "free_models": _dict_attr(cfg, "free_models"),
            "api_key": ep.api_key or ""})


def _dict_attr(cfg, name) -> dict:
    v = getattr(cfg, name, None)
    return dict(v) if isinstance(v, dict) else {}


def _write_json(path: str, data: dict) -> None:
    from pathlib import Path
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    # unique tmp name: two concurrent /api/config calls must not interleave
    # into one shared godgpt.json.tmp and os.replace a torn file into place
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def _same_path(a, b) -> bool:
    return bool(a) and bool(b) and (os.path.normcase(os.path.abspath(str(a)))
                                    == os.path.normcase(os.path.abspath(str(b))))


def _config_sources(cfg) -> dict:
    """GET/POST /api/config `config_sources`: which file each managed key comes from."""
    from .config import MANAGED_KEYS
    pf = str(getattr(cfg, "_project_file", "") or "")
    exists = bool(pf) and os.path.isfile(pf)
    layers = getattr(cfg, "_layers", None) or {}
    lay = {k: layers.get(k, "default") for k in MANAGED_KEYS}
    for k in ("roles", "mcp_servers"):        # per-entry keys ('roles.worker')
        for name in layers:
            if name.startswith(k + "."):
                lay[name] = layers[name]
    return {"user_file": str(getattr(cfg, "_user_file", "") or ""),
            "project_file": pf, "project_exists": exists,
            "config_file": str(getattr(cfg, "_config_file", "") or ""),
            "save_default": "project" if exists else "user",
            # started with --config PATH: that one file is everything, there is
            # no project/all-projects choice and saves go back to it
            "isolated": not pf and bool(getattr(cfg, "_config_file", "")),
            "layers": lay}


def _persist_legacy(ctx, pin=()) -> str:
    """Pre-layering save: merge the whole managed set into cfg._file,
    keeping any keys we don't manage (rag_sources, ...). Returns the path,
    or '' when there is no file to write (env-only config)."""
    from pathlib import Path
    cfg = ctx.cfg
    path = str(getattr(cfg, "_file", "") or "")
    if not path:
        # No config file was found at startup (typical for the packaged
        # extension: cwd is the bundled dir, which holds no godgpt.json).
        # Writing nowhere would make Save silently "live only" and every
        # restart would reset the settings — fall back to the user-level
        # file that config.load() also reads from ANY cwd.
        try:
            path = str(Path.home() / ".godgpt" / "config.json")
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        except (OSError, RuntimeError):    # no home dir at all: give up as before
            return ""
        cfg._file = path  # type: ignore[attr-defined]
    # Corrupt JSON raises ValueError here (bytes quarantined to .corrupt.bak)
    # instead of being rewritten with only the managed keys — the old
    # except-pass wiped rag_sources/model/api_key out of the file.
    data = _load_config_for_merge(path)
    out = dict(data)
    vals = _managed_values(cfg, ctx.safety)
    key = vals.pop("api_key")
    fk = vals.pop("free_keys", {})
    out.update(vals)
    if fk or "free_keys" in data:      # secrets: only when there are some (like api_key)
        out["free_keys"] = fk
    if key:
        out["api_key"] = key
    elif "api_key" in pin:              # a profile without a key: blank means none
        out.pop("api_key", None)
    _write_json(path, out)
    return path


def _persist_config(ctx, scope=None) -> str:
    """Save the live config. scope None = the default target cfg._file (the
    project file when it exists, with the project secret rule); 'project' /
    'user' pick the layer. Returns the path written ('' = nowhere)."""
    return _persist_scoped(ctx, scope)["saved_to"]


_DEEP_SAVE = ("roles", "mcp_servers", "worker_roles", "free_keys", "free_accounts")
_ABOVE = {"user": ("project", "config", "env", "cli"), "project": ("config", "env", "cli")}


def _is_secret_field(kind: str, name: str) -> bool:
    from .config import is_secret_key
    return (is_secret_key(name) or (kind == "mcp_servers" and name == "env")
            or kind == "free_keys")      # the whole value of a free_keys entry is the key


def _save_project(cfg, cur, before, base, p, rep, saved, pin=()) -> tuple:
    """Minimal project-file diff; keys in pin are written even when they equal
    the global value. Returns (new project dict, secrets for the user file):
    secrets is {'api_key': str or None, 'roles'/'mcp_servers': {name: {field:
    value}}}, the complete new set of every entry it names (None/{} = none)."""
    out, usec = dict(p), {}

    def changed(k):
        return before is None or k in pin or cur.get(k) != before.get(k)

    for k, v in cur.items():
        if k in _DEEP_SAVE:
            pv = dict(p[k]) if isinstance(p.get(k), dict) else {}
            cv = v if isinstance(v, dict) else {}
            bv = base.get(k) or {}
            prev = (before or {}).get(k) or {}
            full = before is None or k in pin
            names = sorted(set(cv) | set(prev) | (set(bv) | set(pv) if full else set()))
            dirty = False
            for n in names:
                ce = cv.get(n)
                if not full and ce == prev.get(n):
                    continue
                if k in ("roles", "mcp_servers", "free_keys"):
                    usec.setdefault(k, {})[n] = {}
                if ce is None:
                    if n in bv:
                        pv[n] = None          # tombstone: hide the inherited entry
                        dirty = True
                    elif n in pv:
                        pv.pop(n)
                        dirty = True
                    continue
                if k == "free_keys":          # a key never enters the project file
                    if n in pv:
                        pv.pop(n)
                        dirty = True
                    if ce and (ce != bv.get(n) or k in pin):
                        usec[k][n] = ce
                        rep["redirected_secrets"].append(f"{k}.{n}")
                    continue
                if ce == bv.get(n) and n not in pv and k not in pin:
                    continue
                if isinstance(ce, dict) and k in ("roles", "mcp_servers"):
                    ce = dict(ce)
                    old = pv.get(n) if isinstance(pv.get(n), dict) else {}
                    inh = bv.get(n) if isinstance(bv.get(n), dict) else {}
                    for sk in list(ce):
                        if not _is_secret_field(k, sk) or sk in old or not ce[sk]:
                            continue
                        sv = ce.pop(sk)       # inherited back via config.merge_layer
                        if sv != inh.get(sk) or k in pin:
                            usec[k][n][sk] = sv
                            rep["redirected_secrets"].append(f"{k}.{n}.{sk}")
                pv[n] = ce
                dirty = True
                saved.append(f"{k}.{n}")
            if dirty:
                out[k] = pv
            continue
        if not changed(k):
            continue
        if k in p:                            # already overridden here: keep it current
            out[k] = v
            saved.append(k)
        elif k == "api_key":                  # secrets never enter the project file
            own = v != base.get(k) or (k in pin and v)
            usec["api_key"] = v if own else None
            if own and v:
                rep["redirected_secrets"].append("api_key")
        elif v != base.get(k) or k in pin:
            out[k] = v
            saved.append(k)
    return out, usec


def _save_user(cfg, cur, before, u, saved) -> dict:
    """User-file write: today's full managed set, except keys a higher layer
    supplies (project/config/env/cli) unless this save changed them."""
    lay = getattr(cfg, "_layers", None) or {}
    out = dict(u)

    def changed(k):
        return before is None or cur.get(k) != before.get(k)

    for k, v in cur.items():
        own = lay.get(k, "default") in ("default", "user")
        if k in _DEEP_SAVE and not own:
            if not changed(k):
                continue
            m = dict(u[k]) if isinstance(u.get(k), dict) else {}
            cv = v if isinstance(v, dict) else {}
            prev = (before or {}).get(k) or {}
            for n in sorted(set(cv) | set(prev)):
                if before is not None and cv.get(n) == prev.get(n):
                    continue
                if n in cv:
                    m[n] = cv[n]
                else:
                    m.pop(n, None)
                saved.append(f"{k}.{n}")
            out[k] = m
            continue
        if not (own or changed(k)):
            continue
        if k == "api_key" and not v and k not in u:
            continue
        out[k] = v
        if changed(k):
            saved.append(k)
    return out


def _unblock(vals: dict, cfg, skip=()) -> dict:
    """Managed values with everything the project guard took back put as the
    files have it (config._guard_project): a save must not turn a withheld
    key or a refused safety into file edits. A value changed since stays."""
    from .config import MISSING
    for where, (now, raw) in (getattr(cfg, "_blocked", None) or {}).items():
        if where in skip:
            continue
        d = vals
        for k in where[:-1]:
            d = d.get(k) if isinstance(d, dict) else None
        if not isinstance(d, dict) or d.get(where[-1], MISSING) != now:
            continue
        if raw is not MISSING:
            d[where[-1]] = raw
        elif len(where) == 1:
            d[where[-1]] = ""
        else:
            d.pop(where[-1])
    return vals


def _accepted(cfg, cur: dict, before, scope) -> tuple:
    """(safety or '', [origins]) the user just accepted for this project by
    choosing the value: a safety saved to the project, a server address or an
    API key typed in Settings (before=None, a slash command, types neither)."""
    from .config import origin_of
    safety, hosts = "", []
    if before is None:
        return safety, hosts
    if scope == "project" and cur["safety"] != before.get("safety"):
        safety = cur["safety"]

    def typed(a, b):
        return any(a.get(f) and a.get(f) != b.get(f) for f in ("base_url", "api_key"))

    if typed(cur, before):
        hosts.append(origin_of(cur["base_url"]))
    for n, r in (cur.get("roles") or {}).items():
        b = (before.get("roles") or {}).get(n)
        if isinstance(r, dict) and typed(r, b if isinstance(b, dict) else {}):
            hosts.append(origin_of(r.get("base_url") or cur["base_url"]))
    return safety, hosts


def _accepted_code(cfg, cur: dict, before, pf: str) -> list:
    """Tokens for the commands the user just typed in Settings, taken from the
    project file as saved (secrets may have gone to the user file instead)."""
    from .config import code_token
    if before is None:
        return []
    p = _load_config_for_merge(pf)
    out = []
    if cur["claude_command"] != before.get("claude_command") and "claude_command" in p:
        out.append(code_token("claude_command", p["claude_command"]))
    saved = p["mcp_servers"] if isinstance(p.get("mcp_servers"), dict) else {}
    for n, e in (cur.get("mcp_servers") or {}).items():
        if n in saved and e != (before.get("mcp_servers") or {}).get(n):
            out.append(code_token("mcp_servers", n, saved[n]))
    return out


def _record_trust(uf: str, pf: str, safety: str, hosts: list, code=(), pin=False) -> None:
    """Write the acceptance to the USER file, and only when there is news."""
    from .config import trust_key
    u = _load_config_for_merge(uf)
    allt = dict(u["project_trust"]) if isinstance(u.get("project_trust"), dict) else {}
    key = trust_key(pf)
    old = allt[key] if isinstance(allt.get(key), dict) else {}
    t = dict(old)
    if safety == "ask" or (safety == (u.get("safety") or "ask") and not pin):
        t.pop("safety", None)               # back to the user's own: nothing to accept
    elif safety:
        t["safety"] = safety
    if hosts:
        t["hosts"] = sorted(set(t.get("hosts") or []) | set(hosts))
    if code:
        t["accepted"] = sorted(set(t.get("accepted") or []) | set(code))
    if t == old:
        return
    allt[key] = t
    if not t:
        allt.pop(key)
    u["project_trust"] = allt
    _write_json(uf, u)


def _store_secrets(u: dict, pf: str, usec: dict) -> bool:
    """Put one project's keys into the user dict (config.project_secrets).
    They used to overwrite the global key, so saving a key for one project
    changed it for all of them. True when something changed."""
    from .config import project_secrets, trust_key
    old = project_secrets(u, pf)
    new = {k: dict(v) if isinstance(v, dict) else v for k, v in old.items()}
    for k, v in usec.items():
        if k == "api_key":
            new.pop(k, None)
            if v is not None:
                new[k] = v
            continue
        m = new[k] if isinstance(new.get(k), dict) else {}
        for n, secs in v.items():
            m.pop(n, None)
            if secs:
                m[n] = secs
        new[k] = m
        if not m:
            new.pop(k)
    if new == old:
        return False
    alls = dict(u["project_secrets"]) if isinstance(u.get("project_secrets"), dict) else {}
    alls.pop(trust_key(pf), None)
    if new:
        alls[trust_key(pf)] = new
    u["project_secrets"] = alls
    if not alls:
        u.pop("project_secrets")
    return True


def _persist_scoped(ctx, scope=None, before=None, reset_keys=None, pin=()) -> dict:
    """Layer-aware save. scope: None (cfg._file; the project file gets the
    project rule), 'project' or 'user'. before = _managed_values() snapshot
    taken before _apply_config (None = treat every key as changed).
    reset_keys: keys ('model', 'roles.worker', ...) removed from the project
    file. pin: keys written to the project even when nothing changed (a
    profile was chosen). Re-runs the layering afterwards so the live cfg holds the effective
    values. Returns {saved_to, scope, redirected_secrets, still_overridden, reset}."""
    from .config import build_layers
    cfg = ctx.cfg
    if scope not in (None, "", "project", "user"):
        raise ValueError("scope must be 'project' or 'user'")
    scope = scope or None
    reset_keys = [str(k).strip() for k in (reset_keys or []) if str(k or "").strip()]
    uf = str(getattr(cfg, "_user_file", "") or "")
    pf = str(getattr(cfg, "_project_file", "") or "")
    layered = bool(pf) and hasattr(cfg, "_layers")
    if not pf and getattr(cfg, "_config_file", ""):
        scope = None            # --config PATH: the one file there is
    if scope is None and layered and _same_path(getattr(cfg, "_file", ""), pf):
        scope = "project"       # default target is the project file: same secret rule
    if scope and not layered:
        raise ValueError("config was not loaded with layers: no project/user file known")
    if scope and not uf:
        raise ValueError("no home directory: the user config file is unavailable")
    # every refusal must come BEFORE the first write (a half-landed save is
    # worse than none): reset_keys needs layers and a parseable project file
    if reset_keys and not layered:
        raise ValueError("reset_keys needs a layered config (no project file known)")
    if reset_keys:
        _load_config_for_merge(pf)   # malformed -> ValueError, nothing written yet
    rep = {"saved_to": "", "scope": scope or "file", "redirected_secrets": [],
           "still_overridden": [], "reset": []}
    cur = _managed_values(cfg, ctx.safety)
    # a chosen profile is accepted whole: it must still work for this project
    # when the global settings it happens to agree with today change
    took = _accepted(cfg, cur, {} if pin else before, scope) if layered and uf else ("", [])
    # (a refused safety or command is the PROJECT's: it has no business in the user file)
    skip = () if scope == "project" else [
        w for w in (getattr(cfg, "_blocked", None) or {})
        if w[0] in ("safety", "claude_command", "mcp_servers", "allowed_tools")]
    if pin:     # the profile decides these, not what the project file asked for
        skip = [w for w in (getattr(cfg, "_blocked", None) or {}) if w[0] in pin]
    typed, typed_before = cur, before
    cur = _unblock(cur, cfg, skip)
    before = _unblock(before, cfg, skip) if before is not None else None
    any_change = before is None or bool(pin) or any(cur.get(k) != before.get(k) for k in cur)
    saved: list = []
    if any_change and scope is None:
        rep["saved_to"] = _persist_legacy(ctx, pin)
    elif any_change:
        u = _load_config_for_merge(uf)
        p = _load_config_for_merge(pf)
        cf = str(getattr(cfg, "_config_file", "") or "")
        c = (_load_config_for_merge(cf)
             if cf and not _same_path(cf, pf) and not _same_path(cf, uf) else {})
        if scope == "project":
            bcfg, _bl = build_layers([("user", u), ("config", c)], getattr(cfg, "_overrides", None))
            base = _managed_values(bcfg, bcfg.safety)
            out, usec = _save_project(cfg, cur, before, base, p, rep, saved, pin)
            # build the user-file half (the project's keys) BEFORE writing the
            # project file: a load error must not leave half the save on disk
            ud = None
            if usec and _same_path(uf, pf):         # the home folder: one file holds both
                if usec.get("api_key") is not None:
                    out["api_key"] = usec["api_key"]
                for k in ("roles", "mcp_servers"):
                    for n, secs in usec.get(k, {}).items():
                        if secs and isinstance((out.get(k) or {}).get(n), dict):
                            out[k][n] = dict(out[k][n], **secs)
                if usec.get("free_keys"):
                    fk = dict(out["free_keys"]) if isinstance(out.get("free_keys"), dict) else {}
                    for n, sv in usec["free_keys"].items():
                        fk.pop(n, None)
                        if sv:
                            fk[n] = sv
                    out["free_keys"] = fk
            elif usec:
                ud = _load_config_for_merge(uf)
                if not _store_secrets(ud, pf, usec):
                    ud = None
            _write_json(pf, out)
            rep["saved_to"] = pf
            if ud is not None:
                _write_json(uf, ud)
                rep["secrets_saved_to"] = uf
        else:
            _write_json(uf, _save_user(cfg, cur, before, u, saved))
            rep["saved_to"] = uf
    if layered and uf and scope == "project" and any_change:
        took = (*took, _accepted_code(cfg, typed, {} if pin else typed_before, pf))
    if any(took) and not _same_path(uf, pf):
        _record_trust(uf, pf, *took, pin=bool(pin))
        any_change = True       # an accepted value is live only after the re-layering
        rep["saved_to"] = rep["saved_to"] or uf
    if reset_keys:
        if not layered:
            raise ValueError("reset_keys needs a layered config (no project file known)")
        pd = _load_config_for_merge(pf)
        for key in reset_keys:
            if key in pd:
                pd.pop(key)
                if key in ("num_ctx", "context"):
                    pd.pop("context" if key == "num_ctx" else "num_ctx", None)
                rep["reset"].append(key)
            elif "." in key:
                top, n = key.split(".", 1)
                if isinstance(pd.get(top), dict) and n in pd[top]:
                    pd[top] = dict(pd[top])
                    pd[top].pop(n)
                    rep["reset"].append(key)
        if rep["reset"]:
            _write_json(pf, pd)
            rep["saved_to"] = rep["saved_to"] or pf
        # the keys saved for this project go with the settings they belonged to
        gone: dict = {}
        if {"api_key", "base_url", "provider"} & set(reset_keys):
            gone["api_key"] = None
        if uf and not _same_path(uf, pf):
            ud = _load_config_for_merge(uf)
            from .config import project_secrets
            for k in ("roles", "mcp_servers"):
                names = [n for n in (project_secrets(ud, pf).get(k) or {})
                         if k in reset_keys or f"{k}.{n}" in reset_keys]
                if names:
                    gone[k] = {n: {} for n in names}
            if gone and _store_secrets(ud, pf, gone):
                _write_json(uf, ud)
                rep["reset"] += [k for k in ("api_key",) if k in reset_keys and k not in rep["reset"]]
                any_change = True
    if layered and (any_change or rep["reset"]):
        _relayer(ctx, safety=(before is None or bool(took[0])
                              or cur.get("safety") != before.get("safety")
                              or "safety" in rep["reset"]))
        lay = getattr(cfg, "_layers", None) or {}
        above = _ABOVE.get(scope or "", ())
        try:
            p2 = _load_config_for_merge(pf) if scope == "user" else {}
        except ValueError:
            p2 = {}
        for s in saved:
            top, _, n = s.partition(".")
            if lay.get(top) not in above:
                continue
            if n and scope == "user" and lay.get(top) == "project" and not (
                    isinstance(p2.get(top), dict) and n in p2[top]):
                continue                     # project overrides other entries, not this one
            rep["still_overridden"].append(s)
    return rep


def _relayer(ctx, safety: bool = False) -> None:
    """Re-run config.load with the startup arguments and copy the managed
    values into the live cfg in place (agents share it by reference). safety
    only moves when this save touched it: a CLI --yes/--unattended stays."""
    from .config import load as _load, MANAGED_KEYS
    cfg = ctx.cfg
    try:
        new = _load(getattr(cfg, "_config_arg", "") or None, getattr(cfg, "_overrides", None),
                    root=getattr(cfg, "_root_arg", "") or None)
    except SystemExit as e:
        raise ValueError(f"saved, but re-reading the config layers failed: {e}")
    for f in _EP_FIELDS:
        setattr(cfg.endpoint, f, getattr(new.endpoint, f))
    for k in MANAGED_KEYS:
        if k in _EP_FIELDS or k == "safety" or not hasattr(new, k):
            continue
        setattr(cfg, k, getattr(new, k))
    if safety:
        cfg.safety = new.safety
        ctx.safety = new.safety
    for a in ("_file", "_user_file", "_project_file", "_config_file", "_layers",
              "_warnings", "_blocked", "_untrusted"):
        setattr(cfg, a, getattr(new, a, None))


def _list_models(provider: str, base_url: str, api_key: str = "", cfg=None) -> dict:
    """Ask the endpoint itself what it serves: Ollama /api/tags or the
    OpenAI-compatible /v1/models. Never throws — errors come back as {ok:false}."""
    if provider == "free":   # the free hosted pool: no base_url, no HTTP listing
        from . import free_router
        try:
            st = free_router.status(cfg)
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        ready = [s for s in st if s["ready"]]
        return {"ok": True, "models": ["auto"] + [s["id"] for s in ready],
                "detail": [{"id": "auto", "ready": bool(ready),
                            "reason": "" if ready else "no free provider ready (add a key)"}]
                + [{"id": s["id"], "label": s["label"], "ready": s["ready"], "reason": s["reason"],
                    "cooling_s": s["cooling_s"], "models": s.get("models", [])} for s in st]}
    root = str(base_url or "").strip().rstrip("/")
    if not root and provider != "claude-cli":     # the CLI has no server to name
        return {"ok": False, "error": "no base_url set"}
    if provider == "claude-cli":  # no HTTP endpoint; the CLI takes
        # fixed aliases  14 same list llm.list_models returns for it
        from .claude_cli import cli_models
        return {"ok": True, "models": cli_models(None, None)}
    from .llm import USER_AGENT
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    try:
        if provider == "ollama":
            url = root + "/api/tags"
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                        timeout=10) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            names = [str(m.get("name") or m.get("model") or "")
                     for m in data.get("models") or []]
        else:
            from .providers import api_url
            url = api_url(root, "models")
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                        timeout=10) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            names = [str(m.get("id") or "") for m in data.get("data") or []]
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "url": url}
    return {"ok": True, "models": sorted(n for n in names if n), "url": url}


def _models_key(body: dict, ep) -> str:
    """POST /api/models: the key that may go to body['base_url']. The body's
    own api_key; else the preset's env key when the preset's (filled) URL has
    the same origin; else the configured key, only for the configured origin.
    A foreign origin gets no key (no exfiltration through this route)."""
    from . import providers
    from .config import origin_of
    base = str(body.get("base_url") or "").strip()
    key = str(body.get("api_key") or "").strip()
    if key or not base:
        return key
    want = origin_of(base)
    pid = str(body.get("preset") or "").strip()
    p = providers.get(pid) if pid else None
    if p is not None:
        try:
            same = origin_of(providers.fill(p, str(body.get("account_id") or ""))["base_url"]) == want
        except ValueError:
            same = False
        if same and providers.env_key(p):
            return providers.env_key(p)
    cb = str(getattr(ep, "base_url", "") or "").strip()
    if cb and origin_of(cb) == want:
        return str(getattr(ep, "api_key", "") or "")
    return ""


def _create_preset_profiles(items) -> dict:
    """POST /api/providers/profiles: one saved profile per item
    {id, api_key?, model?, account_id?, name?}. Default name 'Free · <label>'."""
    from . import profiles, providers
    if not isinstance(items, list) or not items:
        raise ValueError("items must be a non-empty list")
    if len(items) > 50:
        raise ValueError("at most 50 items")
    created, errors = [], []
    for it in items:
        if not isinstance(it, dict):
            errors.append("each item must be an object")
            continue
        if str(it.get("id") or "").strip().lower() == "free":
            created.append(profiles.FREE_NAME)   # built in: named, never duplicated
            continue
        p = providers.get(it.get("id"))
        if p is None:
            errors.append(f"unknown preset {str(it.get('id'))!r}")
            continue
        try:
            prof = providers.to_profile(p, api_key=str(it.get("api_key") or ""),
                                        model=str(it.get("model") or ""),
                                        account_id=str(it.get("account_id") or ""))
            name = str(it.get("name") or "").strip() or f"Free · {p['label']}"
            created.append(profiles.create_from_preset(name, prof))
        except ValueError as e:
            errors.append(f"{p['id']}: {e}")
    return {"ok": True, "created": created, "errors": errors}


def _providers_payload(cfg) -> dict:
    """GET /api/providers: the presets (never a key) and the free pool's view
    of each: has_free_key (free_keys holds one), free_ready + free_reason."""
    from . import free_router, providers
    st = {s["id"]: s for s in free_router.status(cfg)}
    keys = free_router._map(cfg, "free_keys")
    rows = []
    for p in providers.catalog():
        s = st.get(p["id"]) or {}
        rows.append(dict(providers.public(p), has_free_key=bool(keys.get(p["id"])),
                         free_ready=bool(s.get("ready")), free_reason=str(s.get("reason") or ""),
                         free_cooling_s=int(s.get("cooling_s") or 0)))
    return {"ok": True, "presets": rows, "free_profile": free_router.PROFILE_NAME}


def _rag_preface(ctx, text: str) -> str:
    """Auto-inject project knowledge when RAG is on. preface() self-checks
    enabled/auto/short/repeat and returns the text unchanged when nothing fits,
    so it is always safe to call; RAG problems must never break a run."""
    try:
        from .rag import get_rag
        return get_rag(ctx).preface(text)
    except Exception:
        return text


def _hub_records(ctx) -> list:
    hub = getattr(ctx, "hub", None)  # hub absent if agent.py is older than the contract
    if hub is None:
        return []
    try:
        return list(hub.tree() or [])
    except Exception:
        return []


def _agent_rows(ctx, chat_id=None) -> list:
    """One chat's hub records as wire dicts: transcript stripped, has_transcript
    added; with chat_id (GET /api/agents?session=all) every record is tagged
    with the chat that owns the hub it came from."""
    live = getattr(ctx, "agent_index", None) or {}
    out = []
    for r in _hub_records(ctx):
        d = {k: v for k, v in r.items() if k != "transcript"}
        rid = str(r.get("id"))
        d["has_transcript"] = bool(r.get("transcript")) or (
            rid in live or r.get("id") in live)
        if chat_id is not None:
            d["chat"] = chat_id
        out.append(d)
    return out


def _all_chat_rows(chats) -> list:
    """GET /api/agents?session=all: every chat's hub records in one list,
    each tagged with the chat id it came from (chats: [(cid, chat), ...])."""
    out = []
    for cid, c in chats:
        out.extend(_agent_rows(c["ctx"], chat_id=cid))
    return out



def _drain_inbox(chat: dict) -> list:
    """Pop every message the UI queued mid-run via POST /api/queue."""
    with chat["inbox_lock"]:
        msgs, chat["inbox"] = chat["inbox"], []
    return msgs


def _park_or_start(chat: dict, text: str, restart_pending: bool = False) -> tuple:
    """Server-side landing spot for a message that cannot claim the run slot
    right now — the chat is busy, or a restart is pending. The text rides the
    chat inbox: drained between turns of an unattended run, started as a
    follow-up run when the chat frees, persisted across the restart exit and
    restored after it, handed back to the UI on Stop. Every window sees it
    (board event), which the old client-local 409-queue never did.
    Returns (http_status, payload) shaped for the caller's _send."""
    if chat.get("closed"):
        # close_chat popped this chat from the registry: parking in its inbox
        # would lose the message (the inbox is never drained or persisted again)
        return 404, {"ok": False, "error": "chat closed"}
    ui = chat["ui"]
    if not restart_pending and ui.try_begin():
        chat["run_q"].put((text, None, {}))
        ui.info(f"run: {text[:80]}")
        return 202, {"ok": True, "started": True}
    with chat["inbox_lock"]:
        if chat.get("closed"):
            # close_chat can win the race AFTER the entry check: a message
            # appended now dies with the popped chat (its inbox is never
            # drained or persisted again) — same 404 shape as the entry check.
            return 404, {"ok": False, "error": "chat closed"}
        chat["inbox"].append(text)
        n = len(chat["inbox"])
    ui.board_add("queue", text, chat.get("id", "main"), "inbox")
    return 202, {"ok": True, "inbox": n}


def _release_slot(chat: dict, restart_pending: bool = False,
                  already_released: bool = False) -> None:
    """Free a run slot claimed OUTSIDE the worker (session/new, session/open,
    close_chat on main, slash commands) and hand on whatever arrived while it
    was held. A bare busy=False stranded a /steer (stored, answered 202) or a
    /api/queue message (parked in the inbox) until some later run's finally.
    Mirrors the worker's own hand-off: the stored steer claims the slot
    first, then each inbox message claims it or stays parked for the run that
    did. With a restart pending nothing starts: the inbox is persisted before
    the exit and replayed by the new server.

    already_released=True: the caller ALREADY freed the slot itself (e.g. the
    slash path's final() sets busy=False before broadcasting done). The
    unconditional end_in_run()/busy=False below then races: a /api/run or
    queued message claiming the slot in between gets its claim AND its
    _in_run flag wiped, letting a second run start on the same agent. Skip
    the release and only drain/hand on."""
    ui = chat["ui"]
    if not already_released:
        end = getattr(ui, "end_in_run", None)
        if end is not None:
            end()
        ui.busy = False
    lock = chat.get("steer_lock")
    state = chat.get("state")
    st = None
    if lock is not None and isinstance(state, dict):
        with lock:
            st, state["steer"] = state.get("steer"), None
    if st is not None:
        if (not restart_pending or "inbox_lock" not in chat) and ui.try_begin():
            ui.info(f"steer: {str(st[0])[:80]}")
            chat["run_q"].put(st)
        else:
            # A MEDIA steer must not fall into the text-only inbox: the
            # attachment would vanish (serve.py's worker finally has the same
            # park-back for its hand-off). Park the FULL tuple in the empty
            # slot instead - the run that owns the busy chat drains it in its
            # own finally. Restart-pending keeps the lossy text path: the
            # process is about to os._exit and only the inbox is persisted.
            parked = False
            if (st[1] is not None and not restart_pending
                    and lock is not None and isinstance(state, dict)):
                with lock:
                    if state.get("steer") is None:
                        state["steer"] = st
                        parked = True
            if not parked:
                with chat["inbox_lock"]:
                    chat["inbox"].append(st[0])
    if restart_pending:
        # A NON-worker claim (slash command, session op) releasing while a
        # restart is pending: the watchdog's interrupt only reaches worker
        # runs, and no worker finally will fire for this chat — without this
        # hand-off the server would sit in restart-pending limbo forever.
        # chat["restart_handoff"] is serve.py's closure (absent on fake/test
        # chats); it exits once nothing anywhere is busy (one-shot, race-safe).
        h = chat.get("restart_handoff")
        if h is not None:
            try:
                h()
            except Exception:
                pass
        return
    if "inbox_lock" not in chat:
        return
    for m in _drain_inbox(chat):
        if ui.try_begin():
            ui.info(f"queued message starts a follow-up run: {m[:60]}")
            chat["run_q"].put((m, None, {}))
        else:
            with chat["inbox_lock"]:
                chat["inbox"].append(m)


_LAST_CHAT_MS = [0]


def _new_chat_id(chats: dict) -> str:
    """Collision-safe side-chat id (caller holds chats_lock). Ids stay
    p<digits> (startup restore matches ^session-(p\\d+)\\.jsonl$), but the
    millisecond stamp is forced strictly increasing per process, so two
    requests in the same ms (the claimed id is only registered later,
    outside the lock) can no longer compute the same id."""
    ms = max(int(time.time() * 1000), _LAST_CHAT_MS[0] + 1)
    while f"p{ms % 100000000}" in chats:
        ms += 1
    _LAST_CHAT_MS[0] = ms
    return f"p{ms % 100000000}"


def _inbox_path(root, cid: str):
    from pathlib import Path
    name = "inbox.json" if cid == "main" else f"inbox-{cid}.json"
    return Path(root) / ".godgpt" / name


def _persist_inboxes(root, chats: dict) -> None:
    """The inbox lives in memory, but os._exit for a restart does not drain
    it — a message the user queued mid-run ("don't restart!") died with the
    process. Write every non-empty inbox to disk before any exit path.
    A write failure (disk full, AV lock) must not block the exit, but it must
    not be silent either: those messages die with the process, so every chat
    that could not be written announces how many are at risk."""
    import json as _json
    import os as _os
    for cid, c in list(chats.items()):
        with c["inbox_lock"]:
            msgs = list(c["inbox"])
        p = _inbox_path(root, cid)
        try:
            if msgs:
                p.parent.mkdir(parents=True, exist_ok=True)
                tmp = p.with_name(p.name + ".tmp")
                tmp.write_text(_json.dumps(msgs, ensure_ascii=False), encoding="utf-8")
                _os.replace(tmp, p)
            elif p.exists():
                p.unlink()
        except OSError as e:
            if msgs:
                # loud, never fatal: the exit proceeds and these messages die
                try:
                    c["ui"].error(f"{len(msgs)} queued message(s) could NOT be saved "
                                  f"before the restart ({e.__class__.__name__}: {e}) — "
                                  "they will be lost when the server restarts")
                except Exception:
                    pass


def _restore_inboxes(root, chats: dict) -> list:
    """Hand back the inboxes persisted before the last exit: idle chats get a
    follow-up run (the message would have started one before the restart);
    busy ones keep them in the inbox for that run's between-turns drain."""
    import json as _json
    started = []
    for cid, c in list(chats.items()):
        p = _inbox_path(root, cid)
        try:
            msgs = _json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        msgs = [str(m) for m in msgs if str(m).strip()] if isinstance(msgs, list) else []
        if not msgs:
            try:
                p.unlink()
            except OSError:
                pass
            continue
        with c["inbox_lock"]:
            c["inbox"].extend(msgs)
        if c["ui"].try_begin():
            with c["inbox_lock"]:
                first = c["inbox"].pop(0)
            c["ui"].info(f"queued message restored across the restart: {first[:60]}")
            c["run_q"].put((first, None, {}))
            started.append(cid)
        # only drop the on-disk copy once the messages are safely in memory;
        # a crash between read and delivery must not lose them
        try:
            p.unlink()
        except OSError:
            pass
    return started


def _say_refusal(text: str, inst, rec) -> str:
    """Why /api/agent/say must refuse, or '' to deliver. A finished WORKER is
    throwaway (its inbox never drains again); main persists across runs, so
    say-to-main between turns still works."""
    if not str(text or "").strip():
        return "empty"
    if inst is None or not hasattr(inst, "say"):
        return "agent is not live (finished agents keep their report; talk to the main agent instead)"
    if (getattr(inst, "worker", False) and rec is not None
            and str(rec.get("status")) not in ("running", "idle")):
        return "agent is not live (finished agents keep their report; talk to the main agent instead)"
    return ""


def _live_plan(cctx) -> list:
    """ctx.todo items that still need work — a fully done/failed checklist is
    history, not a plan worth re-pinning to a fresh view or a new run."""
    items = [t for t in (getattr(cctx, "todo", None) or []) if isinstance(t, dict)]
    return items if any(str(t.get("status") or "pending") not in ("done", "failed")
                        for t in items) else []


def _forget_run(cctx, keep_main: bool = False) -> None:
    """The chat moves to another conversation (new/open session, /clear, main
    reset): its plan and finished workers belong to the old one. Left in place
    the next run re-pins the old checklist and the strip lists old workers."""
    cctx.todo = []
    forget = getattr(getattr(cctx, "hub", None), "forget", None)
    if forget is not None:
        forget(keep_main=keep_main)
    try:
        cctx.ui.plan([], False)   # unpin it in every open window
    except Exception:
        pass
    try:
        with cctx.ui._lock:
            del cctx.ui.board[:]  # GET /api/board replays it to the Board tab
    except Exception:
        pass
    try:
        # every open window drops the old conversation's worker strip/board
        # and refetches /api/agents (core.js handles 'agents_reset')
        cid = str(getattr(cctx, "session_name", None) or "main")
        cctx.ui._broadcast("agents_reset", {"type": "agents_reset", "chat": cid})
    except Exception:
        pass


_SERVE_PORT: int | None = None   # the port this process serves on


def set_serve_port(port) -> None:
    """Pin the port the origin allowlist accepts (call it from run_server
    with srv.server_address[1] once the socket is bound — the selftest's
    ephemeral port 0 cannot be resolved from argv/config). Until called,
    _serve_port() resolves it the same way cli.py's --serve site does."""
    global _SERVE_PORT
    try:
        _SERVE_PORT = int(port)
    except (TypeError, ValueError):
        pass


def _serve_port() -> int:
    """The port this server is on, cached after the first call. The pinned
    one wins; otherwise the same resolution as cli.py's --serve site
    (--port flag > cfg.port > 8712): sys.argv is authoritative in the real
    deployment (the extension always launches `--serve --port N`, see
    extension.ts), the config file covers a manual `python -m godgpt
    --serve`. This module must not import serve, so the port cannot be
    threaded through from run_server's arguments here."""
    global _SERVE_PORT
    if _SERVE_PORT:
        return _SERVE_PORT
    port, root = 0, ""
    argv = [str(a) for a in sys.argv]
    for i, a in enumerate(argv):
        try:
            if a == "--port" and i + 1 < len(argv):
                port = int(argv[i + 1])
            elif a.startswith("--port="):
                port = int(a.split("=", 1)[1])
        except ValueError:
            pass
        if a == "--root" and i + 1 < len(argv):
            root = argv[i + 1]
        elif a.startswith("--root="):
            root = a.split("=", 1)[1]
    if not port:
        try:
            from .config import load as _load
            port = int(getattr(_load(root=root or None), "port", 0) or 0)
        except (Exception, SystemExit):
            port = 0   # unreadable config: fall back to the default below
    port = port or 8712
    _SERVE_PORT = port
    return port


def _origin_allowed(origin) -> bool:
    """The ONE allowlist for who may talk to this server: the extension
    webview and localhost pages. NOT a blanket "*": this server has no auth
    and holds an API key — a random website the user visits must neither READ
    /api/config (CORS) nor DRIVE /api/run (CSRF gate below). _cors() and
    do_POST both call this, so the two rules can never drift apart."""
    # Strict parse, not a prefix test: startswith("http://localhost") also
    # admitted http://localhost.evil.com and http://localhost@evil.com.
    origin = str(origin or "").strip()
    if not origin:
        return False
    try:
        from urllib.parse import urlsplit
        u = urlsplit(origin)
        scheme = (u.scheme or "").lower()
        if scheme == "vscode-webview":
            return origin.lower().startswith("vscode-webview://")
        if scheme not in ("http", "https"):
            return False
        host = (u.hostname or "").lower()
        u.port  # raises ValueError on a malformed port
    except ValueError:
        return False
    # Any-port was wrong: a random local dev server or a web page the
    # user visits (http://localhost:3000) passed this gate and could then
    # drive /api/run — an agent with shell and file tools is local code
    # execution by webpage. Only THIS server's own port may talk to it.
    # Dev harness escape hatch (UI probes serve the host page from a second
    # local port): GODGPT_DEV_ANY_LOCALHOST=1 restores any-localhost. Never
    # set it in the extension/production launch path.
    if os.environ.get("GODGPT_DEV_ANY_LOCALHOST") == "1" and \
            host in ("localhost", "127.0.0.1", "::1"):
        return True
    if host not in ("localhost", "127.0.0.1", "::1"):
        return False
    # a bare http://localhost origin carries no port: the scheme default
    port = u.port or (443 if scheme == "https" else 80)
    return port == _serve_port() or port in _EXTRA_PORTS


_EXTRA_PORTS: set = set()   # other loopback listeners of THIS process (the phone hub)


def allow_origin_port(port) -> None:
    """A second listener of this same process (serve.py's phone hub on
    cfg.phone_port): its own page's Origin is as trusted as the main one."""
    try:
        _EXTRA_PORTS.add(int(port))
    except (TypeError, ValueError):
        pass


def post_origin_blocked(origin) -> bool:
    """CSRF gate for every mutating POST: CORS only stops a page from READING
    the response — the request itself still runs, and a text/plain cross-origin
    POST reaches us with no preflight at all, so any website could drive
    /api/run. Refuse a request whose Origin header names a foreign site.
    No Origin header (curl, scripts, native clients) = allowed: only browsers
    send it, and a non-allowlisted browser page has no business here.
    Module-level so the selftest covers it without a socket."""
    o = str(origin or "").strip()
    return bool(o) and not _origin_allowed(o)


# --- remote access (phone page) ----------------------------------------------
# The server has no auth and its tools run shell commands, so a request from
# ANY other machine needs the remote token — reads included: /api/config holds
# the API key and curl ignores CORS. Loopback clients (the extension, scripts on
# this PC) are unchanged. The token lives in ~/.godgpt/remote_token; delete the
# file to rotate it (every phone has to open the new link once).

REMOTE_COOKIE = "godgpt_t"


def remote_token_file():
    from .config import user_file
    f = user_file()
    return f.with_name("remote_token") if f is not None else None


def remote_token(create: bool = True) -> str:
    """The token phones must present; made on first use when create=True.
    '' = none (no home dir, or create=False and no file yet)."""
    import secrets
    f = remote_token_file()
    if f is None:
        return ""
    try:
        t = f.read_text(encoding="utf-8").strip()
        if len(t) >= 16:
            return t
    except OSError:
        pass
    if not create:
        return ""
    t = secrets.token_urlsafe(24)
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(t + "\n", encoding="utf-8")
    except OSError:
        return ""
    return t


# ---- phone login: user + password instead of the token link -----------------
# ~/.godgpt/phone_login.json holds {user, salt, hash, iterations}: a salted
# PBKDF2-SHA256 hash, never the password. A right login gets the same
# HttpOnly cookie the token link sets (the cookie IS the remote token).

_PBKDF2_ITERS = 300_000


def phone_login_file():
    f = remote_token_file()
    return f.with_name("phone_login.json") if f is not None else None


def phone_login_configured() -> bool:
    f = phone_login_file()
    try:
        d = json.loads(f.read_text(encoding="utf-8")) if f is not None else {}
    except (OSError, ValueError):
        return False
    return bool(isinstance(d, dict) and d.get("user") and d.get("hash") and d.get("salt"))


def set_phone_login(user: str, password: str) -> str:
    """Store the phone login; returns the file written. ValueError on a bad
    user name or a password under 8 characters."""
    import hashlib
    import secrets
    user = str(user or "").strip()
    if not user or len(user) > 64 or not user.isprintable():
        raise ValueError("the user name must be 1-64 printable characters")
    if len(password or "") < 8:
        raise ValueError("the password must be at least 8 characters")
    salt = secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ITERS)
    f = phone_login_file()
    if f is None:
        raise ValueError("no home folder to save the login in")
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(json.dumps({"user": user, "salt": salt.hex(), "hash": h.hex(),
                               "iterations": _PBKDF2_ITERS}), encoding="utf-8")
    os.replace(tmp, f)
    return str(f)


def check_phone_login(user: str, password: str) -> bool:
    """Constant-time check of a login attempt against phone_login.json. The
    hash is computed even for a wrong user name (no timing hint)."""
    import hashlib
    import hmac
    f = phone_login_file()
    try:
        d = json.loads(f.read_text(encoding="utf-8")) if f is not None else {}
        salt = bytes.fromhex(str(d["salt"]))
        want = bytes.fromhex(str(d["hash"]))
        iters = int(d.get("iterations") or _PBKDF2_ITERS)
        stored_user = str(d["user"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    got = hashlib.pbkdf2_hmac("sha256", str(password or "").encode("utf-8"), salt, iters)
    ok_user = hmac.compare_digest(str(user or "").strip().encode("utf-8"), stored_user.encode("utf-8"))
    ok_pass = hmac.compare_digest(got, want)
    return ok_user and ok_pass


class LoginLimiter:
    """Slows password guessing down. Every login arrives through the same
    loopback proxy (tailscale serve), so one shared counter: after 5 wrong
    attempts each further try must wait 30s, doubling up to 15 minutes. A
    right login resets it."""

    def __init__(self, free: int = 5, base: float = 30.0, cap: float = 900.0):
        self.free, self.base, self.cap = free, base, cap
        self.fails, self.until = 0, 0.0
        self.lock = threading.Lock()

    def wait(self) -> float:
        with self.lock:
            return max(0.0, self.until - time.time())

    def failed(self) -> None:
        with self.lock:
            self.fails += 1
            if self.fails >= self.free:
                d = min(self.cap, self.base * 2 ** (self.fails - self.free))
                self.until = time.time() + d

    def ok(self) -> None:
        with self.lock:
            self.fails, self.until = 0, 0.0


def is_loopback(addr) -> bool:
    """A client address on this machine (127.0.0.0/8, ::1, ::ffff:127.x)."""
    import ipaddress
    try:
        ip = ipaddress.ip_address(str(addr or "").split("%", 1)[0])
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def request_token(headers, query: dict) -> str:
    """The token a request carries: the page's cookie, an Authorization:
    Bearer header (scripts), or ?t= (the link printed at startup)."""
    for part in str(headers.get("Cookie") or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == REMOTE_COOKIE and v:
            return v.strip()
    auth = str(headers.get("Authorization") or "")
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip()
    return str((query.get("t") or [""])[0]).strip()


def token_ok(given: str, token: str) -> bool:
    import hmac
    return bool(token) and bool(given) and hmac.compare_digest(
        given.encode("utf-8"), token.encode("utf-8"))


_PROXY_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "Forwarded", "X-Real-Ip",
                  "Tailscale-User-Login", "Tailscale-User-Name")


def proxied(headers) -> bool:
    """A request a local reverse proxy forwarded (tailscale serve, nginx, …):
    it arrives from 127.0.0.1 but comes from another machine, so it must
    carry the token like any remote request. A plain local client (the
    extension, curl) never sends these headers; a fake one only makes its
    own request stricter."""
    return any(headers.get(h) for h in _PROXY_HEADERS)


def same_host_origin(origin, host_header) -> bool:
    """The page's own origin (http(s)://<Host header>). Only ever trusted on a
    request that ALSO carried a valid remote token — on its own a Host header
    is attacker-chosen (DNS rebinding)."""
    o = str(origin or "").strip().lower()
    h = str(host_header or "").strip().lower()
    return bool(h) and o in ("http://" + h, "https://" + h)


def lan_hosts(host: str) -> list:
    """Addresses a phone could reach this server on: the bound address, or
    every local IPv4 when bound to all interfaces (Tailscale's 100.x first:
    reachable away from home)."""
    import socket
    if host not in ("0.0.0.0", "::", ""):
        return [host]
    hs = []
    try:
        hs = socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))      # no packet is sent: picks the LAN route
        hs.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    hs = [h for h in dict.fromkeys(hs) if not h.startswith("127.")]
    hs.sort(key=lambda h: (not h.startswith("100."), h))
    return hs


def remote_urls(host: str, port: int, token: str, scheme: str = "http") -> list:
    """Links to print at startup for the phone page (see lan_hosts)."""
    fmt = lambda h: f"[{h}]" if ":" in h else h
    return [f"{scheme}://{fmt(h)}:{port}/m?t={token}" for h in lan_hosts(host)]


# --- phone over HTTPS (self-signed) ------------------------------------------
# Chrome hands the microphone only to a secure context: https, or http on
# localhost. A phone opening http://<lan-ip> gets getUserMedia refused no
# matter what the site permission says. A self-signed cert fixes that: the
# phone shows a one-time warning (Advanced -> continue), then the mic works.

def phone_cert_files() -> tuple:
    """(cert.pem, key.pem) under ~/.godgpt/phone_tls/; (None, None) without a
    writable home config dir."""
    from .config import user_file
    f = user_file()
    if f is None:
        return None, None
    d = f.with_name("phone_tls")
    return d / "cert.pem", d / "key.pem"


def _write_phone_cert(cert_pem, key_pem, hosts) -> bool:
    """Self-signed cert valid for every address in `hosts` (plus localhost and
    this machine's name). False = cryptography missing or folder unwritable."""
    import datetime
    import ipaddress
    import socket
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "GodGPT phone")])
        san = [x509.DNSName("localhost"), x509.DNSName(socket.gethostname())]
        for h in sorted(str(x) for x in hosts if str(x)):
            try:
                san.append(x509.IPAddress(ipaddress.ip_address(h)))
            except ValueError:
                san.append(x509.DNSName(h))
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder()
                .subject_name(name).issuer_name(name)
                .public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - datetime.timedelta(days=1))
                .not_valid_after(now + datetime.timedelta(days=825))
                .add_extension(x509.SubjectAlternativeName(san), critical=False)
                .sign(key, hashes.SHA256()))
        cert_pem.parent.mkdir(parents=True, exist_ok=True)
        cert_pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_pem.write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
        return True
    except Exception:
        return False


def phone_ssl_context(hosts=()):
    """TLS context for the phone server, backed by a self-signed cert under
    ~/.godgpt/phone_tls/ (made on first use, renewed when it stops covering
    every address in `hosts` or expires within 30 days).
    None = TLS unavailable: the caller keeps serving plain http."""
    import datetime
    import ssl
    cert_pem, key_pem = phone_cert_files()
    if cert_pem is None:
        return None
    want = {str(h) for h in hosts if str(h)}

    def usable():
        try:
            from cryptography import x509
            cert = x509.load_pem_x509_certificate(cert_pem.read_bytes())
            if cert.not_valid_after_utc < datetime.datetime.now(
                    datetime.timezone.utc) + datetime.timedelta(days=30):
                return False
            san = cert.extensions.get_extension_for_class(
                x509.SubjectAlternativeName).value
            return want <= {str(v.value) for v in san}
        except Exception:
            return False

    if not (cert_pem.exists() and key_pem.exists() and usable()):
        if not _write_phone_cert(cert_pem, key_pem, want | {"127.0.0.1", "localhost"}):
            return None
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert_pem), str(key_pem))
        return ctx
    except (OSError, ValueError):
        return None


# --- phone: folders the page may switch to ----------------------------------
# Only folders the user named: "folders" in the config (a "<dir>/*" entry
# means every subfolder of <dir>) plus the ones a server ran in recently.
# The phone picks from this list; it cannot send an arbitrary path.

_RECENT_MAX = 12


def _recent_file():
    from .config import user_file
    f = user_file()
    return f.with_name("recent_folders.json") if f is not None else None


def _norm(p) -> str:
    try:
        return os.path.normcase(str(Path(str(p)).expanduser().resolve()))
    except (OSError, RuntimeError, ValueError):
        return ""

def _temp_prefixes() -> tuple:
    """The OS temp dir(s). A server root under one of these is a throwaway
    sandbox (a self-test run, a restart preflight boot), not a folder the
    phone should ever be offered. Overridable so the self-test, which lives
    in a temp dir itself, can still exercise the recent list."""
    import tempfile
    out = []
    for d in (tempfile.gettempdir(), os.environ.get("TEMP"), os.environ.get("TMP")):
        n = _norm(d) if d else ""
        if n:
            out.append(n if n.endswith(os.sep) else n + os.sep)
    return tuple(dict.fromkeys(out))


def _is_temp_root(p) -> bool:
    n = _norm(p)
    return bool(n) and any((n + os.sep).startswith(pre) for pre in _temp_prefixes())


def recent_folders() -> list:
    f = _recent_file()
    try:
        got = json.loads(f.read_text(encoding="utf-8")) if f is not None and f.exists() else []
    except (OSError, ValueError):
        return []
    return [str(x) for x in got if isinstance(x, str)] if isinstance(got, list) else []


def note_recent_folder(root, front: bool = True) -> None:
    """Remember a folder a server ran in (newest first; front=False only
    adds it at the end when it is new). Never raises."""
    f = _recent_file()
    if f is None:
        return
    try:
        cur = str(Path(str(root)).expanduser().resolve())
        if _is_temp_root(cur):
            return                   # throwaway sandbox: never becomes a choice
        old = recent_folders()
        rest = [r for r in old if _norm(r) != os.path.normcase(cur)]
        if not front and len(rest) < len(old):
            return                       # already known: keep its place
        keep = [cur] + rest if front else rest + [cur]
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(keep[:_RECENT_MAX], indent=1), encoding="utf-8")
    except (OSError, RuntimeError, ValueError):
        pass


def local_servers(skip_port: int = 0, ports=range(8712, 8720)) -> list:
    """GodGPT servers running on this PC right now (the extension's, other
    phone servers): [{port, root}]. Probed in parallel over loopback with no
    Origin header, like any local client; a closed port answers at once.
    The extension's 8712-8719 window only: the phone port (8720) is skipped
    because a phone hub there answers /api/state for whatever folder it is
    attached to, which would list a hub as a server (and chain proxies)."""
    import urllib.request as _ur
    found, lock = [], threading.Lock()

    def probe(p):
        try:
            with _ur.urlopen(f"http://127.0.0.1:{p}/health", timeout=0.6) as r:
                if json.loads(r.read() or b"{}").get("app") != "godgpt":
                    return
            with _ur.urlopen(f"http://127.0.0.1:{p}/api/state", timeout=2) as r:
                root = str(json.loads(r.read() or b"{}").get("root") or "")
        except Exception:
            return
        if root:
            with lock:
                found.append({"port": p, "root": root})

    ts = [threading.Thread(target=probe, args=(p,), daemon=True)
          for p in ports if p != skip_port]
    for t in ts:
        t.start()
    for t in ts:
        t.join(3)
    return sorted(found, key=lambda x: x["port"])


def folder_choices(cfg, current, running=None, home=None) -> list:
    """[{path, name, current, source, port?}] the phone may switch to:
    this server's own folder (home), folders a GodGPT server runs in right
    now (port = attach to it), the "folders" config list ("<dir>/*" = every
    subfolder), and folders GodGPT ran in before. Existing dirs only."""
    out, seen = [], {}
    cur = _norm(current)

    def add(p, source, port=0):
        if len(out) >= 300:
            return
        try:
            rp = Path(str(p)).expanduser().resolve()
            if not rp.is_dir():
                return
        except (OSError, RuntimeError, ValueError):
            return
        key = os.path.normcase(str(rp))
        if key in seen:
            if port and not seen[key].get("port") and seen[key]["source"] != "home":
                seen[key]["port"] = port
            return
        row = {"path": str(rp), "name": rp.name or str(rp), "current": key == cur,
               "source": source}
        if port:
            row["port"] = port
        seen[key] = row
        out.append(row)

    if home:
        add(home, "home")
    for r in (running or []):
        note_recent_folder(r["root"], front=False)   # still listed after it stops
        add(r["root"], "running", int(r["port"]))
    for entry in (getattr(cfg, "folders", None) or []):
        s = str(entry or "").strip()
        if s.endswith(("/*", "\\*")):
            base = Path(s[:-2]).expanduser()
            try:
                subs = sorted((d for d in base.iterdir()
                               if d.is_dir() and not d.name.startswith((".", "$"))),
                              key=lambda d: d.name.lower())
            except OSError:
                subs = []
            for d in subs:
                add(d, "config")
        elif s:
            add(s, "config")
    for r in recent_folders():
        if not _is_temp_root(r):     # drop sandboxes an older build recorded
            add(r, "recent")
    return out


# --- phone over Tailscale -----------------------------------------------------
# `tailscale serve` forwards the tailnet name to the loopback server: no
# firewall rule, nothing listening on the LAN, reachable only by the user's
# own devices (and every request still needs the token — see proxied()).

def free_serve_port(ports=range(8712, 8720)) -> int:
    """First port of the extension's scan window nothing listens on (0 = none):
    a server started there is found by a VS Code window opening that folder."""
    import socket
    for p in ports:
        s = socket.socket()
        s.settimeout(0.3)
        try:
            if s.connect_ex(("127.0.0.1", p)) != 0:
                return p
        finally:
            s.close()
    return 0


def spawn_folder_server(root: str, port: int):
    """Start `python -m godgpt --serve --root <root> --port <port>` in the
    background, a child of this server (the phone asked for a folder no
    GodGPT runs in). Same interpreter and package as this process; output
    goes to ~/.godgpt/phone-servers.log. Returns the Popen."""
    import subprocess
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    env = dict(os.environ)
    env.pop("GODGPT_SUPERVISED", None)   # nobody respawns it on a restart exit code
    env[PHONE_PARENT_ENV] = str(os.getpid())   # it stops itself once idle (start_idle_exit)
    env["PYTHONPATH"] = pkg_parent + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    log_dir = Path.home() / ".godgpt"
    log_dir.mkdir(parents=True, exist_ok=True)
    log = open(log_dir / "phone-servers.log", "ab")
    try:
        log.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} start {root} on {port}\n".encode())
        log.flush()
        return subprocess.Popen(
            [sys.executable, "-m", "godgpt", "--serve", "--host", "127.0.0.1",
             "--port", str(port), "--root", root],
            cwd=pkg_parent, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    finally:
        log.close()   # the child holds its own handle


# A folder server the phone hub started has no window of its own: nobody
# stops it when the phone moves on or the hub's server goes away, so it
# stops itself once idle (no request, no open stream, no running turn).
PHONE_PARENT_ENV = "GODGPT_PHONE_PARENT"   # pid of the server that spawned it
IDLE_EXIT_S = 30 * 60          # idle this long: nobody uses it any more
ORPHAN_IDLE_EXIT_S = 2 * 60    # ... much sooner once the spawning server is gone


def pid_alive(pid) -> bool:
    """Whether process `pid` still runs (unknown = True). Never os.kill(pid, 0)
    on Windows: there it TERMINATES the process."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.OpenProcess.restype = wintypes.HANDLE
            k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            k.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
            k.CloseHandle.argtypes = (wintypes.HANDLE,)
            h = k.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return ctypes.get_last_error() == 5   # access denied: it exists
            try:
                code = wintypes.DWORD()
                if not k.GetExitCodeProcess(h, ctypes.byref(code)):
                    return True
                return code.value == 259   # STILL_ACTIVE
            finally:
                k.CloseHandle(h)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True   # EPERM: it exists, it is just not ours
    return True


def idle_exit_due(idle_s: float, busy: bool, clients: int, parent_alive: bool,
                  limit: float = IDLE_EXIT_S, orphan_limit: float = ORPHAN_IDLE_EXIT_S) -> bool:
    """True when a phone-spawned folder server should stop itself: nothing
    runs, no page streams from it, and no request came for `limit` seconds
    (`orphan_limit` once the server that spawned it is gone)."""
    if busy or clients > 0:
        return False
    return idle_s >= (limit if parent_alive else orphan_limit)


def start_idle_exit(activity, on_exit, parent_pid, poll: float = 15.0,
                    limit: float = IDLE_EXIT_S, orphan_limit: float = ORPHAN_IDLE_EXIT_S):
    """Daemon thread: every `poll` s ask activity() -> (idle_s, busy, clients)
    and call on_exit(reason) once idle_exit_due() says so. Returns the thread."""
    def loop():
        while True:
            time.sleep(poll)
            try:
                idle_s, busy, clients = activity()
                alive = pid_alive(parent_pid)
                if idle_exit_due(idle_s, busy, clients, alive, limit, orphan_limit):
                    on_exit(f"idle {int(idle_s)}s" + ("" if alive else ", spawning server gone"))
                    return
            except Exception:
                pass

    t = threading.Thread(target=loop, daemon=True, name="godgpt-idle-exit")
    t.start()
    return t


def tailscale_exe() -> str:
    import shutil
    exe = shutil.which("tailscale")
    if exe:
        return exe
    for c in (r"C:\Program Files\Tailscale\tailscale.exe",
              "/Applications/Tailscale.app/Contents/MacOS/Tailscale"):
        if os.path.exists(c):
            return c
    return ""


def _ts_json(exe, *args):
    import subprocess
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        r = subprocess.run([exe, *args, "--json"], capture_output=True, timeout=10, **kw)
        return json.loads(r.stdout.decode("utf-8", "replace") or "null")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def tailscale_phone(port: int) -> tuple:
    """(base_url, setup_hint) for reaching a loopback server on `port` from
    the user's tailnet. base_url '' = Tailscale missing or logged out;
    setup_hint '' = `tailscale serve` already forwards this port here."""
    exe = tailscale_exe()
    if not exe:
        return "", "Tailscale was not found: install it on this PC and on the phone"
    st = _ts_json(exe, "status") or {}
    dns = str(((st.get("Self") or {}).get("DNSName")) or "").rstrip(".")
    if not dns:
        return "", "Tailscale is not connected on this PC (run: tailscale up)"
    target = f"http://127.0.0.1:{port}"
    sv = _ts_json(exe, "serve", "status") or {}
    ok = False
    for hp, web in (sv.get("Web") or {}).items():
        if str(hp).endswith(f":{port}"):
            for h in (web.get("Handlers") or {}).values():
                prox = str((h or {}).get("Proxy") or "").rstrip("/")
                if prox in (target, f"http://localhost:{port}", f"127.0.0.1:{port}", str(port)):
                    ok = True
    # the scheme of the serve handler lives in TCP.<port> (keys HTTP/HTTPS)
    https = bool(((sv.get("TCP") or {}).get(str(port)) or {}).get("HTTPS"))
    if ok and not https:
        # an http-only handler: the phone mic needs https (secure context)
        hint = (f'upgrade it for the microphone (one-time, persists): "{exe}" serve '
                f'--bg --https={port} {target}')
    elif ok:
        hint = ""
    else:
        hint = (f'one-time setup, it persists: "{exe}" serve --bg --https={port} {target}')
    return f"{'https' if https else 'http'}://{dns}:{port}", hint


def close_chat(chats: dict, chats_lock, cid: str,
               restart_pending: bool = False) -> tuple[int, dict]:
    """Close one chat; returns (http_status, payload) so the handler is just
    _send(*result) and the selftest can cover every branch without HTTP.
    A side chat leaves the registry and its worker retires on the None
    sentinel. 'main' cannot leave — its id is the default target of _chat()
    and of old clients, and its ServeUI may have live SSE subscribers — so
    closing main means RESET: archive the conversation like a side chat and
    drop the agent, so the next run builds a fresh Agent that finds nothing
    to resume (the file moved). Same lever as /api/session/new."""
    with chats_lock:
        c = chats.get(cid)
        n = len(chats)
    if c is None:
        return 404, {"ok": False, "error": "no such chat"}
    if getattr(c["ui"], "unattended_active", False):
        return 409, {"ok": False, "error": "chat is busy"}
    # Claim the run slot BEFORE touching anything (the race close_chat always
    # documented, now closed for BOTH branches): a /api/run landing between a
    # bare busy check and the archive executes on the agent we drop, and its
    # _persist re-creates the file we moved — the closed conversation
    # resurrects on the next restart. try_begin also sets busy, so the webview
    # keeps showing the chat as busy until the reset/pop is done.
    if not c["ui"].try_begin():
        return 409, {"ok": False, "error": "chat is busy"}
    try:
        if cid == "main":
            if n <= 1:
                return 409, {"ok": False, "error": "cannot close the only chat"}
            try:
                from .agent import archive_session
                archived = archive_session(c["ctx"])
            except OSError as e:
                return 500, {"ok": False, "error": f"could not archive: {e}"}
            # The conversation lives ONLY in state["agent"].msgs (agent.py); the
            # worker rebuilds the Agent on the next run and hydrates it from the
            # session file, which archive_session just moved — so dropping the
            # agent + peek cache is the full reset. Registry entry, run_q and
            # ServeUI stay alive on purpose.
            _wlog_rotate(c["ui"], archived)   # its worker log follows the archive
            c["state"]["agent"] = None
            c["state"]["opts"] = None
            _forget_run(c["ctx"])   # a fresh main must not re-pin the archived run's plan
            with c["steer_lock"]:
                c["state"]["steer"] = None
            c.pop("peek", None)   # stale title/count cache of the archived file
            try:
                c["ui"].note("main chat reset" +
                             (f" — previous conversation archived to {archived}" if archived else ""))
            except Exception:
                pass
            return 200, {"ok": True, "reset": True, "archived": archived}
        # Side chat: pop, then send the None sentinel; the worker retires
        # on it. The pop only removes the registry entry: the ServeUI
        # outlives it through any live SSE subscriber, and that subscriber
        # needs a terminal event (below). The claimed slot stays claimed
        # on purpose — the chat left the registry, so no other reader
        # consults its busy flag.
        c["closed"] = True   # worker skips any run already sitting in the queue
        # Background jobs outlive the chat's turn (daemon threads + OS
        # processes); closing the chat must not leak them. Signal every
        # running job to cancel and give it a brief moment to wind down —
        # never raise out of close_chat over a stuck job.
        try:
            reg = getattr(c["ctx"], "_jobs", None)
            if reg is not None:
                with reg._lock:
                    running = [x for x in reg._jobs.values()
                               if x.get("status") == "running"]
                for x in running:
                    x["_cancel"].set()
                deadline = time.monotonic() + 0.5
                while time.monotonic() < deadline and any(
                        x.get("status") == "running" for x in running):
                    time.sleep(0.02)
        except Exception:
            pass
        with chats_lock:
            chats.pop(cid, None)
        c["run_q"].put(None)
        try:   # tell any still-open subscriber its chat ended: without a
            # terminal event the tab spins on the busy chip until a
            # reconnect gets the 404. 'done' is the event the webview
            # already parses (core.js done listener -> refreshState +
            # processDone -> setBusy(false)), so no new event type is
            # needed. The slot is NOT released here: _release_slot would
            # drain the dead chat's inbox into a run, and a popped chat's
            # busy flag has no other reader — the webview learns the
            # truth from this event and the /api/chats refresh.
            bc = getattr(c["ui"], "_broadcast", None)
            if bc is not None:
                bc("done", {"text": "(chat closed)", "streamed": False})
        except Exception:
            pass
        try:   # retire the file too, or the startup restore resurrects it
            from .agent import archive_session
            _wlog_rotate(c["ui"], archive_session(c["ctx"]))
        except Exception:
            pass
        try:   # its model choice goes with it: a later chat may get this id
            from .agent import session_path
            sp = session_path(c["ctx"])
            sp.with_name(sp.stem + ".claude.json").unlink(missing_ok=True)
            chat_sidecar(sp).unlink()
        except (OSError, ValueError):
            pass
        return 200, {"ok": True}
    finally:
        if cid == "main":
            # main stays usable: release the claimed slot (the side-chat
            # branch above must keep it held — see comment) and hand on a
            # steer/queued message that arrived while it was held
            _release_slot(c, restart_pending=restart_pending)


# -- worker-event log (webview replay of worker groups) -------------------------
# Workers are not persisted as conversations, so a reload used to show main's
# messages only. ServeUI keeps a compact per-chat log of STAMPED worker events
# next to the session file (<session stem>.workers.jsonl, one JSON entry per
# line: {seq, after, ts, ev, d}); /api/history returns it as `workers`.
def workers_sidecar(session_file):
    """session.jsonl -> session.workers.jsonl (same dir, same stem)."""
    from pathlib import Path
    p = Path(session_file)
    return p.with_name(p.stem + ".workers.jsonl")


def delete_session(ctx, name) -> tuple:
    """Take a past conversation (an archive, never a live session) off the
    list. The file and its worker log move to .godgpt/deleted/ instead of
    being erased, so a mistaken tap can still be undone by hand.
    Returns (http_status, payload)."""
    from .agent import _ARCHIVE_RE, _retry_fs, session_path
    name = str(name or "")
    if not _ARCHIVE_RE.match(name):
        return 400, {"ok": False, "error": f"not a past conversation: {name!r}"}
    src = session_path(ctx).with_name(name)
    if not src.is_file():
        return 404, {"ok": False, "error": f"no such conversation: {name}"}
    bin_dir = src.parent / "deleted"
    try:
        bin_dir.mkdir(exist_ok=True)
        dst = bin_dir / name
        _retry_fs(lambda: os.replace(str(src), str(dst)))
        side = workers_sidecar(src)
        if side.exists():
            _retry_fs(lambda: os.replace(str(side), str(workers_sidecar(dst))))
    except OSError as e:
        return 500, {"ok": False, "error": f"could not delete it: {e}"}
    return 200, {"ok": True, "deleted": name, "moved_to": str(bin_dir)}


def read_workers_log(path, cap: int = 2000) -> list:
    """The last `cap` well-formed entries of a sidecar ([] when absent)."""
    import json as _json
    out = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            # not splitlines(): it also cuts at U+2028 and U+0085, which JSON
            # leaves inside a text, and that entry would be lost
            raw = f.read().rstrip("\n").split("\n")
    except OSError:
        return out
    for ln in raw[-int(cap):]:
        try:
            d = _json.loads(ln)
        except ValueError:
            continue   # torn tail after a crash
        if isinstance(d, dict) and d.get("ev"):
            out.append(d)
    return out


def _row_marks(msgs: list) -> tuple:
    """marks[k] = number of history_view rows produced by msgs[:k], plus the
    total row count history_view returns before its limit cut (it appends one
    '(stopped here)' row per tool call still pending at the end). Mirrors
    agent.history_view's row rules exactly."""
    from .agent import shown_text
    marks, n, pending = [0], 0, {}
    for i, m in enumerate(msgs):
        role = m.get("role")
        if role == "tool":
            pending.pop(m.get("tool_call_id"), None)
            n += 1
        elif role == "assistant" and m.get("tool_calls"):
            if shown_text(m).strip():
                n += 1
            for t in m["tool_calls"]:
                pending[t.get("id")] = 1
        elif shown_text(m, msgs[i + 1] if i + 1 < len(msgs) else None).strip():
            n += 1
        marks.append(n)
    return marks, n + len(pending)


def history_workers(ui, ctx, name: str = "", shown: int = 0, entries=None) -> list:
    """GET /api/history `workers`: the chat's worker-event log (or, with
    `name`, the archived session's sidecar) with `after` rewritten from a raw
    message count (len of main's msgs when the event fired) into an index into
    the `rows` the same response returns: render the entry after rows[after-1],
    before rows[after]. `after_msg` keeps the raw count. `entries`: the log as
    ServeUI.live_snapshot took it (an archive's is read here). Never raises."""
    try:
        from .agent import session_path, _load_file
        sp = session_path(ctx)
        if name:
            sp = sp.with_name(name)          # history_view validated the name
            entries = read_workers_log(workers_sidecar(sp))
        elif entries is None:
            fn = getattr(ui, "workers_log", None)
            entries = fn() if fn is not None else []
        if not entries:
            return []
        msgs = _load_file(sp)
        marks, total = _row_marks(msgs)
        shown = max(0, int(shown or 0))
        off = max(0, total - shown)          # rows[-limit:] dropped this many
        live = 0
        if not name:
            fn = getattr(ui, "_main_len", None)
            live = int(fn() or 0) if fn is not None else 0
        out = []
        for e in entries:
            try:
                raw = max(0, int(e.get("after") or 0))
            except (TypeError, ValueError):
                raw = 0
            d = dict(e)
            d["after_msg"] = raw
            if raw > len(msgs) and raw > live:
                # fired before /compact shrank this session file: the raw count
                # no longer indexes the current history, and clamping to the
                # end would collapse every pre-compaction group onto the last
                # row. Keep them at the start of the replayed window instead.
                d["after"] = 0
            else:
                # raw past the file but not past the live agent: the file lags
                # a running turn, so the event belongs at the end
                d["after"] = max(0, min(marks[min(raw, len(msgs))] - off, shown))
            out.append(d)
        return out
    except Exception:
        return []


def _wlog_rotate(ui, archived: str = "") -> None:
    fn = getattr(ui, "wlog_rotate", None)
    if fn is not None:
        try:
            fn(archived or "")
        except Exception:
            pass


# -- finished workers: full report + re-run (Agents tab) -------------------------
def _worker_inst(ctx, aid):
    live = getattr(ctx, "agent_index", None) or {}
    inst = live.get(str(aid))
    if inst is None:
        try:
            inst = live.get(int(aid))
        except (TypeError, ValueError):
            pass
    return inst


def worker_report(ctx, aid) -> tuple[int, dict]:
    """GET /api/agents/<id>?report=1: the worker's final report, uncut (the hub
    record's `result` is one line, the task tool result may be truncated)."""
    rec = next((r for r in _hub_records(ctx) if str(r.get("id")) == str(aid)), None)
    inst = _worker_inst(ctx, aid)
    if rec is None and inst is None:
        return 404, {"ok": False, "error": f"no such agent: {aid}"}
    if rec is not None and str(rec.get("status")) in ("running", "idle"):
        return 409, {"ok": False, "error": f"#{aid} has not finished yet"}
    text = str(getattr(inst, "final_report", "") or "")
    if not text:     # older record: its last words in the transcript snapshot
        text = next((str(e.get("text") or "") for e in
                     reversed((rec or {}).get("transcript") or [])
                     if e.get("role") == "assistant"), "")
    if not text:
        return 404, {"ok": False, "error": f"#{aid} left no report"}
    return 200, {"ok": True, "id": aid, "report": text}


def stop_worker(chat: dict, aid) -> tuple[int, dict]:
    """POST /api/agent/stop: interrupt ONE live worker (its own cancel event,
    see Ctx.fork_worker). The tree-wide Stop stays what it was; this is the
    Agents-tab scalpel for a stuck worker. The worker's loop aborts its model
    stream / running command within a poll tick and reports [worker stopped]."""
    ctx = chat["ctx"]
    inst = _worker_inst(ctx, aid)
    if inst is None:
        return 404, {"ok": False, "error": f"no live agent: {aid}"}
    if str(getattr(inst, "role", "")) == "default" or not getattr(inst, "worker", False):
        return 400, {"ok": False,
                     "error": "only workers can be cancelled here — use Stop for the chat"}
    wctx = getattr(inst, "ctx", None)
    ev = getattr(wctx, "worker_stop", None) if wctx is not None else None
    if ev is None:      # older fork path: fall back to the agent's own event
        ev = getattr(inst, "interrupt", None)
    if ev is None:
        return 409, {"ok": False, "error": f"#{aid} cannot be cancelled"}
    ev.set()
    try:
        chat["ui"].info(f"cancel requested for worker #{aid}")
        chat["ui"].board_add("stop", "cancelled", f"#{aid}", "requested")
    except Exception:
        pass
    return 200, {"ok": True, "text": f"cancel requested for #{aid}"}


def rerun_worker(chat: dict, aid, restart_pending: bool = False) -> tuple[int, dict]:
    """POST /api/agent/rerun: start a finished worker's job again, same prompt,
    role, model and tools, as a background batch of the task tool. Going
    through _task keeps its gates (safety, depth, Claude only on request, the
    max_total_workers queue) and its report path (job notice to the main
    agent). When a gate would CHANGE the job (a tool or the model dropped) this
    refuses instead of running a different one."""
    ctx, ui = chat["ctx"], chat["ui"]

    def no(code, why):
        return code, {"ok": False, "error": why}

    if chat.get("closed"):
        return no(404, "chat closed")
    if restart_pending:
        return no(409, "a restart is pending — try again in a few seconds")
    rec = next((r for r in _hub_records(ctx) if str(r.get("id")) == str(aid)), None)
    inst = _worker_inst(ctx, aid)
    if rec is None and inst is None:
        return no(404, f"#{aid} is no longer known to the server — its job cannot be re-run")
    if str((rec or {}).get("role")) != "worker" and not getattr(inst, "worker", False):
        return no(400, "only workers can be re-run")
    if rec is not None and str(rec.get("status")) in ("running", "idle"):
        return no(409, f"#{aid} is still running")
    spec = getattr(inst, "job_spec", None)
    if not isinstance(spec, dict) or not str(spec.get("prompt") or "").strip():
        return no(409, f"the job of #{aid} is no longer available — ask the main agent to delegate it again")
    from .prompt import role_defs
    from .tools.task import _claude_unasked, _permitted, _task
    if "task" not in ctx.registry.tools:
        return no(409, "this chat cannot start workers")
    role, model = str(spec.get("role") or ""), str(spec.get("model") or "")
    if role and role not in role_defs(ctx.cfg, getattr(ctx, "root", None))[0]:
        return no(409, f"the role '{role}' no longer exists")
    gone = [n for n in spec.get("tools") or [] if not _permitted(ctx, n)]
    if gone:
        return no(409, f"safety '{ctx.safety}' does not allow this worker's tools now: {', '.join(gone)}")
    if model and _claude_unasked(ctx, role, model):
        return no(409, f"#{aid} ran on {model}: ask for Claude workers in the chat first")
    # A Stop leaves ctx.interrupt set until the next claim, and the new worker
    # watches that very event: claim the slot for a moment to clear it. On a
    # running chat the claim fails and the flag (if set) is a Stop in progress.
    claimed = ui.try_begin()
    if not claimed and ctx.interrupt.is_set():
        return no(409, "the chat is stopping — try again in a moment")
    try:
        msg = str(_task({"tasks": [dict(spec)], "background": True}, ctx))
    except Exception as e:
        return no(500, f"{type(e).__name__}: {e}")
    finally:
        if claimed:
            _release_slot(chat, restart_pending=restart_pending)
    if msg.startswith("ERROR"):
        return no(409, msg)
    try:
        ui.board_add("dispatch", f"re-run of #{aid}: {spec['prompt']}", "workers", "ok")
    except Exception:
        pass
    return 202, {"ok": True, "id": aid, "text": f"#{aid} started again as a background job"}


# -- conversation turns: fork from / cut after one -------------------------------
_TURN_MOVED = "the conversation changed since this view was loaded — reload it and try again"


def _turn_key(m: dict) -> str:
    """Fingerprint of the user message that opens a turn. Turn numbers shift
    when the history is compacted; the key tells a stale click from a good one.
    Same value for a live message and for its saved copy (image bytes are
    stubbed on disk)."""
    import hashlib
    from . import llm as _llm
    from .agent import _scrub_part, unstub_part
    c = m.get("content")
    if isinstance(c, list):
        c = [unstub_part(_scrub_part(x)) for x in c]
    raw = f"{m.get('ts')}|{_llm._text_of(c)}"
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:12]


def cut_index(msgs: list, turn, key: str = "") -> tuple:
    """(end, error): msgs[:end] is the history up to and including turn `turn`
    (1-based; a turn is opened by what the human typed, the same rule as
    fork_session's upto). Never ends between a tool call and its results."""
    from .agent import _is_injected
    starts = [i for i, m in enumerate(msgs)
              if m.get("role") == "user" and not _is_injected(m)]
    try:
        n = int(turn)
    except (TypeError, ValueError):
        return 0, "turn must be a number"
    if not 1 <= n <= len(starts):
        return 0, (_TURN_MOVED if key else f"no turn {n} (the chat has {len(starts)})")
    if key and _turn_key(msgs[starts[n - 1]]) != key:
        return 0, _TURN_MOVED
    end = starts[n] if n < len(starts) else len(msgs)
    while end < len(msgs) and msgs[end].get("role") == "tool":
        end += 1
    return end, ""


def mark_turns(ctx, rows: list, n: int) -> None:
    """GET /api/history: give every user row `turn` and `turn_key` (what the
    per-turn buttons send back). n = message count history_view read, so a run
    appending meanwhile cannot shift the rows. Never raises."""
    try:
        from .agent import _is_injected, load_msgs
        msgs = load_msgs(ctx)[:n]
        if len(msgs) < n:
            return                       # compacted in between: no marks
        marks, total = _row_marks(msgs)
        off, turn, key = max(0, total - len(rows)), 0, ""
        for i, m in enumerate(msgs):
            if m.get("role") != "user":
                continue
            if not _is_injected(m):
                turn, key = turn + 1, _turn_key(m)
            j = marks[i] - off
            if (turn and marks[i + 1] > marks[i] and 0 <= j < len(rows)
                    and rows[j].get("role") == "user"):
                rows[j]["turn"], rows[j]["turn_key"] = turn, key
    except Exception:
        pass


def cut_chat(chat: dict, turn, key: str = "", restart_pending: bool = False) -> tuple[int, dict]:
    """POST /api/chat/cut: drop the conversation after turn `turn`. The full
    chat is archived FIRST (History lists it); if that fails nothing is cut.
    Workspace files are not touched, /rewind does that. Returns (status, payload)."""
    if chat.get("closed"):
        return 404, {"ok": False, "error": "chat closed"}
    if not chat["ui"].try_begin():       # held like session/open: no run can start
        return 409, {"ok": False, "error": "busy — stop the run first"}
    try:
        return _cut_claimed(chat, turn, key)
    finally:
        _release_slot(chat, restart_pending=restart_pending)


def _cut_claimed(chat: dict, turn, key: str) -> tuple[int, dict]:
    import os
    from .agent import archive_session, load_msgs, persist_msgs, sanitize_pairs, session_path
    from .jobs import list_jobs
    ctx, ui, owner = chat["ctx"], chat["ui"], chat["state"].get("agent")

    def no(code, why):
        return code, {"ok": False, "error": why}

    if any(j.get("kind") == "task" and j.get("status") == "running" for j in list_jobs(ctx)):
        return no(409, "background workers of this chat are still running")
    agent = owner if getattr(owner, "msgs", None) else None   # None: only the file knows
    msgs = list(agent.msgs) if agent is not None else load_msgs(ctx)
    if not msgs:
        return no(400, "this chat has no saved conversation")
    end, err = cut_index(msgs, turn, key)
    if err:
        return no(409 if err == _TURN_MOVED else 400, err)
    if end >= len(msgs):
        return no(400, "nothing to cut: this is the last turn")
    kept = sanitize_pairs(msgs[:end])
    if agent is not None:
        agent._persisted_n = 0           # the archive must hold all the agent knows
        agent._persist()
        if not agent._persisted_n:
            return no(500, "could not save the chat before archiving it — nothing was cut")
    # read the worker log before the file moves (it belongs to the session file)
    wlog = ui.workers_log() if hasattr(ui, "workers_log") else []
    sp = session_path(ctx)
    try:
        archived = archive_session(ctx)
        if not archived:
            raise OSError("no session file")
    except OSError as e:
        return no(500, f"could not archive the chat ({e}) — nothing was cut")
    if agent is not None:
        agent.hydrate(kept)
        agent._persisted_n = 0
        agent._persist()
        saved = bool(agent._persisted_n)
    else:
        saved = bool(persist_msgs(ctx, kept))
    if not saved:                        # put the full chat back
        where = "nothing was cut"
        try:
            os.replace(archived, str(sp))
        except OSError:
            where = f"the full chat is in {archived}"
        if agent is not None:
            agent.hydrate(msgs)
        return no(500, f"could not write the shortened chat — {where}")
    if owner is not None:
        owner._reset_provider_session()  # claude-cli --resume still knows the cut turns
    if hasattr(ui, "wlog_cut"):
        def _after(e):
            try:
                return int(e.get("after") or 0)
            except (TypeError, ValueError):
                return 0
        # > len(msgs): logged before a compaction, history_workers puts it on top
        ui.wlog_cut(archived, [e for e in wlog if _after(e) <= end or _after(e) > len(msgs)])
    ctx.todo = []                        # the checklist belonged to the last turn
    chat.pop("peek", None)
    cid = str(chat.get("id") or "main")
    removed = len(msgs) - end
    try:
        ui.plan([], False)
        if agent is not None:
            ctx.hub.update(agent.id, ctx_tokens=agent.est_tokens())
        # every open window replays the shorter history (core.js 'agents_reset')
        ui._broadcast("agents_reset", {"type": "agents_reset", "chat": cid, "reload": "cut",
                                       "turn": int(turn), "archived": archived})
        ui.note(f"chat cut after turn {int(turn)}: {removed} messages removed, the full chat is "
                f"archived as {os.path.basename(archived)}; files on disk were not changed")
    except Exception:
        pass
    return 200, {"ok": True, "session": cid, "turn": int(turn), "messages": len(kept),
                 "removed": removed, "archived": archived}


def fork_session(root, src_name: str, dst_name: str, upto: int = 0,
                 turn=None, key: str = "") -> tuple:
    """Copy one chat's persisted conversation into a new chat's session file,
    optionally truncated to the first `upto` REAL user turns (0 = all of it).
    This is roadmap #6's "fork a chat from turn N": the new chat hydrates
    from the copy on its first run, so the branch starts with exactly the
    history the source had at that point — and the source is untouched.
    Injected user messages (steers, system notes, attachments) do not open a
    turn; only what the human typed does. `turn` (with the optional `key` from
    /api/history) is the strict form of upto: an unknown or moved turn is an
    error, not a full copy. Returns (ok, messages_copied, err).
    Module-level so the selftest covers it without an HTTP round trip."""
    import json as _json
    from pathlib import Path
    from .agent import _CHAT_NAME_RE, _is_injected

    def _sfile(name):
        name = str(name or "")
        if name in ("", "main"):
            return Path(root) / ".godgpt" / "session.jsonl"
        if not _CHAT_NAME_RE.match(name):
            return None
        return Path(root) / ".godgpt" / f"session-{name}.jsonl"

    src, dst = _sfile(src_name), _sfile(dst_name)
    if src is None or dst is None:
        return False, 0, "bad session name"
    if not src.is_file():
        return False, 0, f"no persisted conversation for '{src_name}'"
    kept, seen_user, stop_at = [], 0, int(upto or 0)
    recs = []
    for ln in src.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            d = _json.loads(ln)
        except ValueError:
            continue
        if not (isinstance(d, dict) and d.get("role")):
            continue
        if turn is not None:
            recs.append((ln, d))
            continue
        if d.get("role") == "user" and not _is_injected(d):
            seen_user += 1
            if stop_at and seen_user > stop_at:
                break
        kept.append(ln)
    if turn is not None:
        from .agent import sanitize_pairs
        end, err = cut_index([d for _, d in recs], turn, key)
        if err:
            return False, 0, err
        msgs = [d for _, d in recs[:end]]
        whole = sanitize_pairs(msgs)     # a turn still running: close its open call
        kept = ([ln for ln, _ in recs[:end]] if whole == msgs
                else [_json.dumps(m, ensure_ascii=False) for m in whole])
    if not kept:
        return False, 0, "nothing to fork (empty conversation)"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text("\n".join(kept) + "\n", encoding="utf-8")
    try:   # the branch keeps talking to the model its source was switched to
        side = chat_sidecar(dst)
        if chat_sidecar(src).is_file():
            # byte for byte: a damaged one makes load_chat_override say so in the branch
            side.write_bytes(chat_sidecar(src).read_bytes())
        elif side.exists():
            side.unlink()
    except OSError as e:
        # a fork that silently moved to another provider is worse than no fork
        try:
            dst.unlink()
        except OSError:
            pass
        return False, 0, f"could not copy the chat's model choice: {e}"
    try:   # a reused chat id must not inherit a stale worker-event log
        workers_sidecar(dst).unlink()
    except OSError:
        pass
    return True, len(kept), ""


def board_all_payload(chats, cap: int = 300) -> list:
    """Every chat's Board ring merged into one list for GET /api/board?all=1,
    so a chat can see what the other chats (e.g. one editing the client) are
    doing. Each row is a copy tagged with its 'chat' id ('main' included),
    merged newest-first by t and capped at `cap`. `chats` is the registry dict
    or a snapshot of its items (the handler snapshots under chats_lock). A
    chat whose board can't be read contributes nothing -- never raises.
    Module-level so the selftest covers it without HTTP."""
    items = chats.items() if hasattr(chats, "items") else chats
    out = []
    for cid, c in list(items):
        try:
            ui = c["ui"]
            with ui._lock:
                rows = list(ui.board)
            for r in rows:
                if isinstance(r, dict):
                    d = dict(r)
                    d["chat"] = str(cid)
                    out.append(d)
        except Exception:
            continue

    def _t(r):
        try:
            return float(r.get("t") or 0)
        except (TypeError, ValueError):
            return 0.0
    out.sort(key=_t, reverse=True)
    return out[:max(0, int(cap))]


def ensure_agent(ctx, state) -> "Agent":
    """Create the chat's Agent on demand, hydrating it from the persisted
    session — the worker thread does this before every run, but slash
    commands (/compact, /context) can arrive on a freshly restarted server
    where no run has happened yet, and must see the SAME conversation the
    webview is showing (it renders session.jsonl directly). Safe to call
    while a run is active: slash commands claim the chat's run slot first,
    so the worker cannot replace the agent underneath."""
    if state.get("agent") is not None:
        return state["agent"]
    from .agent import Agent, session_path
    role = str(getattr(ctx, "chat_role", "") or "")
    if role:
        # role chat (e.g. reviewer): its persona goes into the system prompt
        # and its tool kit is read-only — an independent context that can
        # audit and report but never touches the workspace.
        from .prompt import role_defs
        persona = role_defs(ctx.cfg, getattr(ctx, "root", None))[0].get(role, "")
        names = [t.name for t in ctx.registry.tools.values()
                 if t.level == "read" and t.name != "task"]
        a = Agent(ctx, role="default", tool_names=names, extra_system=persona,
                  job=role)
    else:
        a = Agent(ctx)
    if getattr(ctx.cfg, "resume_session", True):
        try:
            from .agent import load_msgs
            saved = load_msgs(ctx)
            if saved:
                a.hydrate(saved)
                ui = getattr(ctx, "ui", None)
                if ui is not None:
                    ui.note(f"session restored: {len(saved)} saved messages "
                            f"from {session_path(ctx).name}")
        except Exception as e:
            ui = getattr(ctx, "ui", None)
            if ui is not None:
                ui.note(f"could not restore the saved session: {e}")
    state["agent"] = a
    return a


# -- per-chat model (GET/POST /api/chat/<id>/model, /model) ---------------------
# ctx.endpoint_override holds the choice (agent.override_endpoint resolves it),
# <session stem>.chat.json keeps it across a restart. Neither ever holds a key.
_CHAT_MODEL_RE = re.compile(r"^/api/chat/([^/]+)/model$")
_PROVIDER_ALIASES = {"openai-compatible": "openai", "vllm": "openai", "lmstudio": "openai",
                     "llamacpp": "openai", "claude": "claude-cli", "claude-code": "claude-cli"}


def _norm_provider(provider) -> str:
    """The _PROVIDERS name of a provider: build_provider also takes aliases."""
    p = str(provider or "").strip().lower()
    return _PROVIDER_ALIASES.get(p, p)


def chat_model_id(path) -> str:
    """The chat id in /api/chat/<id>/model ('' = another path)."""
    m = _CHAT_MODEL_RE.match(str(path or ""))
    return m.group(1) if m else ""


def chat_sidecar(session_file):
    """session.jsonl -> session.chat.json (same dir, same stem)."""
    p = Path(session_file)
    return p.with_name(p.stem + ".chat.json")


def load_chat_swarm(ctx, cid="") -> bool:
    """The chat's persisted swarm choice (sidecar; cid is informational —
    session_path(ctx) already routes per chat via ctx.session_name). A sidecar
    that says nothing (no file, no key) falls back to the project default
    cfg.swarm, so "swarm on for this whole project" is one config key."""
    from .agent import session_path
    try:
        d = json.loads(chat_sidecar(session_path(ctx)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = None
    if isinstance(d, dict) and "swarm" in d:
        return bool(d.get("swarm"))
    return bool(getattr(getattr(ctx, "cfg", None), "swarm", False))


def save_chat_swarm(ctx, cid="", on=False) -> None:
    """Persist the chat's swarm choice in its sidecar; off clears the key."""
    from .agent import session_path
    side = chat_sidecar(session_path(ctx))
    try:
        d = json.loads(side.read_text(encoding="utf-8"))
        if not isinstance(d, dict):
            d = {}
    except (OSError, ValueError):
        d = {}
    if on:
        d["swarm"] = True
    else:
        d.pop("swarm", None)
    _write_json(str(side), d)


def _read_sidecar(side) -> dict:
    """A chat's sidecar as a dict ({} = missing or damaged)."""
    try:
        d = json.loads(Path(side).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _merge_sidecar(side, **keys) -> None:
    """Read-merge-write ONE chat's sidecar (model choice, swarm and think share
    it): a None value drops that key; the file goes only when nothing is left.
    OSError = nothing changed."""
    d = _read_sidecar(side)
    for k, v in keys.items():
        if v is None:
            d.pop(k, None)
        else:
            d[k] = v
    if d:
        _write_json(str(side), d)
    else:
        try:
            Path(side).unlink()
        except FileNotFoundError:
            pass


# -- per-chat thinking level (GET/POST /api/chat/<id>/think) -------------------
# ctx.think holds it ('auto' = the project's cfg.think); provider_for stamps the
# effective level onto the provider before every model call, so a POST while
# the chat is busy applies to its next call. Persisted under 'think'.
_CHAT_THINK_RE = re.compile(r"^/api/chat/([^/]+)/think$")


def chat_think_id(path) -> str:
    """The chat id in /api/chat/<id>/think ('' = another path)."""
    m = _CHAT_THINK_RE.match(str(path or ""))
    return m.group(1) if m else ""


def _think_level(value) -> str:
    from .config import think_level
    return think_level(value)


def _think_saved(cfg):
    """cfg.think as a save writes it: None (null) = auto, else the level."""
    lv = _think_level(getattr(cfg, "think", None))
    return None if lv == "auto" else lv


def _think_state(ctx) -> dict:
    """/api/state's fields: the chat's level and the one calls really use."""
    from .config import effective_think
    lv = _think_level(getattr(ctx, "think", "auto"))
    return {"think": lv, "think_effective": effective_think(lv, getattr(ctx, "cfg", None))}


def load_chat_think(ctx) -> str:
    """Give a chat the thinking level its sidecar saved (restart, fork)."""
    from .agent import session_path
    ctx.think = _think_level(_read_sidecar(chat_sidecar(session_path(ctx))).get("think"))
    return ctx.think


def chat_think_payload(ctx) -> dict:
    """GET/POST /api/chat/<id>/think: {ok, level, effective, default}."""
    st = _think_state(ctx)
    return {"ok": True, "level": st["think"], "effective": st["think_effective"],
            "default": _think_level(getattr(ctx.cfg, "think", None))}


def set_chat_think(ctx, body) -> tuple:
    """POST /api/chat/<id>/think {level}: (status, payload). No 409 for a busy
    chat: the level applies to its next model call."""
    from .agent import session_path
    from .config import parse_think
    if not isinstance(body, dict) or "level" not in body:
        return 400, {"ok": False, "error": "level is required (auto/off/low/medium/high/max)"}
    try:
        lv = parse_think(body["level"])
    except ValueError as e:
        return 400, {"ok": False, "error": str(e)}
    try:
        _merge_sidecar(chat_sidecar(session_path(ctx)), think=None if lv == "auto" else lv)
    except OSError as e:
        return 500, {"ok": False, "error": f"could not save the thinking level: {e}"}
    ctx.think = lv
    return 200, chat_think_payload(ctx)


def _active_override(ctx):
    fn = getattr(ctx, "active_override", None)
    return fn() if callable(fn) else None


def _clean_base_url(url) -> str:
    """A plain http(s) server URL. Credentials or a query are refused: the
    URL is written to the sidecar and returned to clients."""
    from urllib.parse import urlsplit
    s = str(url).strip()
    try:
        u = urlsplit(s)
        good = (u.scheme.lower() in ("http", "https") and bool(u.hostname)
                and not any(ch.isspace() for ch in s) and (u.port is None or u.port > 0))
    except ValueError:
        good = False
    if not good:
        raise ValueError("base_url must be an http(s) URL")
    if u.username is not None or u.password is not None or u.query or u.fragment:
        raise ValueError("base_url must not contain credentials, a query or a fragment")
    return s


def _model_fields(body: dict) -> dict:
    """{model, context?, vision?}, checked, from a request or a sidecar."""
    model = body.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model is required")
    model = model.strip()
    if len(model) > 300 or not model.isprintable():
        raise ValueError("model is not a valid model id")
    out = {"model": model}
    n = body.get("context")
    if n is not None:
        if isinstance(n, bool) or not isinstance(n, (int, float)) or not 1024 <= n <= 8_000_000:
            raise ValueError("context must be a number between 1024 and 8000000")
        out["context"] = int(n)
    v = body.get("vision")
    if v is not None:
        if not isinstance(v, bool):
            raise ValueError("vision must be true or false")
        out["vision"] = v
    return out


def _rerouted(cfg, model: str) -> str:
    """The provider endpoint_of sends this id to whatever server was picked
    ('' = the picked one): an override stores what really answers."""
    from . import free_router, llm
    if free_router.is_free_model(model):
        return "free"
    if getattr(cfg, "claude_enabled", False) and model.lower() in llm.CLAUDE_ALIASES:
        return "claude-cli"
    return ""


def _custom_override(cfg, body: dict) -> dict:
    """{provider, base_url, model, context?, vision?} from a request or a sidecar."""
    provider = body.get("provider")
    provider = _norm_provider(provider) if isinstance(provider, str) else ""
    if provider not in _PROVIDERS:
        raise ValueError(f"provider must be one of {'/'.join(_PROVIDERS)}")
    fields = _model_fields(body)
    provider = _rerouted(cfg, fields["model"]) or provider
    base = ""
    if provider not in ("claude-cli", "free"):      # those two have no server URL
        base = body.get("base_url")
        if base is None or not str(base).strip():
            proj = cfg.endpoint
            if _norm_provider(proj.provider) != provider or not proj.base_url:
                raise ValueError(f"base_url is required for provider {provider}")
            base = proj.base_url
        base = _clean_base_url(base)
    return dict({"provider": provider, "base_url": base}, **fields)


def _profile_override(cfg, name: str, body: dict) -> dict:
    """{profile} or {profile, model, context?, vision?}: another model on that
    profile's server, with its key (resolved at use time, never stored)."""
    from .agent import override_endpoint
    if all(body.get(k) is None for k in ("model", "context", "vision")):
        return {"profile": name}
    fields = _model_fields(body)
    to = _rerouted(cfg, fields["model"])
    if to:
        ep = override_endpoint(cfg, {"profile": name})
        if ep is not None and _norm_provider(ep.provider) != to:
            return _custom_override(cfg, dict(fields, provider=to))   # not this profile's server
    return dict({"profile": name}, **fields)


def parse_chat_override(cfg, body: dict):
    """The override a POST body asks for (None = reset). ValueError = a 400."""
    from . import llm, profiles
    from .agent import override_endpoint
    if body.get("reset") is True:
        return None
    name = body.get("profile")
    if name is not None:
        if any(body.get(k) is not None for k in ("provider", "base_url")):
            raise ValueError("a profile has its own server: send either profile or provider/base_url, not both")
        found = profiles.stored_name(name) if isinstance(name, str) and name.strip() else ""
        if not found:
            raise ValueError(f"no profile named {name!r}")
        ov = _profile_override(cfg, found, body)
    else:
        ov = _custom_override(cfg, body)
    ep = override_endpoint(cfg, ov)
    if ep is None:
        raise ValueError(f"no profile named {name!r}")
    if ep.provider in llm.CLAUDE_CLI_PROVIDERS and getattr(cfg, "claude_enabled", False):
        return ov
    if not str(ep.model or "").strip() and _norm_provider(ep.provider) in ("ollama", "openai"):
        return ov        # model '' = the server's default: building it would ask the server now
    try:
        llm.build_provider(ep, cfg)      # claude-cli while disabled, unknown provider
    except (SystemExit, llm.ProviderError) as e:
        raise ValueError(str(e)) from None
    return ov


def load_chat_override(ctx) -> str:
    """Give a chat the choice its sidecar saved (restart, fork). Returns the
    note to show when it cannot be followed any more, else ''. Only a missing
    file is silent: a damaged one must not move the chat to another provider
    without a word."""
    from .agent import session_path
    try:
        load_chat_think(ctx)        # the thinking level rides the same sidecar
    except Exception:
        ctx.think = "auto"
    try:
        d = json.loads(chat_sidecar(session_path(ctx)).read_text(encoding="utf-8"))
        if isinstance(d, dict) and "endpoint_override" not in d:
            ctx.endpoint_override = None    # swarm / think only: no model choice
            return ""
        ov = d.get("endpoint_override") if isinstance(d, dict) else None
        if not isinstance(ov, dict) or not ov:
            raise ValueError("it holds no model choice")
        ctx.endpoint_override = (_profile_override(ctx.cfg, str(ov["profile"]), ov) if ov.get("profile")
                                 else _custom_override(ctx.cfg, ov))
    except FileNotFoundError:
        return ""
    except (OSError, ValueError) as e:
        ctx.endpoint_override = None
        ctx.override_lost = (f"this chat's saved model choice could not be read ({e}): "
                             "this chat follows the project's settings")
    return _override_note(ctx)


def _override_note(ctx) -> str:
    ov = getattr(ctx, "endpoint_override", None)
    if not ov:
        return str(getattr(ctx, "override_lost", "") or "")
    if _active_override(ctx) is None:
        return (f"profile {ov.get('profile')!r} no longer exists: "
                "this chat follows the project's settings")
    return ""


def _key_note(ctx) -> str:
    """Said when a custom server is picked: the project's key stays home."""
    from .agent import base_endpoint
    from .config import origin_of
    ov = _active_override(ctx)
    if not ov or ov.get("profile") or not ov.get("base_url"):
        return ""
    origin = origin_of(ov["base_url"])
    if base_endpoint(ctx).api_key or origin == origin_of(ctx.cfg.endpoint.base_url):
        return ""
    return (f"no API key is sent to {origin}; save a profile with its key in Settings "
            "if this server needs one")


def _refresh_agent(state) -> str:
    """Make a chat's live agent drop what describes its old endpoint. The
    caller holds the run slot. A prompt that cannot be rebuilt now is retried
    when the next run starts; returns the note that says so, else ''."""
    state = {} if state is None else state
    state.pop("endpoint_stale", None)
    agent = state.get("agent")
    if agent is None:
        return ""
    try:
        agent.endpoint_changed()
    except OSError as e:
        state["endpoint_stale"] = True
        return (f"the change is saved, but this chat's system prompt could not be rebuilt ({e}); "
                "its next run tries again")
    return ""


def project_changed(chat: dict, restart_pending: bool = False) -> None:
    """The project's config or a profile changed: an idle chat drops its cached
    providers, a fallback that stuck and its old prompt now, a busy one when
    its next run starts (chat_run_start)."""
    chat["ctx"].clear_provider_cache()
    if not chat["ui"].try_begin():
        chat["state"]["endpoint_stale"] = True
        return
    try:
        _refresh_agent(chat["state"])
    finally:
        _release_slot(chat, restart_pending=restart_pending)


def chat_run_start(ctx, state, ui) -> None:
    """Before a run: apply a change that came while the chat was busy, and say
    once that the profile this chat was switched to is gone."""
    if state.get("endpoint_stale"):
        note = _refresh_agent(state)
        if note:
            ui.info(note)
    ov = getattr(ctx, "endpoint_override", None)
    gone = ov.get("profile") if ov and _active_override(ctx) is None else None
    if gone and gone != getattr(ctx, "_profile_gone", None):
        ui.info(_override_note(ctx))
    ctx._profile_gone = gone


def switch_chat_override(ctx, state, ov) -> str:
    """Point ONE chat at an override (None = follow the project), on disk and
    live. The caller holds the chat's run slot. OSError = nothing changed;
    trouble after the save is the returned note ('' = none)."""
    from .agent import session_path
    side = chat_sidecar(session_path(ctx))
    # merge: the sidecar also holds 'swarm' and 'think' (it used to be
    # overwritten, or deleted on a reset, wiping them)
    _merge_sidecar(side, endpoint_override=ov or None)
    ctx.endpoint_override = dict(ov) if ov else None
    ctx.override_lost = ""
    ctx.clear_provider_cache(learned=False)
    return _refresh_agent(state)


def chat_model_payload(ctx, cid: str, *notes) -> dict:
    """GET/POST /api/chat/<id>/model: what this chat talks to. Never a key."""
    from .agent import base_endpoint
    ov, ep, d = _active_override(ctx), base_endpoint(ctx), ctx.cfg.endpoint
    out = {"ok": True, "session": cid, "override": ov is not None,
           "profile": (ov or {}).get("profile"),
           "provider": _norm_provider(ep.provider), "base_url": ep.base_url, "model": ep.model,
           "context": int(ctx.endpoint_of("default").context or 0),
           "default": {"provider": _norm_provider(d.provider), "base_url": d.base_url, "model": d.model}}
    note = "; ".join(n for n in (_override_note(ctx),) + notes if n)
    if note:
        out["note"] = note
    return out


def set_chat_model(c: dict, body: dict, restart_pending: bool = False) -> tuple:
    """POST /api/chat/<id>/model: (http_status, payload)."""
    ctx = c["ctx"]
    try:
        ov = parse_chat_override(ctx.cfg, body)
    except ValueError as e:
        return 400, {"ok": False, "error": str(e)}
    if not c["ui"].try_begin():
        return 409, {"ok": False, "error": "chat is busy"}
    try:
        try:
            note = switch_chat_override(ctx, c["state"], ov)
        except OSError as e:
            return 500, {"ok": False, "error": f"could not save: {e}"}
        return 200, chat_model_payload(ctx, c["id"], note, _key_note(ctx))
    finally:
        _release_slot(c, restart_pending=restart_pending)


def _model_override(ctx, name: str) -> dict:
    """/model <name>: that model on the server this chat uses now, the key of
    its profile included. Claude and the free pool only take their own ids:
    any other id means the project's server."""
    from . import free_router, llm
    from .agent import base_endpoint
    ep, cur = base_endpoint(ctx), _active_override(ctx) or {}
    foreign = ((ep.provider in llm.CLAUDE_CLI_PROVIDERS and not llm.is_claude_alias(name))
               or (ep.provider == "free" and name.lower() != "auto"
                   and not free_router.is_free_model(name) and not free_router.parse_model(name)[0]))
    if foreign:
        ep = ctx.cfg.endpoint_for("default")      # a copy
        if ep.provider in llm.CLAUDE_CLI_PROVIDERS and not llm.is_claude_model(name):
            llm.leave_claude_cli(ep, ctx.cfg.endpoint)     # the project itself runs on Claude
    if cur.get("profile") and not foreign:
        body = {"profile": cur["profile"], "model": name}
    else:
        body = {"provider": ep.provider, "base_url": ep.base_url or None, "model": name}
    ov = parse_chat_override(ctx.cfg, body)
    if all(cur.get(k) == ov.get(k) for k in ("profile", "provider", "base_url")):
        for k in ("context", "vision"):      # same server: what was set for it stays
            if k in cur:
                ov.setdefault(k, cur[k])
    return ov


def run_compact(agent) -> str:
    """Compact the history NOW and return the one-line answer. Runs on whichever
    thread owns the agent: the HTTP thread for a slash command on a quiet chat,
    the chat's worker at its next step boundary for a /compact asked for mid-run
    (two threads mutating agent.msgs at once would corrupt the history).
    Manual compaction is never gated by the thrash guard."""
    before = len(getattr(agent, "msgs", []) or [])
    try:
        t0 = agent.est_tokens()
        # a manual compact is a deliberate "free the window": keep only a
        # small recent tail (the auto path keeps 0.45 of the budget)
        did = agent._compact(keep_frac=0.12)
        t1 = agent.est_tokens()
    except Exception as e:
        return f"compact failed: {e}"
    after = len(getattr(agent, "msgs", []) or [])
    return (f"compacted: {before} → {after} messages (~{t0} → ~{t1} est tokens)" if did
            else "nothing to compact yet (history too short)")


def _slash_command(ctx, state, text: str):
    """REPL-style slash commands sent from the webview. Returns
        (answer, new_text): a non-None answer is the reply (the model is
        skipped); a non-None new_text replaces the message before it reaches
        the model (custom commands); (None, None) = ordinary message."""
    from .agent import Agent

    t = str(text or "").strip()
    if not t.startswith("/"):
        return None, None
    cmd, _, rest = t[1:].partition(" ")
    cmd, rest = cmd.lower().strip(), rest.strip()
    agent = state["agent"]
    if cmd == "plan":
        ctx.plan_mode = not ctx.plan_mode
        return ("plan mode ON — read-only; runs now research and "
                "answer with a plan" if ctx.plan_mode
                else "plan mode OFF — write tools allowed again"), None
    if cmd == "compact":
        # on a fresh server the agent is created here, hydrated from the
        # session file the webview is already showing — Compact must work on
        # a restored conversation, not only after the first run
        agent = ensure_agent(ctx, state)
        return run_compact(agent), None
    if cmd == "undo":
        try:
            from .checkpoint import get_book
            return get_book(ctx).undo(ctx.root), None
        except Exception as e:
            return f"undo failed: {e}", None
    if cmd == "rewind":
        # /rewind lists the kept turns; /rewind <n> restores the workspace to
        # the START of turn n (every turn from n up is undone, newest first)
        try:
            from .checkpoint import get_book
            book = get_book(ctx)
            if not rest:
                return book.turns_summary(), None
            return book.rewind(ctx.root, rest.split()[0]), None
        except Exception as e:
            return f"rewind failed: {e}", None
    if cmd == "capture":
        # turn THIS session into a replayable bench task right now: the
        # session log and checkpoint book are persisted every step, so the
        # capture is valid mid-session without a CLI restart
        try:
            from .bench_capture import capture
            t = capture(ctx, getattr(ctx, "ui", None),
                        task_id=rest.split()[0] if rest else "")
            if t is None:
                return ("capture failed — see the console for why "
                        "(usually: no user message yet, or no file edits "
                        "in the checkpoint book)"), None
            return (f"captured as bench task {t['id']!r} — it now runs with "
                    f"--bench / --bench-versus / --bench-sweep for every "
                    f"harness"), None
        except Exception as e:
            return f"capture failed: {e}", None
    if cmd == "clear":
        # Archive first: the fresh Agent's first _persist would otherwise
        # rewrite session.jsonl from scratch and silently destroy the old
        # conversation (same reasoning as closing 'main').
        try:
            from .agent import archive_session
            archived = archive_session(ctx)
        except OSError as e:
            # keep the agent AND the file: a fresh Agent's first persist would
            # rewrite session.jsonl over the history we failed to set aside
            return (f"clear failed: could not archive the conversation ({e}) — "
                    f"history kept, nothing was reset"), None
        _forget_run(ctx)
        state["agent"] = Agent(ctx)
        return ("new conversation" + (f" — previous archived to {archived}"
                                      if archived else ""), None)
    if cmd == "context":
        agent = ensure_agent(ctx, state)   # real numbers on a restored session
        est = agent.est_tokens()
        n = len(getattr(agent, "msgs", []) or [])
        lines = [f"~{est} est tokens (budget {ctx.cfg.num_ctx}) · {n} messages"]
        try:
            lines += [f"   {label:14s} ~{tok}" for label, tok in agent.context_breakdown()]
        except Exception:
            pass
        return "\n".join(lines), None
    if cmd == "note":
        if not rest:
            return "usage: /note <a rule to remember for this repo>", None
        from pathlib import Path
        try:
            f = Path(ctx.root) / "CLAUDE.md"
            if not f.exists():
                f.write_text("# Project instructions\n", encoding="utf-8")
            with f.open("a", encoding="utf-8") as fh:
                fh.write(f"\n- {rest}")
            return "saved to CLAUDE.md", None
        except Exception as e:
            return f"could not write CLAUDE.md: {e}", None
    if cmd == "model":
        from .agent import base_endpoint
        d = ctx.cfg.endpoint
        project = f"default: {d.provider} {d.model} @ {d.base_url}"
        if rest:
            name = rest.split()[0]
            try:
                ov = None if name.lower() == "default" else _model_override(ctx, name)
                note = switch_chat_override(ctx, state, ov)
            except (OSError, ValueError) as e:
                return f"ERROR: {e}", None
            tail = "".join(f"\n{n}" for n in (note, _key_note(ctx)) if n)
            if ov is None:
                return f"this chat follows the project again ({project}){tail}", None
            ep = base_endpoint(ctx)
            via = f" (profile {ov['profile']})" if ov.get("profile") else ""
            return (f"this chat's model = {ep.model} @ {ep.base_url or ep.provider}{via} "
                    f"(/model default goes back to the project's){tail}"), None
        ov, ep = _active_override(ctx), base_endpoint(ctx)
        if ov is None:
            return project + (f" ({_override_note(ctx)})" if _override_note(ctx) else ""), None
        via = f" (profile {ov['profile']})" if ov.get("profile") else ""
        return f"this chat: {ep.provider} {ep.model} @ {ep.base_url}{via}\n{project}", None
    if cmd == "yes":
        ctx.safety = "ask" if ctx.safety == "yolo" else "yolo"
        ctx.cfg.safety = ctx.safety
        return f"safety = {ctx.safety}", None
    if cmd in ("profile", "profiles"):
        from . import profiles
        try:
            with _CFG_LOCK:
                ans = profiles.command(ctx, rest)
                fn = getattr(ctx, "config_changed", None)     # serve.py: every chat hears of it
                if callable(fn) and rest.strip().lower() not in ("", "list"):
                    fn()
                return ans, None
        except (OSError, ValueError) as e:
            return f"ERROR: {e}", None
    if cmd == "trust":
        if rest.lower() not in ("", "on", "off"):
            return "usage: /trust (let this folder's own code run) · /trust off", None
        try:
            return trust_folder(ctx, rest.lower() != "off"), None
        except (OSError, ValueError) as e:
            return f"ERROR: {e}", None
    if cmd == "plugins":
        from . import plugins as _pl
        stt = _pl.status(ctx.root)
        lines = [f"plugin dirs: {', '.join(stt['dirs']) or '(none)'}",
                 f"files: {', '.join(stt['files']) or '(none)'}"]
        extra = _pl.last_errors()
        if extra:
            lines.append("problems: " + "; ".join(extra))
        return "\n".join(lines), None
    if cmd == "mcp":
        arg = rest.strip()
        if arg.lower().startswith("restart "):
            name = arg[len("restart "):].strip()
            if not name:
                return "usage: /mcp restart <name>", None
            ok, err = mcp_restart(ctx, name)
            rows = refresh_mcp_live(ctx, getattr(ctx, "chats_ref", None) or {},
                                    getattr(ctx, "chats_lock", None))
            head = (f"MCP server {name} restarted "
                    f"({sum(1 for r in rows if r.get('name') == name and r.get('running'))} "
                    "running now)" if ok else f"ERROR: {err}")
            return head + "\n" + mcp_text_status(ctx), None
        if arg:
            return "usage: /mcp · /mcp restart <name>", None
        return mcp_text_status(ctx), None
    if cmd == "tools":
        rows = []
        for t in sorted(ctx.registry.tools.values(), key=lambda t: t.name):
            rows.append(f"- {t.name} ({t.level})")
        return "\n".join(rows), None
    if cmd == "allow":
        if not rest:
            allowed = sorted(ctx.session_allow)
            return ("session allows: " + (", ".join(allowed) if allowed else "(none)")), None
        rules = rest.split()
        ctx.session_allow.update(rules)
        cfg = ctx.cfg
        cur = list(getattr(cfg, "allowed_tools", []) or [])
        added = [r for r in rules if r not in cur]
        cfg.allowed_tools = cur + added
        where = ""
        if added:
            try:
                with _CFG_LOCK:     # ONLY the rule: a session's /yes or /model stays a session's
                    p = _merge_allowed_tools(cfg, added)
                where = f" (saved to {p})" if p else " (this session only)"
            except Exception:
                where = " (this session only)"
        return "session allows: " + ", ".join(sorted(ctx.session_allow)) + where, None
    if cmd == "vision":
        ep = ctx.cfg.endpoint
        if rest.lower() in ("on", "off"):
            ep.vision = rest.lower() == "on"
            ctx.clear_provider_cache()
            return f"vision = {rest.lower()}", None
        return f"vision is {'on' if ep.vision else 'off'} (usage: /vision on|off)", None
    if cmd == "init":
        from pathlib import Path
        p = Path(ctx.root) / "CLAUDE.md"
        if p.exists():
            return (f"CLAUDE.md already exists at {p} — edit it directly or use "
                    "the remember tool"), None
        from .cli import INIT_PROMPT
        return None, INIT_PROMPT      # draft it through the model, like the REPL
    if cmd == "commands":
        from .cli import _list_custom_cmds
        names = _list_custom_cmds(ctx.root)
        return ("custom commands: " + ", ".join("/" + n for n in names)
                if names else "no custom commands (add .godgpt/commands/<name>.md)"), None
    if cmd == "memory":
        from .memory import get_memory
        m = get_memory(ctx)
        if rest.lower().startswith("search ") and len(rest) > 7:
            hits = m.search(rest[7:].strip(), k=8)
            return ("\n".join(f"#{e['id']} [{e['kind']}] {e['text']}"
                              for e in hits) or "no memories match"), None
        low = rest.lower()
        if low == "add" or low.startswith("add "):
            words = rest[4:].strip().split(" ", 1)
            kind = words[0] if words and words[0] in ("lesson", "fact", "pref", "skill") else ""
            body = words[1] if kind else rest[4:].strip()
            if not body:
                return "usage: /memory add [kind] <text> (kind: lesson|fact|pref|skill)", None
            try:
                ent = m.add(body, kind=kind or "fact")
                return f"remembered #{ent['id']} [{ent['kind']}]: {ent['text']}", None
            except ValueError as e:
                return f"ERROR: {e}", None
        if low == "forget" or low.startswith("forget "):
            if len(rest) <= 7:
                return "usage: /memory forget <id>", None
            try:
                gone = m.remove(rest[7:].strip())
                return (f"forgot #{rest[7:].strip()}" if gone
                        else f"no memory #{rest[7:].strip()}"), None
            except ValueError as e:
                return f"ERROR: {e}", None
        ents = m.all()
        return ("\n".join(f"#{e['id']} [{e['kind']}] {e['text']}"
                           for e in ents[-40:]) or "memory is empty"), None
    if cmd == "jobs":
        # same registry the jobs tool and /api/jobs show the model
        from .jobs import list_jobs
        rows = list_jobs(ctx)
        if not rows:
            return "(no jobs)", None
        return "\n".join(
            f"#{j['id']} {j['kind']} {j['status']} — {str(j.get('label') or '')[-70:]}"
            for j in rows), None
    if cmd == "help":
        return ("/plan · /compact · /undo · /rewind · /capture [id] · /clear · /context · "
                "/model [name|default] (this chat) · /yes (toggle approvals) · /tools · /allow <rule> · "
                "/vision on|off · /init · /note <rule> · /plugins · /profile · /trust [off] · /jobs · "
                "/commands · /memory [list|add [kind] <text>|forget <id>|search <q>] · "
                "custom commands from .godgpt/commands/*.md — anything else goes to "
                "the model"), None
    from .cli import _custom_cmd
    expanded = _custom_cmd(ctx.root, cmd, rest)
    if expanded is not None:
        return None, expanded      # a custom command is a prompt for the model
    return f"unknown command /{cmd} — try /help (or just ask the model)", None
