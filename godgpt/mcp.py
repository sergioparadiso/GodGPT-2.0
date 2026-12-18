"""MCP (Model Context Protocol) client — dependency-free.

Talks raw JSON-RPC 2.0 to external MCP servers over stdio (one \\n-terminated
JSON object per line), so the agent can use tools from any MCP server
(github, filesystem, playwright, ...) without the `mcp` pip package.

Servers are configured in godgpt.json:

    "mcp_servers": {
      "fs": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "D:/docs"]},
      "gh": {"command": "docker", "args": [...], "env": {"GITHUB_TOKEN": "..."}, "enabled": true}
    }

Spawns are lazy: get_servers() only builds handles; the process starts on the
first request (schema listing or a tool call) and the tool list is then cached
on the instance. A disabled or malformed entry is skipped with one console
warning — it can never break a session.

Lifecycle: instances are cached per (name, command, args, env) hash, so editing
a server's args in the Settings panel gets a FRESH process instead of silently
reusing the old one (the superseded instance is closed). Every server's stderr
is drained by a daemon thread into a bounded ring (~40 lines / 8 KB) and the
tail rides on every error message and into status(), so a server that dies on
startup is diagnosable without a debugger. status() answers the Settings panel
and /mcp; restart_server() re-spawns one server by name.
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque

PROTOCOL_VERSION = "2024-11-05"

STDERR_LINES = 40          # stderr ring: ~40 lines / 8 KB per server
STDERR_BYTES = 8192
_DEFAULT_CALL_TIMEOUT = 60.0   # cfg.mcp_timeout when the key is absent

# `enabled` accepts the usual falsy spellings a hand-edited godgpt.json uses
_FALSY = frozenset(("false", "0", "no", "off", "none", ""))

_LOCK = threading.Lock()          # guards the name -> instance registry
_SERVERS: dict[str, "McpServer"] = {}      # name -> the instance of the CURRENT config
_INSTANCES: dict[tuple, "McpServer"] = {}  # (name, config hash) -> every live instance
_WARNED: set[str] = set()         # names already warned about (one note per name)
_FAIL_HOOKS: list = []            # serve.py: notified when a server hard-fails


class McpError(Exception):
    """Any protocol-level failure: bad envelope, server error, timeout, dead pipe."""


def _enabled(value) -> bool:
    """`enabled` parsing for JSON / hand-edited configs: false, 0, "false",
    "no", "off", "none", "" are off; null/absent means on (the default)."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() not in _FALSY
    return bool(value)


