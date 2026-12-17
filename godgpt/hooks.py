"""Hooks: user shell commands that gate or observe every tool call.

Modelled on Claude Code's hooks, kept deliberately small. Config lives at
<root>/.godgpt/hooks.json:

    {
      "PreToolUse":  [{"matcher": "run_command", "command": "python tools/guard.py"}],
      "PostToolUse": [{"matcher": "edit_file",   "command": "npm run lint --silent"}]
    }

Each matching hook runs `command` through the shell with a JSON payload on
stdin:  {"event", "tool", "args", "result", "ok"}  (result/ok only for
PostToolUse), plus env vars GODGPT_HOOK_EVENT / GODGPT_HOOK_TOOL.

Semantics:
- PreToolUse exit code 2  -> the tool call is BLOCKED; stderr (or stdout) is
  returned to the model as the reason, so it can adjust and retry.
- PostToolUse non-zero exit -> a note is appended to the tool result so the
  model sees the hook complained (the call already happened; no undo).
- A PreToolUse hook that times out, fails to run, or is cut short by Stop
  BLOCKS the call (a guard fails closed: no verdict means no tool); the hook's
  whole process tree is killed.
- A PostToolUse hook crash/timeout is silent: observers are a bonus, never a
  way to break the agent.

hooks.json comes with the folder, so nothing in it runs until the user trusts
that folder (/trust, see config.folder_trusted); the chat says when it is off.

The config file is cached by (path, mtime) so the hot path is one stat().
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from pathlib import Path

_TIMEOUT = 30.0
_LOCK = threading.Lock()
_cache: dict[str, tuple[tuple, list]] = {}


def _hooks_path(root) -> Path:
    return Path(root) / ".godgpt" / "hooks.json"


def _load(root) -> list:
    """[(event, matcher_re_or_None, command)] — cached by file mtime."""
    p = _hooks_path(root)
    try:
        st = p.stat()
        stamp = (str(p), st.st_mtime_ns, st.st_size)
    except OSError:
        with _LOCK:
            _cache.pop(str(p), None)
        return []
    with _LOCK:
        hit = _cache.get(str(p))
        if hit and hit[0] == stamp:
            return hit[1]
    out: list = []
    broken = ""
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        data = None
        broken = f"{type(e).__name__}: {e}"
    if isinstance(data, dict):
        broken = ""
        for event in ("PreToolUse", "PostToolUse"):
            for h in (data.get(event) or []):
                if not isinstance(h, dict):
                    continue
                cmd = str(h.get("command") or "").strip()
                if not cmd:
                    continue
                m = str(h.get("matcher") or "").strip()
                rx = None
                if m and m not in ("*", ".*"):
                    try:
                        rx = re.compile(m)
                    except re.error:
                        rx = re.compile(re.escape(m))
                out.append((event, rx, cmd))
    with _LOCK:
        _cache[str(p)] = (stamp, out, broken)
    return out


def load_errors(root) -> str:
    """'' or a one-line complaint when hooks.json exists but failed to parse
    (a silently-disabled guard is a security problem, so it must be visible)."""
    p = _hooks_path(root)
    try:
        st = p.stat()
        stamp = (str(p), st.st_mtime_ns, st.st_size)
    except OSError:
        return ""
    with _LOCK:
        hit = _cache.get(str(p))
        if hit and hit[0] == stamp:
            return hit[2] if len(hit) > 2 else ""
    _load(root)
    with _LOCK:
        hit = _cache.get(str(p))
        return hit[2] if hit and len(hit) > 2 else ""


def _matches(rx, tool_name: str) -> bool:
    if rx is None:
        return True
    return bool(rx.search(tool_name))


def _run(cmd: str, payload: dict, root, stop=None) -> tuple[int, str]:
    env = dict(os.environ)
    env["GODGPT_HOOK_EVENT"] = str(payload.get("event", ""))
    env["GODGPT_HOOK_TOOL"] = str(payload.get("tool", ""))
    # A PreToolUse hook is a guard: if it cannot give a verdict, fail CLOSED
    # (exit 2 = block) instead of silently allowing the call.
    pre = payload.get("event") == "PreToolUse"
    proc = None
    killed = threading.Event()      # Stop cut this hook short: no verdict
    over = threading.Event()        # the hook finished: the watcher can go
    try:
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kw["start_new_session"] = True       # own process group for killpg
        proc = subprocess.Popen(cmd, shell=True, cwd=str(root), env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True,
                                encoding="utf-8", errors="replace", **kw)
        # A hanging guard must not make Stop look dead: a watcher thread kills
        # the hook's whole tree the moment the agent's interrupt fires, so the
        # blocked communicate() below returns instead of eating the full 30s.
        if stop is not None:
            def _watch(p=proc):
                while not over.wait(0.05):
                    if stop.is_set():
                        if p.poll() is None:
                            killed.set()
                            _kill_tree(p)
                        return
            threading.Thread(target=_watch, daemon=True,
                             name="godgpt-hook-stop").start()
        try:
            so, se = proc.communicate(json.dumps(payload), timeout=_TIMEOUT)
        except subprocess.TimeoutExpired:
            # kill the whole tree: killing only cmd.exe/sh leaves grandchildren
            # holding the pipes and communicate() would block forever
            _kill_tree(proc)
            try:
                proc.communicate(timeout=5)
            except Exception:
                pass
            if pre:
                return 2, f"hook timed out after {_TIMEOUT:g}s: {cmd}"
            return 0, ""      # a hanging observer hook must not hang the agent
        if killed.is_set():
            # its exit code is ours (taskkill), not a verdict
            return (2, f"stopped before the hook answered: {cmd}") if pre else (0, "")
        out = (se or "").strip() or (so or "").strip()
        return int(proc.returncode or 0), out[:2000]
    except Exception as e:
        if proc is not None and proc.poll() is None:
            _kill_tree(proc)
        if pre:
            return 2, f"hook failed: {cmd}: {type(e).__name__}: {e}"[:2000]
        return 0, ""          # a broken observer hook is an absent hook
    finally:
        over.set()


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill the hook's shell and everything it started (mirrors tools/shell.py)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def fire(root, event: str, tool_name: str, args: dict,
         result: str = "", ok: bool = True, stop=None) -> tuple[bool, str]:
    """Run the hooks for one event. Returns (blocked, note):
    blocked=True only from PreToolUse exit 2; note is extra text for the model.
    `stop` (optional threading.Event, the agent's interrupt) kills a hanging
    hook immediately and skips the remaining hooks — a stalled guard must not
    serialize up to 30s per hook per tool call while Stop looks dead. A guard
    that was killed or skipped gave no verdict, so the call is blocked.
    Never raises."""
    try:
        hooks = [(rx, cmd) for (ev, rx, cmd) in _load(root) if ev == event
                 and _matches(rx, tool_name)]
    except Exception:
        return False, ""
    if not hooks:
        return False, ""
    from .config import folder_trusted
    if not folder_trusted(root):
        return False, ""
    payload = {"event": event, "tool": tool_name, "args": args,
               "result": result[:4000], "ok": ok}
    blocked, notes = False, []
    for rx, cmd in hooks:
        # interrupt between hooks: don't start the next one just to kill it
        if stop is not None and stop.is_set():
            if event == "PreToolUse":
                return True, f"stopped before the hook could run: {cmd}"[:2000]
            break
        code, out = _run(cmd, payload, root, stop=stop)
        if event == "PreToolUse" and code == 2:
            return True, (out or f"blocked by hook: {cmd}")[:2000]
        if code != 0:
            notes.append(f"hook {cmd!r} exit {code}: {out}"[:400])
    return blocked, "\n".join(notes)
