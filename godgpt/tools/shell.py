"""run_command: one shell tool (level "shell", approval-gated in safety=ask).

Commands run with the project root as cwd. On Windows that is PowerShell;
elsewhere /bin/sh.

Why not subprocess.run: it can neither be interrupted (Stop did nothing while
a command ran) nor survive a background child. When a command launches a
server (Start-Process / `cmd &`), the child inherits the stdout/stderr pipes,
and run() — even after its own timeout kills the shell — waits forever for an
EOF that never comes. Here the pipes are drained on daemon threads and the
wait polls three things: process exit, the deadline, and ctx.interrupt. A
stop or timeout kills the whole process tree; a normal exit stops waiting for
the pipes after a short grace, so a deliberately backgrounded server keeps
running and the tool still returns.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time

from . import CALL_ID, Tool

_DEFAULT_TIMEOUT = 120.0
_MAX_TIMEOUT = 600.0
_PIPE_GRACE = 1.5            # seconds to wait for pipe EOF after the shell exits
_CAP = 1_000_000             # bytes kept per stream (results are truncated later anyway)
_WIN = sys.platform == "win32"


def _fmt_timeout(t: float) -> str:
    return str(int(t)) if float(t).is_integer() else f"{t:g}"


def _drain(stream, buf: list, size: list, name: str = "", cb=None) -> None:
    last_emit = 0.0
    pending = [""]                        # text held back by the throttle
    try:
        while True:
            chunk = stream.read1(65536) if hasattr(stream, "read1") else stream.read(65536)
            if not chunk:
                break
            if size[0] < _CAP:
                buf.append(chunk[: _CAP - size[0]])
            size[0] += len(chunk)
            if cb is not None:
                pending[0] += chunk.decode("utf-8", "replace")
                now = time.monotonic()
                if now - last_emit >= 0.3:
                    last_emit = now
                    text, pending[0] = pending[0], ""
                    try:
                        cb(name, text[-4000:])
                    except Exception:
                        pass
    except (OSError, ValueError):
        pass
    if cb is not None and pending[0]:     # never swallow the tail of a fast command
        try:
            cb(name, pending[0][-4000:])
        except Exception:
            pass


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill the shell and everything it started (a stop must not leave a
    runaway build or server behind)."""
    try:
        if _WIN:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _decode(buf: list, size: int) -> str:
    s = b"".join(buf).decode("utf-8", "replace").replace("\r\n", "\n").strip()
    if size > _CAP:
        s += f"\n...[{size - _CAP} more bytes not captured]"
    return s


def _spawn(command: str, ctx) -> subprocess.Popen:
    """Popen the command with piped stdout/stderr, in its own process tree."""
    if _WIN:
        argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command]
        extra = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    else:
        argv = ["/bin/sh", "-c", command]
        extra = {"start_new_session": True}  # own process group → killpg reaches children
    return subprocess.Popen(argv, cwd=str(ctx.root), stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, **extra)


def _job_finish(proc, readers, out_b, out_n, err_b, err_n, cancel,
                deadline=None, timeout=None):
    """Job-side wait shared by background=true launches and adopted foreground
    runs: poll exit or the job's cancel event (never ctx.interrupt), then
    return the (status, exit, text) triple jobs.start wants. deadline is set
    only for a run a steer adopted: it keeps the timeout it was started with
    (an explicit Background click or background=true runs without one)."""
    why = ""
    while proc.poll() is None:
        if cancel.wait(0.2):
            why = "stopped"
            break
        if deadline is not None and time.monotonic() >= deadline:
            why = "timeout"
            break
    if why:
        _kill_tree(proc)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    grace_end = time.monotonic() + _PIPE_GRACE
    for t in readers:
        t.join(max(0.0, grace_end - time.monotonic()))
    out = _decode(out_b, out_n[0])
    err = _decode(err_b, err_n[0])
    tail = (f"--- stdout ---\n{(out or '(empty)')[-2000:]}\n"
            f"--- stderr ---\n{(err or '(empty)')[-1000:]}")
    if why == "stopped":
        return "stopped", None, f"[stopped] command killed\n{tail}"
    if why == "timeout":
        secs = _fmt_timeout(timeout) if timeout else "?"
        return "error", None, (f"ERROR: command timed out after {secs}s and was killed "
                               f"(the timeout of the steered call still applied)\n{tail}")
    return "done", proc.returncode, f"exit {proc.returncode}\n{tail}"


