"""Background jobs: long shell commands and task batches that outlive one turn.

The agent starts them with run_command(background=true) or task(background=true)
and keeps working. One JobRegistry per chat hangs on ctx._jobs (fork_worker
shares it by reference, so a worker can start a job on its parent's registry);
the `jobs` tool lists/reads/kills/waits. When a job finishes, notify_done()
drops a notice into the main agent's inbox (say) and pokes ctx.job_wake so an
idle chat starts a wake-up run (serve.py wires it; the CLI leaves it None —
its REPL picks the notice up on the next turn).

Job dicts are the wire contract (see serve.py /api/jobs and the SSE 'job'
event): id, kind, label, status, started, ended, exit, agent_ids. Everything
private is prefixed `_` and stripped by _public().
"""
from __future__ import annotations

import threading
import time

_LOCK = threading.Lock()          # guards lazy ctx._jobs creation (fork race)
_OUT_CAP = 200                    # output entries kept per job
_OUT_BYTES = 64_000               # byte budget per job's kept output
_TERM_CAP = 100                   # terminal (done/error/stopped) jobs kept per registry
_RESULT_CAP = 8_000               # _result chars kept per job (tail)
_TERMINAL = ("done", "error", "stopped")


def _task_room(ctx) -> int:
    """_result chars a task batch keeps: the task tool's own result limit (a
    steer turns a foreground fan-out into a job; nothing may be lost)."""
    try:
        from .agent import _result_limit
        return max(_RESULT_CAP, int(_result_limit(ctx.cfg, "task")))
    except Exception:
        return _RESULT_CAP


def _read_room(ctx) -> int:
    """jobs(read/wait) room for a task batch: its whole kept result, within
    what the jobs tool may return (tool_result_chars['jobs']) minus headers."""
    try:
        from .agent import _result_limit
        return max(500, min(_task_room(ctx), int(_result_limit(ctx.cfg, "jobs")) - 600))
    except Exception:
        return _RESULT_CAP


def get_jobs(ctx) -> "JobRegistry":
    """The chat's registry, lazily created under a lock: two threads starting
    a background job on a fresh ctx must not build two registries."""
    reg = getattr(ctx, "_jobs", None)
    if reg is not None:
        return reg
    with _LOCK:
        reg = getattr(ctx, "_jobs", None)
        if reg is None:
            reg = JobRegistry()
            try:
                ctx._jobs = reg
            except Exception:
                pass
    return reg


def _public(job: dict) -> dict:
    return {k: v for k, v in job.items() if not k.startswith("_")}