def _num(value, default: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if 0 < v <= 3600 else default


def _cfg_hash(command: str, args: list, env: dict) -> str:
    """Stable fingerprint of a server's launch config: the cache key next to the
    name, so a changed command/args/env can never reuse a stale process."""
    try:
        blob = json.dumps([str(command), [str(a) for a in (args or [])],
                           sorted({str(k): str(v) for k, v in (env or {}).items()}.items())],
                          ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        blob = repr([command, args, env])
    return hashlib.sha1(blob.encode("utf-8", "replace")).hexdigest()[:16]


def on_failure(fn, key: str = "") -> None:
    """Register fn(name) to run when an MCP server hard-fails (spawn, timeout,
    broken pipe, tools/list error). serve.py uses it to broadcast 'mcp'.
    With a key the slot is REPLACED: a second run_server() in this process (or a
    folder switch) swaps its hook in instead of stacking one per server."""
    if not callable(fn):
        return
    if key:
        for i, prev in enumerate(_FAIL_HOOKS):
            if getattr(prev, "_mcp_hook_key", None) == key:
                _FAIL_HOOKS[i] = fn
                return
        try:
            fn._mcp_hook_key = key
        except Exception:
            pass
    elif fn in _FAIL_HOOKS:
        return
    _FAIL_HOOKS.append(fn)


def _note_failure(name: str) -> None:
    for fn in list(_FAIL_HOOKS):
        try:
            fn(name)
        except Exception:
            pass


class _StderrTail:
    """Bounded ring of a server's stderr (~40 lines / 8 KB). A daemon thread
    feeds it so the OS pipe is never left full (on Windows a child that writes
    past the pipe buffer blocks forever with nobody reading)."""

    def __init__(self, lines: int = STDERR_LINES, nbytes: int = STDERR_BYTES):
        self._lock = threading.Lock()
        self._lines: deque = deque(maxlen=max(1, int(lines)))
        self._cap = max(256, int(nbytes))
        self._size = 0

    def add(self, line) -> None:
        line = str(line).replace("\r", "").rstrip("\n")
        if not line.strip():
            return
        line = line[:self._cap]
        with self._lock:
            self._lines.append(line)
            self._size += len(line) + 1
            while self._size > self._cap and len(self._lines) > 1:
                self._size -= len(self._lines.popleft()) + 1

    def tail(self) -> str:
        with self._lock:
            return "\n".join(self._lines)

    def clear(self) -> None:
        with self._lock:
            self._lines.clear()
            self._size = 0


class McpServer:
    """One MCP server process: lazy spawn, one reader thread, serialized requests."""

    def __init__(self, name: str, command: str, args=None, env=None, timeout=None):
        self.name = str(name)
        self.command = str(command)
        self.args = [str(a) for a in (args or [])]
        self.env = {str(k): str(v) for k, v in (env or {}).items()}
        self.timeout = _num(timeout, _DEFAULT_CALL_TIMEOUT)   # per tools/call (cfg.mcp_timeout)
        self.key = (self.name, _cfg_hash(self.command, self.args, self.env))
        # counters + diagnostics for status() / /mcp / the Settings panel
        self.calls = 0
        self.failures = 0
        self.last_error: str | None = None
        self.started: float | None = None       # epoch of the current process
        self.tail = _StderrTail()
        self._proc = None
        # guards the pending-table only: ids are unique, so concurrent requests
        # may be in flight (the reader matches them by id) — NOT one-at-a-time
        self._req_lock = threading.Lock()
        # lifecycle (spawn + handshake); reentrant because initialize() -> request()
        # -> _send() -> _start() re-acquires it on the same thread
        self._life_lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._next_id = 0
        self._pending: dict[int, dict] = {}    # id -> {"resp": dict|None, "done": Event}
        self._reader = None
        self._err_reader = None
        self._init_result = None
        self._tools: list | None = None        # cached tools/list result

    # -- diagnostics --------------------------------------------------------
    def stderr_tail(self) -> str:
        return self._redact(self.tail.tail())

    def _redact(self, text) -> str:
        """Mask this server's env values (API keys, tokens) in anything that
        leaves the process: status rows, SSE, /mcp text, the model's ERROR
        string. MCP servers routinely echo their config on stderr."""
        s = str(text or "")
        vals = sorted({str(v) for v in (getattr(self, "env", None) or {}).values()
                       if len(str(v)) >= 4}, key=len, reverse=True)
        for v in vals:
            s = re.sub(re.escape(v), "***", s, flags=re.IGNORECASE)
        return s

    def _note(self, msg: str) -> None:
        """Record one hard failure (spawn, timeout, dead pipe, protocol error).
        Counts it, remembers it for status(), tells serve.py."""
        self.failures += 1
        self.last_error = self._redact(" ".join(str(msg).split()))[:400]
        _note_failure(self.name)

    def _err_msg(self, msg: str) -> str:
        """An error message with the server's own stderr under it — the only
        way to see WHY a server died without re-running it by hand."""
        tail = self.tail.tail()
        return self._redact(f"{msg}\n[mcp {self.name}] stderr:\n{tail}" if tail else msg)

    # -- process ------------------------------------------------------------
    def _start(self):
        with self._life_lock:
            return self._start_locked()

    def _start_locked(self):
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._init_result = None
        self._tools = None
        env = dict(os.environ)
        env.update(self.env)
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        # Windows: Popen without a shell cannot resolve .cmd/.bat shims (npx, npm),
        # so resolve via PATH/PATHEXT first; fall back to the raw name.
        exe = shutil.which(self.command, path=env.get("PATH")) or self.command
        try:
            self._proc = subprocess.Popen(
                [exe] + self.args,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                env=env, creationflags=flags)
        except OSError as e:
            self._proc = None
            self.started = None
            self._note(self._err_msg(f"cannot start MCP server {self.name!r}: {e}"))
            raise McpError(self._err_msg(f"cannot start MCP server {self.name!r}: {e}"))
        self.started = time.time()
        self._reader = threading.Thread(target=self._read_loop,
                                        args=(self._proc,), daemon=True)
        self._reader.start()
        # stderr MUST be drained or the child blocks once the pipe fills
        self._err_reader = threading.Thread(target=self._drain_stderr,
                                           args=(self._proc,), daemon=True)
        self._err_reader.start()
        return self._proc

    def _drain_stderr(self, proc):
        """Copy stderr into the ring until EOF (the process dying closes it).
        Never raises: a server that spews binary noise still gets drained."""
        try:
            for line in proc.stderr:
                self.tail.add(line)
        except (OSError, ValueError):
            pass

    def _read_loop(self, proc):
        """Pump stdout lines into the pending table; on EOF fail everything waiting."""
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue                     # foreign log noise on stdout: ignore
                if not isinstance(msg, dict) or "id" not in msg:
                    continue                     # server notification: nothing to do
                if "method" in msg:
                    # server -> client REQUEST (e.g. ping): its id lives in the
                    # server's own counter, so never match it to our pending table
                    self._answer_server_request(proc, msg)
                    continue
                with self._req_lock:
                    slot = self._pending.get(msg.get("id"))
                if slot is not None:
                    slot["resp"] = msg
                    slot["done"].set()
        except (OSError, ValueError):
            pass
        finally:
            with self._req_lock:
                for slot in self._pending.values():
                    if slot["resp"] is None:
                        slot["resp"] = {"error": {"message": "MCP server process exited"}}
                        slot["done"].set()

    def _answer_server_request(self, proc, msg: dict):
        """Reply to a server-originated request: ping -> {}, anything else -> -32601."""
        if msg.get("method") == "ping":
            reply = {"jsonrpc": "2.0", "id": msg.get("id"), "result": {}}
        else:
            reply = {"jsonrpc": "2.0", "id": msg.get("id"),
                     "error": {"code": -32601,
                               "message": f"method not found: {msg.get('method')}"}}
        try:
            with self._write_lock:
                proc.stdin.write(json.dumps(reply) + "\n")
                proc.stdin.flush()
        except (OSError, ValueError):
            pass

    def _send(self, obj: dict):
        proc = self._start()
        data = json.dumps(obj) + "\n"            # ensure_ascii: pure-ASCII wire, cp1252-safe
        try:
            with self._write_lock:
                proc.stdin.write(data)
                proc.stdin.flush()
        except (OSError, ValueError) as e:
            raise McpError(self._err_msg(f"MCP server {self.name!r} pipe broken: {e}"))

    # -- protocol -----------------------------------------------------------
    def request(self, method: str, params=None, timeout: float = 30.0):
        """One JSON-RPC request; returns the 'result' payload or raises McpError.
        Ids are unique, so several requests may be in flight at once; the lock
        only guards the pending table itself."""
        try:
            return self._request(method, params, timeout)
        except McpError as e:
            self._note(str(e))
            raise

    def _request(self, method: str, params=None, timeout: float = 30.0):
        with self._req_lock:
            self._next_id += 1
            rid = self._next_id
            slot = {"resp": None, "done": threading.Event()}
            self._pending[rid] = slot
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._send(msg)
            if not slot["done"].wait(timeout):
                raise McpError(self._err_msg(
                    f"MCP server {self.name!r}: timeout on {method!r} after {timeout:g}s"))
            resp = slot["resp"] or {}
        finally:
            with self._req_lock:
                self._pending.pop(rid, None)
        if "error" in resp:
            err = resp.get("error") or {}
            raise McpError(self._err_msg(
                f"MCP server {self.name!r}: {err.get('message', err)}"))
        return resp.get("result") or {}

    def notify(self, method: str, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def initialize(self, timeout: float = 30.0) -> dict:
        """Spec handshake (once per process): initialize -> notifications/initialized.
        Cached only while the process that received it is alive: a crashed server
        is respawned and re-handshaken before any further request."""
        from . import __version__
        with self._life_lock:
            proc = self._start()             # respawn (and drop stale handshake) if dead
            if self._init_result is not None and proc.poll() is None:
                return self._init_result
            result = self.request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "godgpt", "version": __version__},
            }, timeout=timeout)
            self.notify("notifications/initialized")
            if self._proc is proc:           # don't bless a process that died mid-handshake
                self._init_result = result
            return result

    def list_tools(self) -> list:
        """[{name, description, inputSchema, annotations}] — spawned once, then cached."""
        if self._tools is not None:
            return self._tools
        self.initialize()
        result = self.request("tools/list", {})
        tools = result.get("tools")
        self._tools = [t for t in (tools or []) if isinstance(t, dict) and t.get("name")]
        return self._tools

    # -- tools/call ---------------------------------------------------------
    def call_tool(self, name: str, arguments=None, timeout=None):
        """tools/call. Returns a plain string, or {"text", "attachments"} when the
        server sent image content (the registry's attachment format). isError ->
        'ERROR: ' prefix."""
        self.initialize()
        self.calls += 1
        result = self.request("tools/call",
                              {"name": name, "arguments": arguments or {}},
                              timeout=self.timeout if timeout is None else timeout)
        text, attachments = _result_content(result)
        if result.get("isError"):
            return "ERROR: " + text
        if attachments:
            return {"text": text, "attachments": attachments}
        return text

    def close(self):
        proc, self._proc = self._proc, None
        self._init_result = None
        self._tools = None
        self.started = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except OSError:
            pass
        # the reader threads end on EOF once the process is gone: closing their
        # pipes under a blocked readline is a use-after-close on Windows, so
        # only our own write end (stdin) is closed here
        for stream in (proc.stdin,):
            try:
                if stream is not None and not stream.closed:
                    stream.close()
            except OSError:
                pass