def _adopt(command, ctx, proc, readers, out_b, out_n, err_b, err_n, sink,
           deadline=None, timeout=None) -> str:
    """POST /api/tool/bg landed while this foreground call ran: hand the LIVE
    process and its capture buffers to the jobs registry. From here on it is a
    background=true job in every respect: same job record and /api/jobs entry,
    output streams to the Jobs strip, completion notice + job_wake, survives
    Stop, ends only by itself or jobs(kill)."""
    from ..jobs import get_jobs

    def fn(cancel, emit):
        sink[0] = emit                    # the live readers stream into the job now
        emit("info", f"$ {command}  (backgrounded while running)")
        for name, b, n in (("stdout", out_b, out_n), ("stderr", err_b, err_n)):
            so_far = _decode(b, n[0])     # what the tool row already showed
            if so_far:
                emit(name, so_far[-4000:] + "\n")
        return _job_finish(proc, readers, out_b, out_n, err_b, err_n, cancel,
                           deadline=deadline, timeout=timeout)

    job = get_jobs(ctx).start("shell", command[:100], fn,
                              ui=getattr(ctx, "ui", None), ctx=ctx)
    left = ""
    if deadline is not None:
        left = (f" Its timeout still applies (killed in about "
                f"{max(0, int(deadline - time.monotonic()))}s).")
    return (f"backgrounded as job {job['id']} — output keeps streaming to the Jobs "
            f"strip; read it later with the jobs tool.{left}")


def _start_background(command: str, ctx):
    """run_command(background=true): hand the whole spawn+drain to a job thread
    and return at once. The job SURVIVES the Stop button — only jobs(kill)
    ends it — so this path watches the job's cancel event, never ctx.interrupt,
    and applies no timeout deadline."""
    from ..jobs import get_jobs

    def fn(cancel, emit):
        try:
            proc = _spawn(command, ctx)
        except OSError as e:
            return "error", None, f"cannot run command: {e}"
        emit("info", f"$ {command}")
        out_b, err_b, out_n, err_n = [], [], [0], [0]
        cb = lambda name, text: emit(name, text)
        readers = [threading.Thread(target=_drain,
                                    args=(proc.stdout, out_b, out_n, "stdout", cb), daemon=True),
                   threading.Thread(target=_drain,
                                    args=(proc.stderr, err_b, err_n, "stderr", cb), daemon=True)]
        for t in readers:
            t.start()
        return _job_finish(proc, readers, out_b, out_n, err_b, err_n, cancel)

    job = get_jobs(ctx).start("shell", command[:100], fn,
                              ui=getattr(ctx, "ui", None), ctx=ctx)
    return (f"job {job['id']} started in background (shell): {command[:80]} — "
            f"check with jobs(action='list'), read output with "
            f"jobs(action='read', job={job['id']})")


