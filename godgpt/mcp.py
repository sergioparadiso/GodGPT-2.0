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
"""
from __future__ import annotations

import atexit
import json
import os
import shutil
import subprocess
import sys
import threading

PROTOCOL_VERSION = "2024-11-05"

_LOCK = threading.Lock()          # guards the name -> instance registry
_SERVERS: dict[str, "McpServer"] = {}
_WARNED: set[str] = set()         # names already warned about (one note per name)


class McpError(Exception):
    """Any protocol-level failure: bad envelope, server error, timeout, dead pipe."""


class McpServer:
    """One MCP server process: lazy spawn, one reader thread, serialized requests."""

    def __init__(self, name: str, command: str, args=None, env=None):
        self.name = str(name)
        self.command = str(command)
        self.args = [str(a) for a in (args or [])]
        self.env = {str(k): str(v) for k, v in (env or {}).items()}
        self._proc = None
        self._req_lock = threading.Lock()      # one request in flight (stdio is one pipe)
        # lifecycle (spawn + handshake); reentrant because initialize() -> request()
        # -> _send() -> _start() re-acquires it on the same thread
        self._life_lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._next_id = 0
        self._pending: dict[int, dict] = {}    # id -> {"resp": dict|None, "done": Event}
        self._reader = None
        self._init_result = None
        self._tools: list | None = None        # cached tools/list result

    # -- process ----------------------------------------------------------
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
                stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                env=env, creationflags=flags)
        except OSError as e:
            self._proc = None
            raise McpError(f"cannot start MCP server {self.name!r}: {e}")
        self._reader = threading.Thread(target=self._read_loop,
                                        args=(self._proc,), daemon=True)
        self._reader.start()
        return self._proc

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
            raise McpError(f"MCP server {self.name!r} pipe broken: {e}")

    # -- protocol ---------------------------------------------------------
    def request(self, method: str, params=None, timeout: float = 30.0):
        """One JSON-RPC request; returns the 'result' payload or raises McpError."""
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
                raise McpError(f"MCP server {self.name!r}: timeout on {method!r}")
            resp = slot["resp"] or {}
        finally:
            with self._req_lock:
                self._pending.pop(rid, None)
        if "error" in resp:
            err = resp.get("error") or {}
            raise McpError(f"MCP server {self.name!r}: {err.get('message', err)}")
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

    def call_tool(self, name: str, arguments=None, timeout: float = 60.0) -> str:
        """tools/call; joins the text content parts. isError -> 'ERROR: ' prefix."""
        self.initialize()
        result = self.request("tools/call",
                              {"name": name, "arguments": arguments or {}},
                              timeout=timeout)
        parts = []
        for c in (result.get("content") or []):
            if isinstance(c, dict) and c.get("type") == "text":
                parts.append(str(c.get("text") or ""))
            elif isinstance(c, dict) and isinstance(c.get("text"), str):
                parts.append(c["text"])          # lenient: type omitted by sloppy servers
        text = "\n".join(p for p in parts if p) or "(no text content)"
        if result.get("isError"):
            return "ERROR: " + text
        return text

    def close(self):
        proc, self._proc = self._proc, None
        self._init_result = None
        self._tools = None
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


def get_servers(cfg) -> dict[str, McpServer]:
    """cfg.mcp_servers -> {name: live McpServer} (instances cached per name).
    Disabled and malformed entries are skipped with one console warning."""
    spec = getattr(cfg, "mcp_servers", None) or {}
    out: dict[str, McpServer] = {}
    if not isinstance(spec, dict):
        return out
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
        if entry.get("enabled", True) in (False, 0, "false", "no", "off"):
            continue
        with _LOCK:
            srv = _SERVERS.get(key)
            if srv is None:
                srv = McpServer(key, entry["command"],
                                entry.get("args") or [], entry.get("env") or {})
                _SERVERS[key] = srv
        out[key] = srv
    return out


def shutdown_all():
    with _LOCK:
        servers = list(_SERVERS.values())
        _SERVERS.clear()
    for s in servers:
        try:
            s.close()
        except Exception:
            pass


atexit.register(shutdown_all)