class JobRegistry:
    def __init__(self):
        self._lock = threading.Lock()
        self._next = 1
        self._jobs: dict[int, dict] = {}
        self._threads: dict[int, list] = {}
        self._bg: set = set()     # tool_call ids asked to background mid-flight (/api/tool/bg)

    # -- emitting --------------------------------------------------------------
    def _emit(self, job):
        cb = job.get("_cb")
        if cb is None:
            return
        # Snapshot under the lock: other threads mutate the job dict under
        # it (status/ended/exit/_result, _out churn), and iterating it out
        # here raised "dictionary changed size during iteration" — the
        # bare except below swallowed that, so the lifecycle event never
        # reached the webview Jobs strip. The callback runs OUTSIDE the
        # lock: it pushes onto SSE queues and must never hold it.
        with self._lock:
            pub = _public(job)
        try:
            cb(pub)
        except Exception:
            pass

    def _emit_output(self, job, stream, text):
        cb = job.get("_ocb")
        if cb is None:
            return
        try:
            cb(job["id"], stream, str(text)[:4000])
        except Exception:
            pass

    # -- lifecycle -------------------------------------------------------------
    def start(self, kind, label, fn, ui=None, ctx=None) -> dict:
        """Register a job and run fn(cancel_event, emit) on a daemon thread.
        fn returns (status, exit_code, result_text); raising means 'error'.
        emit(stream, text) records output and streams it to the ui, throttled
        per stream like shell.py's _drain."""
        cancel = threading.Event()
        with self._lock:
            jid = self._next
            self._next += 1
            job = {"id": jid, "kind": str(kind), "label": str(label or "")[:200],
                   "status": "running", "started": time.time(), "ended": None,
                   "exit": None, "agent_ids": [],
                   "_cancel": cancel, "_out": [], "_bytes": [0],
                   "_cb": getattr(ui, "job_event", None) if ui is not None else None,
                   "_ocb": getattr(ui, "job_output", None) if ui is not None else None,
                   "_result": ""}
            self._jobs[jid] = job
            # cap terminal jobs per registry: evict the oldest finished job so
            # a long-lived chat cannot accumulate unbounded job dicts/threads
            done_ids = [k for k, j in self._jobs.items() if j.get("status") in _TERMINAL]
            if len(done_ids) > _TERM_CAP:
                for k in sorted(done_ids)[:len(done_ids) - _TERM_CAP]:
                    self._jobs.pop(k, None)
                    self._threads.pop(k, None)
        self._emit(job)

        # a task batch keeps as much as the task tool itself may return
        rcap = _task_room(ctx) if (str(kind) == "task" and ctx is not None) else _RESULT_CAP
        state = {"last": {}, "pend": {}}

        def emit(stream, text):
            try:
                text = str(text)
            except Exception:
                return
            if not text:
                return
            s = str(stream)
            with self._lock:
                # ring behaviour: when over budget, drop the OLDEST chunks so
                # the tail (what happened last) is kept, never the head
                # (count what is KEPT: the uncut length is never given back, and
                # one big chunk would leave the buffer over budget for good)
                part = text[-4000:]
                job["_out"].append((s, part))
                job["_bytes"][0] += len(part)
                while (len(job["_out"]) > _OUT_CAP or job["_bytes"][0] > _OUT_BYTES) \
                        and job["_out"]:
                    _, old = job["_out"].pop(0)
                    job["_bytes"][0] -= len(old)
            if job.get("_ocb") is None:
                return
            now = time.monotonic()
            if now - state["last"].get(s, 0.0) >= 0.3:
                state["last"][s] = now
                text = state["pend"].pop(s, "") + text
                self._emit_output(job, s, text[-4000:])
            else:
                state["pend"][s] = (state["pend"].get(s, "") + text)[-4000:]

        def _runner():
            status, code, result = "error", None, ""
            try:
                status, code, result = fn(cancel, emit)
            except Exception as e:
                status, result = "error", f"{type(e).__name__}: {e}"
            for s, txt in list(state["pend"].items()):   # never swallow the tail
                state["pend"][s] = ""
                self._emit_output(job, s, txt)
            with self._lock:
                job["status"] = status if status in _TERMINAL else "done"
                job["ended"] = time.time()
                job["exit"] = code
                if result:
                    job["_result"] = str(result)[-rcap:]   # keep the tail, capped
            self._emit(job)
            if ctx is not None:
                notify_done(ctx, job)

        t = threading.Thread(target=_runner, daemon=True, name=f"godgpt-job-{jid}")
        with self._lock:
            self._threads[jid] = [t]
        t.start()
        return job


# -- module-level API (what the jobs tool and the shell/task tools call) -----

_BG_CAP = 256                     # stale /api/tool/bg ids kept at most


def bg_requests(ctx) -> set:
    """The chat's set of tool_call ids the user asked to background while they
    run (POST /api/tool/bg). It lives on the JobRegistry, which forked workers
    share by reference; ctx.bg_requests is an alias for the same set."""
    reg = get_jobs(ctx)
    try:
        if getattr(ctx, "bg_requests", None) is not reg._bg:
            ctx.bg_requests = reg._bg
    except Exception:
        pass
    return reg._bg


def request_bg(ctx, call_id) -> str:
    """Flag a running foreground call for backgrounding (shell.py's wait loop
    consumes it). A call that finished first never consumes its flag; the cap
    evicts such stale ids."""
    cid = str(call_id or "").strip()
    if not cid:
        return ""
    reg = get_jobs(ctx)
    s = bg_requests(ctx)
    with reg._lock:
        while len(s) >= _BG_CAP:
            s.pop()
        s.add(cid)
    return cid


def pop_bg(ctx, call_id) -> bool:
    """Remove call_id's flag; True when it was set. Creates nothing, so it is
    cheap in a 0.1 s poll loop."""
    reg = getattr(ctx, "_jobs", None)
    cid = str(call_id or "")
    if reg is None or not cid:
        return False
    with reg._lock:
        if cid in reg._bg:
            reg._bg.discard(cid)
            return True
    return False