def _run(args, ctx):
    command = str(args.get("command", "")).strip()
    if not command:
        return "ERROR: missing 'command'"
    if bool(args.get("background")):
        return _start_background(command, ctx)
    try:
        timeout = float(args.get("timeout") or _DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        timeout = _DEFAULT_TIMEOUT
    timeout = min(max(1.0, timeout), _MAX_TIMEOUT)
    interrupt = getattr(ctx, "interrupt", None)
    if interrupt is not None and interrupt.is_set():
        return "[stopped by user] (command not started)"
    try:
        proc = _spawn(command, ctx)
    except OSError as e:
        return f"ERROR: cannot run command: {e}"

    bufs = ([], []), ([0], [0])
    (out_b, err_b), (out_n, err_n) = bufs
    # the streaming sink is swappable: a mid-flight /api/tool/bg redirects the
    # still-running readers from the tool row to the job that adopts them
    sink = [getattr(getattr(ctx, "ui", None), "tool_output", None)]

    def cb(name, text):
        f = sink[0]
        if f is not None:
            f(name, text)
    from ..jobs import bg_cause, pop_bg
    call_id = CALL_ID.get()
    readers = [threading.Thread(target=_drain,
                                args=(proc.stdout, out_b, out_n, "stdout", cb), daemon=True),
               threading.Thread(target=_drain,
                                args=(proc.stderr, err_b, err_n, "stderr", cb), daemon=True)]
    for t in readers:
        t.start()

    deadline = time.monotonic() + timeout
    why = ""
    while proc.poll() is None:
        cause = bg_cause(ctx, call_id)    # Background button, or a steer of main
        if cause:
            # an explicit Background click means "let it run": no timeout. A
            # steer only freed main: the command keeps the timeout it was given
            return _adopt(command, ctx, proc, readers, out_b, out_n, err_b, err_n, sink,
                          deadline=deadline if cause == "steer" else None,
                          timeout=timeout)
        if interrupt is not None:
            if interrupt.wait(0.1):
                why = "stopped"
                break
        else:
            time.sleep(0.1)
        if time.monotonic() >= deadline:
            why = "timeout"
            break
    if why:
        _kill_tree(proc)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    if call_id:
        pop_bg(ctx, call_id)          # finished first: a late request is moot

    # After exit, a background child may still hold the pipes open: wait a
    # moment for EOF, then return with what we have instead of hanging.
    grace_end = time.monotonic() + _PIPE_GRACE
    for t in readers:
        t.join(max(0.0, grace_end - time.monotonic()))
    detached = any(t.is_alive() for t in readers)

    out = _decode(out_b, out_n[0])
    err = _decode(err_b, err_n[0])
    body = f"--- stdout ---\n{out or '(empty)'}\n--- stderr ---\n{err or '(empty)'}"
    if why == "stopped":
        return f"[stopped by user] command killed\n{body}"
    if why == "timeout":
        return (f"ERROR: command timed out after {_fmt_timeout(timeout)}s and was killed "
                f"(pass a larger timeout=, or start long-lived servers in the background)\n{body}")
    note = ("\n(note: a background process it started still holds the output pipe; "
            "its later output is not captured)") if detached else ""
    return f"exit {proc.returncode}\n{body}{note}"


TOOLS = [
    Tool("run_command", "Run a shell command in the project root. "
                        + ("PowerShell on Windows. Prefer short commands; capture long "
                           "output with Select-Object -Last 50 or pipe to Out-String. "
                           "Long-lived servers: start them in the background "
                           "(Start-Process / `&`) — the call returns once the shell exits. "
                           if _WIN else
                           "/bin/sh on this Linux host — PowerShell syntax will fail. "
                           "Prefer short commands; trim long output with `| tail -n 50`. "
                           "Long-lived servers: start them detached (`nohup CMD &`) — "
                           "the call returns once the shell exits. ") +
                        "A genuinely long job (builds, test suites, servers) can run with "
                        "background=true: you get a job id immediately and keep working; "
                        "manage it with the jobs tool.",
         {"type": "object", "properties": {
             "command": {"type": "string", "description": "the command line to run"},
             "timeout": {"type": "integer", "description": f"seconds (default {_DEFAULT_TIMEOUT:.0f}, max {_MAX_TIMEOUT:.0f})"},
             "background": {"type": "boolean",
                            "description": "run detached and return immediately with a job id; "
                                           "the command keeps running across Stop; manage with the jobs tool"}},
          "required": ["command"]}, _run, "shell"),
]