# -- result content ---------------------------------------------------------

def _compact_json(v) -> str:
    try:
        return json.dumps(v, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return str(v)


def _result_content(result: dict) -> tuple[str, list]:
    """MCP tools/call result -> (text, attachments).

    content parts: text -> the text; image -> an attachment (the registry's
    {"type":"image","data_url","note"} shape, so the model actually sees it);
    audio -> a placeholder line (no audio path in the agent); resource /
    embedded text -> its text under a [resource <uri>] header. No text at all
    but a structuredContent object -> that JSON, compact.
    """
    parts: list[str] = []
    atts: list[dict] = []
    for c in (result.get("content") or []):
        if not isinstance(c, dict):
            continue
        ctype = str(c.get("type") or "").lower()
        if ctype == "text" or (not ctype and isinstance(c.get("text"), str)):
            parts.append(str(c.get("text") or ""))
        elif ctype == "image":
            data = str(c.get("data") or "")
            mime = str(c.get("mimeType") or "image/png")
            if data:
                atts.append({"type": "image", "data_url": f"data:{mime};base64,{data}",
                             "note": f"[MCP image ({mime})]"})
                parts.append(f"[image {mime}, {len(data) // 1024} KB base64 attached]")
        elif ctype == "audio":
            mime = str(c.get("mimeType") or "audio/wav")
            parts.append(f"[audio {mime} — not playable here]")
        elif ctype == "resource":
            res = c.get("resource")
            if not isinstance(res, dict):
                continue
            uri = str(res.get("uri") or "unknown")
            if isinstance(res.get("text"), str) and res["text"].strip():
                parts.append(f"[resource {uri}]\n{res['text']}")
            else:
                blob = res.get("blob")
                mime = str(res.get("mimeType") or "")
                if mime.startswith("image/") and blob:
                    atts.append({"type": "image", "data_url": f"data:{mime};base64,{blob}",
                                 "note": f"[MCP resource {uri}]"})
                    parts.append(f"[resource {uri}: image attached]")
                elif blob:
                    parts.append(f"[resource {uri}: {len(blob)} bytes base64, not text]")
                else:
                    parts.append(f"[resource {uri}: empty]")
        elif ctype == "resource_link":
            parts.append(f"[resource {c.get('uri') or c.get('name') or '?'}]")
        elif isinstance(c.get("text"), str):
            parts.append(c["text"])              # lenient: type omitted by sloppy servers
    text = "\n".join(p for p in parts if p)
    if not text:
        sc = result.get("structuredContent")
        if sc is not None:
            text = _compact_json(sc)
    return text or "(no text content)", atts


# -- registry ---------------------------------------------------------------

def get_servers(cfg) -> dict[str, McpServer]:
    """cfg.mcp_servers -> {name: live McpServer}. Instances are cached per
    (name, launch-config hash): an entry whose command/args/env changed gets a
    fresh process and the superseded one is closed. Disabled and malformed
    entries are skipped with one console warning."""
    spec = getattr(cfg, "mcp_servers", None) or {}
    out: dict[str, McpServer] = {}
    superseded: list[McpServer] = []
    if not isinstance(spec, dict):
        return out
    call_timeout = _num(getattr(cfg, "mcp_timeout", None), _DEFAULT_CALL_TIMEOUT)
    for name, entry in spec.items():
        key = str(name)
        if not isinstance(entry, dict) or not str(entry.get("command") or "").strip():
            with _LOCK:
                first = key not in _WARNED
                _WARNED.add(key)
            if first:
                print(f"[mcp] skipping server {key!r}: needs a dict with a 'command'",
                      file=sys.stderr)
            continue
        if not _enabled(entry.get("enabled", True)):
            continue
        want = (key, _cfg_hash(str(entry["command"]), entry.get("args") or [],
                               entry.get("env") or {}))
        timeout = _num(entry.get("timeout"), call_timeout)
        with _LOCK:
            srv = _INSTANCES.get(want)
            if srv is None:
                srv = McpServer(key, entry["command"], entry.get("args") or [],
                                entry.get("env") or {}, timeout=timeout)
                _INSTANCES[want] = srv
                # same name, different launch config: the old process is stale
                old = _SERVERS.get(key)
                if old is not None and old is not srv:
                    superseded.append(old)
                    _SERVERS.pop(key, None)
                    _INSTANCES.pop(old.key, None)
            _SERVERS[key] = srv
        srv.timeout = timeout                   # mcp_timeout is live, not cached
        out[key] = srv
    # close OUTSIDE the lock (waits up to 5s). A superseded instance with a
    # call in flight (a chat not rebound yet) is closed LATER, once that call
    # has had its own timeout to finish, instead of failing it mid-pipe.
    for old in superseded:
        try:
            if getattr(old, "_pending", None):
                t = threading.Timer(
                    _num(getattr(old, "timeout", None), _DEFAULT_CALL_TIMEOUT) + 5.0,
                    old.close)
                t.daemon = True
                t.name = f"godgpt-mcp-close-{old.name}"
                t.start()
            else:
                old.close()
        except Exception:
            pass
    return out


def _row(name: str, srv, enabled: bool = True) -> dict:
    """One status() row. Never spawns: an un-started server reports tools 0."""
    proc = getattr(srv, "_proc", None) if srv is not None else None
    try:
        running = bool(proc is not None and proc.poll() is None)
    except OSError:
        running = False
    tools = list(getattr(srv, "_tools", None) or []) if srv is not None else []
    return {"name": name, "enabled": bool(enabled), "running": running,
            "pid": (int(proc.pid) if running else None),
            "tools": len(tools),
            "tool_names": [str(t.get("name")) for t in tools if isinstance(t, dict)],
            "calls": int(getattr(srv, "calls", 0) or 0),
            "failures": int(getattr(srv, "failures", 0) or 0),
            "last_error": (getattr(srv, "last_error", None) if srv is not None else None),
            "stderr_tail": srv.stderr_tail() if srv is not None else "",
            "started": (getattr(srv, "started", None) if srv is not None else None)}


def status(cfg=None) -> list:
    """Every configured MCP server, disabled and not-yet-started ones included:
    [{name, enabled, running, pid, tools, tool_names, calls, failures,
      last_error, stderr_tail, started}]. Live instances whose name left the
    config are listed too (enabled False) so a removed-but-running server shows."""
    spec = (getattr(cfg, "mcp_servers", None) or {}) if cfg is not None else {}
    rows: list = []
    seen: set[str] = set()
    if isinstance(spec, dict):
        for name, entry in spec.items():
            key = str(name)
            seen.add(key)
            with _LOCK:
                srv = _SERVERS.get(key)
            ok = isinstance(entry, dict) and bool(str(entry.get("command") or "").strip())
            row = _row(key, srv, enabled=ok and _enabled((entry or {}).get("enabled", True)))
            if not ok:
                row["last_error"] = "needs a dict with a non-empty 'command'"
            rows.append(row)
    with _LOCK:
        extra = [(k, v) for k, v in _SERVERS.items() if k not in seen]
    for key, srv in extra:
        rows.append(_row(key, srv, enabled=False))
    return rows


def restart_server(name: str) -> tuple[bool, str]:
    """Close one server's process(es); the next request re-spawns it with the
    current config. Returns (ok, error)."""
    key = str(name or "").strip()
    if not key:
        return False, "name required"
    with _LOCK:
        stale = [s for k, s in list(_INSTANCES.items()) if k[0] == key]
        for k in list(_INSTANCES):
            if k[0] == key:
                del _INSTANCES[k]
        _SERVERS.pop(key, None)
    if not stale:
        return True, ""          # nothing was running: the next call spawns fresh
    for s in stale:
        try:
            s.close()
        except Exception:
            pass
    return True, ""


def shutdown_all():
    with _LOCK:
        servers = list(_INSTANCES.values())
        for s in _SERVERS.values():
            if s not in servers:
                servers.append(s)
        _SERVERS.clear()
        _INSTANCES.clear()
    for s in servers:
        try:
            s.close()
        except Exception:
            pass


atexit.register(shutdown_all)