def bg_cause(ctx, call_id) -> str:
    """Why this running foreground call should become a job now: 'button'
    (the user pressed Background on it), 'steer' (the main agent was
    steered), or '' (stay put). Stop beats steer; a forked worker owns a
    steer_event nobody sets."""
    if pop_bg(ctx, call_id):
        return "button"
    stop = getattr(ctx, "interrupt", None)
    if stop is not None and stop.is_set():
        return ""
    steer = getattr(ctx, "steer_event", None)
    return "steer" if (steer is not None and steer.is_set()) else ""


def wants_bg(ctx, call_id) -> bool:
    """Should this running foreground call become a job now? Yes when the user
    pressed Background on it, or steered the main agent: the steered message
    must not wait for a long command or fan-out, and the work is not lost. A
    forked worker owns a steer_event nobody sets, so its calls stay put. Stop
    beats steer: a stopped call ends, it does not live on as a job."""
    return bool(bg_cause(ctx, call_id))


def list_jobs(ctx) -> list:
    reg = getattr(ctx, "_jobs", None)
    if reg is None:
        return []
    with reg._lock:
        return [_public(j) for j in sorted(reg._jobs.values(), key=lambda j: j["id"])]


def read_job(ctx, jid, max_chars: int = 8000) -> str:
    reg = getattr(ctx, "_jobs", None)
    job = reg._jobs.get(jid) if reg is not None else None
    if job is None:
        return f"ERROR: no job {jid}"
    with reg._lock:
        chunks = list(job["_out"])
        result = job.get("_result") or ""
    body = "".join(t if s == "stdout" else f"[{s}] {t}" for s, t in chunks)
    if result:
        body = (body + "\n" + result) if body else result
    try:
        n = max(500, int(max_chars))
    except (TypeError, ValueError):
        n = 8000
    if job.get("kind") == "task":
        n = max(n, _read_room(ctx))   # the whole batch, as the task tool returned it
        if len(body) > n and result and len(result) <= n:
            body = result             # the progress lines go before any report does
    if len(body) > n:
        body = "…" + body[-n:]
    ex = "" if job.get("exit") is None else f" exit={job['exit']}"
    return (f"job {job['id']} ({job['kind']}) {job['status']}{ex} · {job['label']}\n"
            + (body or "(no output captured)"))


def kill_job(ctx, jid) -> bool:
    """Ask a running job to stop (its fn owns the actual teardown). Returns
    True when a running job was found."""
    reg = getattr(ctx, "_jobs", None)
    job = reg._jobs.get(jid) if reg is not None else None
    if job is None or job.get("status") != "running":
        return False
    try:
        job["_cancel"].set()
    except Exception:
        pass
    return True


def wait_job(ctx, jid, timeout) -> str:
    """Poll until the job reaches a terminal status or the timeout (cap 600s)
    passes; returns the last status ('unknown' when there is no such job)."""
    reg = getattr(ctx, "_jobs", None)
    if reg is None or jid not in reg._jobs:
        return "unknown"
    try:
        secs = min(max(0.0, float(timeout)), 600.0)
    except (TypeError, ValueError):
        secs = 60.0
    deadline = time.monotonic() + secs
    # Stop/Steer must interrupt a waiting agent, not just streams and shell:
    # the wait loop polls the interrupt events alongside the job status.
    stop = getattr(ctx, "stop_event", None)
    main_stop = getattr(ctx, "main_interrupt", None) or stop
    job = reg._jobs.get(jid)        # keep the dict: the registry may evict it
    if job is None:
        return "unknown"
    while True:
        with reg._lock:
            status = job.get("status", "unknown")
        if status != "running" or time.monotonic() >= deadline:
            return status
        if stop is not None and stop.is_set():
            return "stopped"
        if main_stop is not None and main_stop is not stop and main_stop.is_set():
            # main_interrupt is Stop OR Steer: report what the JOB is doing, or
            # the caller tells the model "it keeps running" about a finished job
            with reg._lock:
                status = job.get("status", "unknown")
            return f"steered (job {status})"
        time.sleep(0.25)


def notify_done(ctx, job) -> None:
    """Tell the MAIN agent its background job finished: say() lands in the
    inbox of the running turn (drained at the next step); job_wake starts a
    wake-up run when the chat sits idle."""
    try:
        main = getattr(ctx, "last_main_agent", None)
        if main is not None:
            main.say(f"[background job {job['id']} ({job['kind']}) {job['status']}: "
                     f"{job['label']} — read with jobs(action='read', job={job['id']})]")
    except Exception:
        pass
    wake = getattr(ctx, "job_wake", None)
    if wake is not None:
        try:
            wake()
        except Exception:
            pass
