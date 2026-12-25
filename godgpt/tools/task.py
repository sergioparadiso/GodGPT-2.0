"""task: delegate bounded investigations to worker subagents.

Workers run in parallel threads with fresh, small context and read-only
tools. run_task lives in godgpt/subagent.py (drives a mini agent loop with the
worker role); importing it lazily keeps this module importable on its own.
"""
from __future__ import annotations

import contextlib
import contextvars
import re
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from . import CALL_ID, Tool
from ..prompt import role_defs

MAX_TASKS = 4          # default fan-out cap; cfg.max_workers overrides
_MAX_REPORT = 3000


def _cap(ctx) -> int:
    """How many workers may run at once (config knob, default MAX_TASKS)."""
    try:
        return max(1, int(getattr(ctx.cfg, "max_workers", 0) or MAX_TASKS))
    except (TypeError, ValueError):
        return MAX_TASKS


def _depth_cap(ctx) -> int:
    """How many levels of workers the org may have (1 = flat, 2 = managers
    can staff their own team, ...)."""
    try:
        return max(1, int(getattr(ctx.cfg, "max_delegate_depth", 1) or 1))
    except (TypeError, ValueError):
        return 1


def _may_have_task(ctx) -> bool:
    """May a worker forked from this ctx get the task tool itself?"""
    return getattr(ctx, "_delegate_depth", 0) + 2 <= _depth_cap(ctx)


def _can_delegate(ctx) -> bool:
    """May this ctx (a worker running _task) delegate one level deeper?"""
    return getattr(ctx, "_delegate_depth", 0) + 1 <= _depth_cap(ctx)


_COND_LOCK = threading.Lock()     # guards lazy creation of the slot Condition


def _limit(ctx) -> int:
    """Live workers allowed tree-wide at once (0 = unlimited). Swarm mode has
    its own backstop: with the calling agent in swarm mode and
    max_total_workers left at 0, the cap is cfg.swarm_max_total_workers, so
    "fan out everything" still cannot fork the machine."""
    try:
        lim = int(getattr(ctx.cfg, "max_total_workers", 0) or 0)
    except (TypeError, ValueError):
        lim = 0
    if lim > 0:
        return lim
    if _swarm_on(ctx):
        try:
            return max(0, int(getattr(ctx.cfg, "swarm_max_total_workers", 0) or 0))
        except (TypeError, ValueError):
            return 0
    return 0


def _swarm_on(ctx) -> bool:
    """Is the AGENT that owns this ctx in swarm mode? The flag lives on the
    live Agent (Agent.set_swarm); run_task copies it onto each worker ctx so a
    manager's team inherits its chat's mode. Falls back to cfg.swarm when no
    live agent is reachable (a bare Ctx in tests, a one-shot run)."""
    if getattr(ctx, "swarm", False):
        return True
    try:
        inst = (getattr(ctx, "agent_index", None) or {}).get(
            getattr(ctx, "current_agent_id", None))
        if inst is None:
            inst = getattr(ctx, "last_main_agent", None)
        if inst is not None:
            return bool(getattr(inst, "swarm", False))
    except Exception:
        pass
    return bool(getattr(ctx.cfg, "swarm", False))


def _worker_timeout(ctx) -> float:
    """Wall-clock seconds one worker may take before it is cancelled
    (cfg.worker_timeout; 0 or garbage = no deadline)."""
    try:
        return max(0.0, float(getattr(ctx.cfg, "worker_timeout", 0) or 0))
    except (TypeError, ValueError):
        return 0.0


# A worker that ignores its cancel event (a blocked socket read, a tool that
# never polls it) must not hold its slot and its batch hostage: past the
# deadline plus this grace the engine writes the timeout report itself and
# takes the slot back — the late thread then releases nothing, because one()
# finds box["held"] cleared.
_TIMEOUT_GRACE = 15.0


def _steal_slot(ctx, box) -> None:
    """Take a stuck worker's slot back for it. Clears box["held"] first so the
    worker's own finally releases nothing when it eventually returns."""
    slots = getattr(ctx, "_worker_slots", None)
    if not isinstance(box, dict) or slots is None:
        return
    cond = _slots_cond(slots)
    with cond:
        held, box["held"] = box.get("held"), False
        box["closed"] = True
        box["stolen"] = True
    if held:
        _release_slot(ctx)


def _partial_report(handle) -> str:
    """What a cancelled or timed-out worker DID deliver: its agent's own last
    words (subagent._run_marked sets final_report in a finally), so a deadline
    hands the orchestrator the partial progress instead of losing it."""
    try:
        text = str(getattr((handle or {}).get("agent"), "final_report", "") or "").strip()
        if text:
            return text
    except Exception:
        pass
    return ""


@contextlib.contextmanager
def _pool(cap: int):
    """A ThreadPoolExecutor that does NOT wait for a wedged worker on the way
    out: `with ThreadPoolExecutor(...)` calls shutdown(wait=True), which would
    hand the batch back to a thread that already ignored its cancel event (the
    deadline reported it and took its slot back — see the engine's sweep). The
    straggler keeps running as a daemon-ish thread and releases nothing."""
    pool = ThreadPoolExecutor(max_workers=cap)
    try:
        yield pool
    finally:
        pool.shutdown(wait=False)


# the status words of the batch_progress contract
_STATUSES = ("queued", "running", "done", "limit", "stuck", "stopped", "error", "timeout")


def _worker_status(res) -> str:
    """The status word one worker's result maps to in the batch payload."""
    st = str((res or {}).get("status") or "")
    return st if st in _STATUSES else "error"


def _slots_cond(slots):
    """The Condition that wakes slot waiters, built lazily on the pool's OWN
    lock so plain `with slots["lock"]` users stay consistent with it."""
    c = slots.get("cond")
    if c is None:
        with _COND_LOCK:
            c = slots.get("cond")
            if c is None:
                c = threading.Condition(slots["lock"])
                slots["cond"] = c
    return c


def _take_slot(ctx, stop=None, nowait=False) -> str:
    """Take one live-worker slot from the tree-wide budget
    (cfg.max_total_workers, 0 = unlimited). Returns 'taken' (counted: the
    caller must _release_slot()), 'free' (no budget in force), 'busy' (nowait
    and full) or 'stopped' (stop set while waiting). A full org QUEUES the
    worker on the pool's Condition, woken by every release (release 1.0.18)."""
    slots = getattr(ctx, "_worker_slots", None)
    if slots is None or _limit(ctx) <= 0:
        return "free"
    cond = _slots_cond(slots)
    with cond:
        while True:
            lim = _limit(ctx)            # re-read: Settings may change it mid-wait
            if lim <= 0:
                return "free"
            if slots["n"] < lim:
                slots["n"] += 1
                return "taken"
            if nowait:
                return "busy"
            if stop is not None and stop.is_set():
                return "stopped"
            cond.wait(0.25)              # timed: the stop check is a poll


def _slot(ctx) -> bool:
    """Non-blocking take (kept for callers that must not wait). Caller must
    _release_slot()."""
    return _take_slot(ctx, nowait=True) != "busy"


def _release_slot(ctx):
    slots = getattr(ctx, "_worker_slots", None)
    if slots is None:
        return
    cond = _slots_cond(slots)
    with cond:
        if slots["n"] > 0:
            slots["n"] -= 1
        cond.notify_all()


def _lend_slot(ctx) -> bool:
    """A manager (a worker whose one() holds a slot: run_task puts that
    one()'s box on its ctx) is about to wait on its own sub-workers: give the
    slot back to the pool meanwhile, or a full budget deadlocks (the team
    waits for the slot its manager holds). Parallel task calls of the same
    manager share one lend."""
    box = getattr(ctx, "_slot_box", None)
    slots = getattr(ctx, "_worker_slots", None)
    if not isinstance(box, dict) or slots is None:
        return False
    cond = _slots_cond(slots)
    with cond:
        if box.get("closed"):
            return False
        if box.get("held"):
            box["held"] = False
            box["lent"] = 1
            if slots["n"] > 0:
                slots["n"] -= 1
            cond.notify_all()
            return True
        if box.get("lent", 0) > 0:
            box["lent"] += 1
            return True
    return False


def _reclaim_slot(ctx, stop=None) -> None:
    """The manager's fan-out is over: take a slot again before it goes on
    thinking (waits like any worker; on stop it gives up and finishes
    off-budget — its one() then releases nothing)."""
    box = getattr(ctx, "_slot_box", None)
    slots = getattr(ctx, "_worker_slots", None)
    if not isinstance(box, dict) or slots is None:
        return
    cond = _slots_cond(slots)
    with cond:
        box["lent"] = max(0, box.get("lent", 0) - 1)
        if box["lent"] > 0:
            return                   # a parallel fan-out of this manager still runs
        while not box.get("closed"):
            lim = _limit(ctx)
            if lim <= 0:
                return
            if slots["n"] < lim:
                slots["n"] += 1
                box["held"] = True
                return
            if stop is not None and stop.is_set():
                return
            cond.wait(0.25)


def _claude_unasked(ctx, role: str, model: str) -> bool:
    """A Claude alias would move this worker from the configured server to the
    user's subscription: only on their word. Named profiles and a worker role
    that already runs on Claude are the user's own configuration."""
    from .. import llm
    from ..agent import user_wants_claude
    roles = getattr(ctx.cfg, "roles", None) or {}
    if (model in roles or not llm.is_claude_alias(model)
            or not getattr(ctx.cfg, "claude_enabled", False)):
        return False
    # endpoint_of, not the raw config: a worker role written as "opus" already
    # runs on Claude (it is rerouted to the CLI), so an "opus" pick changes nothing
    ep = ctx.endpoint_of(role if role in roles else "worker")
    return ep.provider not in llm.CLAUDE_CLI_PROVIDERS and not user_wants_claude(ctx)


# ProviderError texts a stronger model cannot fix: the account/server is out
# of quota, or the prompt itself is too big. Escalating only burns the
# orchestrator's budget (often Claude) on the same failure.
_NO_ESCALATE = ("rate limit", "rate_limit", "ratelimit", "usage limit", "hit your",
                "5-hour limit", "weekly limit", "out of credits", "quota",
                "http 429", "too many requests", "prompt too long",
                "prompt is too long")


def _unfixable_error(res) -> bool:
    """A provider error caused by a usage/rate limit or 'prompt too long'."""
    if res.get("status") != "error":
        return False
    rep = str(res.get("report") or "").lower()
    if not (rep.startswith("[provider error]") or rep.startswith("error:")):
        return False
    if any(n in rep for n in _NO_ESCALATE):
        return True
    # the product's own patterns too, so a new wording added there (credit
    # balance, out of extra usage, a server's context-size refusal) never
    # escalates by being missing from the list above
    from .. import llm
    from ..claude_cli import _QUOTA_RE
    return bool(_QUOTA_RE.search(rep)) or llm.overflow_limit(rep) is not None


_REPORTS_KEEP = 50


def _save_report(ctx, text: str, n: int) -> str:
    """Write a cut worker report in full to .godgpt/reports/<ts>_<chat>_<n>.md
    (unique name, newest 50 kept) and return its root-relative path ('' on
    failure): the truncation line names it so the orchestrator can read it."""
    try:
        d = Path(getattr(ctx, "root", None) or ".") / ".godgpt" / "reports"
        d.mkdir(parents=True, exist_ok=True)
        chat = re.sub(r"[^A-Za-z0-9_-]", "",
                      str(getattr(ctx, "session_name", "") or ""))[:40] or "main"
        now = time.time()
        ts = time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + f"-{int(now * 1000) % 1000:03d}"
        k = 1
        while True:
            name = f"{ts}_{chat}_{n}" + (f"-{k}" if k > 1 else "") + ".md"
            try:
                with open(d / name, "x", encoding="utf-8") as fh:
                    fh.write(text)
                break
            except FileExistsError:
                k += 1
    except Exception:
        return ""
    try:
        olds = sorted(d.glob("*.md"), key=lambda q: (q.stat().st_mtime, q.name))
        for q in olds[:-_REPORTS_KEEP]:
            try:
                q.unlink()
            except OSError:
                pass
    except Exception:
        pass
    return f".godgpt/reports/{name}"


# a summary heading/line a worker writes: '## Summary', '**TL;DR**', 'SUMMARY:'
_SUMMARY_RE = re.compile(
    r"^[ \t>]*(?:#{1,6}[ \t]*|\*\*)?(?:tl;?dr|summary|bottom line|key findings)\b[^\n]*$",
    re.I | re.M)
_MID_CUT = "\n[... middle of the report cut ...]\n"


def _cut_report(rep: str, room: int) -> str:
    """Cut a worker report to at most room chars without losing its summary.

    A plain head cut drops the conclusions a worker writes last, and the
    orchestrator then re-reads the code to recover them. When the last
    summary section lies past the head, keep the head plus that section
    (at most half the room) instead of the first room chars only."""
    if len(rep) <= room:
        return rep
    hits = list(_SUMMARY_RE.finditer(rep))
    if not hits:
        return rep[:room]
    if hits[0].start() < room // 2:
        return rep[:room]   # a summary up front (as workers are told) survives a head cut
    m = hits[-1]
    sec = rep[m.start():]
    nxt = re.search(r"^#{1,6}[ \t]", rep[m.end():], re.M)
    if nxt:
        sec = rep[m.start():m.end() + nxt.start()]
    sec = sec[:room // 2].rstrip()
    if m.start() < room // 2 or m.start() + len(sec) <= room:
        return rep[:room]   # the head cut already shows the summary
    return rep[:room - len(sec) - len(_MID_CUT)] + _MID_CUT + sec


def _permitted(ctx, name: str) -> bool:
    if name == "task":
        return _may_have_task(ctx)   # only managers, only within the depth cap
    t = ctx.registry.tools.get(name)
    if t is None:
        return False
    return (t.level == "read" or ctx.safety in ("auto", "yolo")
            or name in getattr(ctx, "session_allow", set()))


def _default_tools(ctx) -> list[str]:
    # "task" is never part of the default kit — only a role that explicitly
    # lists it (manager) gets it, and then only within the depth cap.
    # "ask_user" is out too: workers cannot ask the user (it would block).
    return [n for n in sorted(ctx.registry.tools)
            if n not in ("task", "ask_user")
            and _permitted(ctx, n) and ctx.registry.tools[n].level == "read"]


def _task(args, ctx):
    raw = args.get("tasks")
    if isinstance(raw, dict):
        raw = [raw]
    if raw is None and str(args.get("prompt", "")).strip():
        # Some provider tool-call parsers drop the "tasks" wrapper and hand us
        # the single entry's fields flattened at the top level (seen live:
        # {role, model, prompt} with no tasks). Accept the shorthand.
        raw = [dict(args)]
    if not isinstance(raw, list) or not raw:
        return "ERROR: pass tasks: [{\"prompt\": \"...\", \"tools\": [...]?}, ...] — one entry per independent investigation"

    notes = []
    cap = _cap(ctx)
    # cap limits how many run AT ONCE; the engine below queues the rest

    personas, role_tools = role_defs(ctx.cfg, getattr(ctx, "root", None))
    if not _can_delegate(ctx):
        return (f"ERROR: delegation depth limit reached "
                f"(max_delegate_depth={_depth_cap(ctx)}) — do this job yourself "
                f"with your own tools and report what you found.")
    allowed = _default_tools(ctx)
    if not allowed:
        return ("ERROR: no tools permitted for subagents (check safety/allow rules); "
                "do it yourself with read tools.")

    specs = []
    refused = []           # Claude picks the user never asked for
    for spec in raw:
        if isinstance(spec, str):
            spec = {"prompt": spec}
        if not isinstance(spec, dict) or not str(spec.get("prompt", "")).strip():
            notes.append("skipped an entry without a 'prompt'")
            continue
        # role: a company job title (researcher|builder|tester|reviewer). It
        # picks a persona for the worker prompt and a default toolset; an
        # explicit "tools" list always wins.
        role = str(spec.get("role") or "").strip().lower()
        if role and role not in personas:
            notes.append(f"unknown role {role!r} ignored "
                         f"(known: {', '.join(sorted(personas))})")
            role = ""
        want = spec.get("tools")
        picked = allowed
        if role and not want:
            extra = [n for n in role_tools.get(role, [])
                     if n in ctx.registry.tools and _permitted(ctx, n)]
            picked = list(dict.fromkeys(allowed + extra))
        if want:
            if isinstance(want, str):
                want = [want]
            want = [str(n) for n in want]
            ok_level = lambda t: (t.level == "read" or (role and t.name in role_tools.get(role, [])))
            picked = [n for n in dict.fromkeys(want) if _permitted(ctx, n)
                      and ok_level(ctx.registry.tools[n])]
            dropped = [n for n in want if n not in picked]
            if dropped:
                notes.append(f"worker tools dropped (not read-only or not allowed): {', '.join(dropped)}")
            if not picked:
                picked = allowed
        # model: a named profile from config roles, or any model id the server
        # hosts. The orchestrator picks per task — small model for mechanical
        # jobs, big model for reasoning. Empty falls back to the worker role.
        model = str(spec.get("model") or "").strip()
        if model and _claude_unasked(ctx, role, model):
            refused.append(model)
            model = ""
        try:
            budget = max(0, min(int(spec.get("max_steps") or 0), 500))
        except (TypeError, ValueError):
            budget = 0          # 0 = fall back to cfg.worker_max_steps in run_task
        # wave: execution phase. Wave 0 runs first; wave k starts only once
        # every wave < k has finished and then receives their reports. Bad
        # input (non-int, negative) clamps to 0 so a typo never reorders the run.
        try:
            wave = max(0, int(spec.get("wave") or 0))
        except (TypeError, ValueError):
            wave = 0
        # needs: explicit 1-based task numbers this task waits for (finer than
        # waves: a builder starts when ITS researcher returns, not when all of
        # wave 0 does). Validated against the spec list below, in the engine.
        raw_needs = spec.get("needs")
        if isinstance(raw_needs, (int, str)):
            raw_needs = [raw_needs]
        needs = []
        for n in (raw_needs or []):
            try:
                needs.append(int(n))
            except (TypeError, ValueError):
                notes.append(f"need {n!r} is not a task number — ignored")
        specs.append({"prompt": str(spec["prompt"]).strip(), "tools": picked,
                      "model": model, "max_steps": budget, "role": role,
                      "wave": wave, "needs": needs})
    if not specs:
        return "ERROR: no valid tasks — each entry needs a non-empty 'prompt'"
    if refused:
        msg = (f"model {', '.join(sorted(set(refused)))} not used for {len(refused)} task(s): "
               "the user did not ask for Claude workers in this chat, the default worker "
               "model ran instead")
        notes.append(msg)
        try:
            ctx.ui.info("task: " + msg)
        except Exception:
            pass

    try:
        from ..subagent import run_task  # lazy: written in parallel with this file
    except Exception as e:
        return (f"ERROR: task support unavailable ({type(e).__name__}: {e}); "
                f"do it yourself with read tools.")

    # each worker is told who else is in its batch (presence.py)
    names = [f"wave {s['wave']}, {s['role'] or 'worker'}: "
             + " ".join(s["prompt"].split())[:80] for s in specs]
    for k, s in enumerate(specs):
        s["_team"] = names[:k] + names[k + 1:]

    # --- swarm progress ------------------------------------------------------
    # ui.batch_progress(payload) is the contract the server broadcasts as the
    # SSE event "batch" (ServeUI.batch_progress). Emitted at batch start, on
    # every worker start and finish, and once more with final=True. A UI
    # without the method (a plain ConsoleUI, a worker's stamped UI) gets
    # nothing: every call is guarded by the getattr below.
    batch = {"id": "b" + uuid.uuid4().hex[:8],
             "owner": getattr(ctx, "current_agent_id", None) or "main",
             "label": " ".join(str(specs[0].get("prompt") or "").split())[:60],
             "total": len(specs), "t0": time.monotonic(),
             "workers": [{"i": k + 1,
                          "label": " ".join(str(s.get("prompt") or "").split())[:60],
                          "status": "queued", "agent": None}
                         for k, s in enumerate(specs)]}
    _progress = getattr(getattr(ctx, "ui", None), "batch_progress", None)
    # the engine thread, worker threads (_worker_note) and the deadline sweep
    # all touch the rows: one re-entrant lock keeps every frame consistent
    # (done + running + queued never exceeds total) and in order
    _emit_lock = threading.RLock()

    def _emit(final: bool = False) -> None:
        if not callable(_progress):
            return
        with _emit_lock:
            _emit_locked(final)

    def _emit_locked(final: bool) -> None:
        ws = batch["workers"]
        n = lambda *st: sum(1 for w in ws if w["status"] in st)  # noqa: E731
        try:
            _progress({"batch": batch["id"], "owner": batch["owner"],
                       "label": batch["label"], "total": batch["total"],
                       "done": n("done"),
                       "failed": n("limit", "stuck", "stopped", "error", "timeout"),
                       "running": n("running"), "queued": n("queued"),
                       "elapsed": round(time.monotonic() - batch["t0"], 1),
                       "final": bool(final), "workers": [dict(w) for w in ws]})
        except Exception:
            pass

    def _worker_begin(i: int, seq: int) -> None:
        """A worker really started: its row takes the task number it will be
        reported under (start order, not spec order) and turns running."""
        try:
            with _emit_lock:
                row = batch["workers"][i]
                row["i"] = seq
                row["status"] = "running"
                _emit()
        except Exception:
            pass

    def _worker_end(i: int, res) -> None:
        try:
            with _emit_lock:
                batch["workers"][i]["status"] = _worker_status(res)
                _emit()
        except Exception:
            pass

    def _worker_note(handle, agent_id) -> None:
        """run_task calls this (spec["_worker_handle"]["on_note"]) the moment
        the worker has a hub id, so the UI row can point at it — that is what
        the Agents tab's cancel button and the deadline both act on."""
        try:
            i = (handle or {}).get("i")
            if i is not None:
                with _emit_lock:
                    batch["workers"][i]["agent"] = agent_id
                    _emit()
        except Exception:
            pass

    def one(spec, stop=None, handle=None):
        # max_total_workers reached: queue for a slot (woken by every release,
        # given up on Stop/cancel) instead of failing the worker
        got = _take_slot(ctx, nowait=True)
        if got == "busy":
            try:
                ctx.ui.info(f"task: org at full staff (max_total_workers="
                            f"{_limit(ctx)}) — worker waits for a free slot")
            except Exception:
                pass
            got = _take_slot(ctx, stop=stop)
        if got == "stopped":
            return {"report": "[stopped while waiting for a free worker slot]",
                    "status": "stopped", "model": str(spec.get("model") or ""),
                    "steps": 0, "ok": False}
        # the slot travels with the worker (run_task puts the box on its ctx):
        # a manager lends it back while it waits on its own sub-workers
        box = {"held": got == "taken", "lent": 0, "closed": False}
        spec = dict(spec)
        spec["_slot_box"] = box
        # handle: the mailbox between this batch and the worker thread.
        # run_task publishes the worker's OWN cancel event into it (the very
        # signal POST /api/agent/stop uses — serve_cmds.stop_worker), so the
        # wall-clock deadline cancels through the existing per-worker stop
        # mechanism; it also carries the worker's hub id and Agent instance for
        # the progress line and its partial report.
        handle = {} if handle is None else handle
        handle["box"] = box
        spec["_worker_handle"] = handle

        def _fire_deadline():
            handle["timed_out"] = True
            handle["t_out"] = time.monotonic()
            # the batch's own event (always there, watched by the worker's
            # interrupt — subagent._fork) and, once run_task published it, the
            # worker's own cancel event: the same signal the Agents tab's
            # cancel button pulls (serve_cmds.stop_worker)
            for key in ("deadline", "stop"):
                try:
                    ev = handle.get(key)
                    if ev is not None:
                        ev.set()
                except Exception:
                    pass
            try:
                ctx.ui.info(f"task: worker over its {tmo:g}s wall-clock deadline "
                            "— cancelling it")
            except Exception:
                pass

        # a manager only waits on its own team, and every one of its workers
        # carries its own deadline: cancelling the manager would just orphan
        # their reports, so managers are exempt (see cfg.worker_timeout)
        tmo = (0.0 if str(spec.get("role") or "").strip().lower() == "manager"
               else _worker_timeout(ctx))
        watchdog = None
        if tmo > 0:
            watchdog = threading.Timer(tmo, _fire_deadline)
            watchdog.daemon = True
            watchdog.name = "godgpt-worker-deadline"
            watchdog.start()
        try:
            res = _one_inner(spec)
        finally:
            if watchdog is not None:
                watchdog.cancel()
            held = False
            slots = getattr(ctx, "_worker_slots", None)
            if slots is not None:
                with _slots_cond(slots):
                    box["closed"] = True
                    held, box["held"] = box.get("held"), False
            if held:
                _release_slot(ctx)
        if handle.get("timed_out"):
            # the deadline fired: whatever came back counts as a TIMEOUT, and
            # the partial work is kept (the worker's own words beat our note)
            res = dict(res or {})
            body = str(res.get("report") or "").strip() or _partial_report(handle)
            res["report"] = ((body + "\n") if body else "") + (
                f"[worker cancelled: over its {tmo:g}s wall-clock deadline "
                "(cfg.worker_timeout) — the text above is partial work, not an answer]")
            res["status"] = "timeout"
            res["ok"] = False
            # the deadline cancels through the worker's own stop event, so the
            # worker closed its hub record as a user stop: say what happened
            try:
                from ..ui_stamp import hub_mark
                ag = handle.get("agent")
                if ag is not None:
                    hub_mark(ag, status="timeout",
                             result=f"[timed out after {tmo:g}s]")
            except Exception:
                pass
        return res

    def _one_inner(spec):
        try:
            res = run_task(spec, ctx)
        except (Exception, SystemExit) as e:   # SystemExit: provider refused to build
            return {"report": f"ERROR: {type(e).__name__}: {e}", "status": "error",
                    "model": str(spec.get("model") or ""), "steps": 0, "ok": False}
        # Divide-et-impera continuation: a worker that merely ran out of
        # budget gets ITS OWN PROGRESS handed back with a doubled budget on
        # the same model — cheaper and steadier than restarting from zero.
        continued = False    # a job gets at most 2 attempts past the drop retry
        if res.get("status") == "limit":
            continued = True
            try:
                base = int(spec.get("max_steps") or 0) or int(
                    getattr(ctx.cfg, "worker_max_steps", 15) or 15)
                ui = getattr(ctx, "ui", None)
                if ui is not None and hasattr(ui, "info"):
                    ui.info(f"task: worker ran out of steps — continuing with "
                            f"{base * 2} steps carrying its progress")
                cont = dict(spec)
                cont["max_steps"] = base * 2
                cont["prompt"] = (
                    "CONTINUE a previous attempt that hit its step limit — same job, "
                    "same tools. Progress so far:\n---\n"
                    + str(res.get("report") or "")[:2500] +
                    "\n---\nOriginal job: " + str(spec.get("prompt") or "")[:1500] +
                    "\nDo NOT repeat finished steps: pick up at the first unfinished "
                    "item, then deliver the COMPLETE report for the original job.")
                r2 = run_task(cont, ctx)
                if r2.get("ok") or len(str(r2.get("report") or "")) >= \
                        len(str(res.get("report") or "")):
                    res = r2
            except Exception:
                pass
        # Auto-escalation: a worker that ran out of steps or crashed gets one
        # retry on a stronger model, so the orchestrator isn't stuck with a
        # half-answer from a small model it mis-picked.
        # Never for a usage/rate limit or 'prompt too long' (no model fixes it),
        # and never onto Claude the user did not ask for in this chat.
        # A continuation already gave this job its second attempt on its own
        # model; escalating after it would be a THIRD run, on the strongest and
        # often paid model, for the same half-answer. The orchestrator model is
        # for a job that failed outright, not one that already resumed.
        if (not res.get("ok") and res.get("status") in ("limit", "error", "stuck")
                and not continued and not _unfixable_error(res)):
            strong = str(getattr(ctx.cfg, "orchestrator_model", "") or "").strip()
            try:
                unasked = bool(strong) and _claude_unasked(
                    ctx, str(spec.get("role") or ""), strong)
            except Exception:
                unasked = True
            if unasked:
                try:
                    ctx.ui.info(f"task: no escalation to {strong} — the user did not "
                                "ask for Claude workers in this chat")
                except Exception:
                    pass
            away = False
            if strong and not unasked and strong != res.get("model"):
                try:      # a raw id of the project's server only 404s on this chat's own
                    want = str(spec.get("role") or "")
                    known = getattr(ctx.cfg, "roles", None) or {}
                    away = not ctx.fallback_ok(want if want in known else "worker", strong)
                    if away:
                        ctx.ui.info(f"task: no escalation to {strong} — it is a model of the "
                                    "project's server, and this chat uses another one")
                except Exception:
                    pass
            if strong and not unasked and not away and strong != res.get("model"):
                try:
                    ui = getattr(ctx, "ui", None)
                    if ui is not None and hasattr(ui, "info"):
                        ui.info(f"task: escalating to {strong} "
                                f"({res.get('status')} on {res.get('model') or 'default'})")
                    retry = dict(spec)
                    retry["model"] = strong
                    r2 = run_task(retry, ctx)
                    if r2.get("ok"):
                        return r2
                    if len(str(r2.get("report") or "")) > len(str(res.get("report") or "")):
                        return r2
                except Exception:
                    pass
        return res

    def _run_engine(stop_ev=None):
        """The DAG engine, unchanged: runs every spec, returns the
        report text. stop_ev overrides the stop check (background
        batches watch the job cancel event instead)."""
        # --- DAG engine ---------------------------------------------------------
        # A task starts the moment its OWN dependencies return: its explicit
        # "needs" (1-based task numbers) plus every task in a lower wave (waves
        # stay the blunt barrier they always were, so old calls behave identically).
        # That turns the wave barrier into a real pipeline: a builder whose single
        # researcher finished does not idle while unrelated researchers keep digging.
        waves: dict[int, list] = {}
        for s in specs:
            waves.setdefault(int(s.get("wave") or 0), []).append(s)
        order = sorted(waves)
        multi = len(order) > 1 or any(s.get("needs") for s in specs)

        every = range(len(specs))
        deps: dict[int, set] = {}
        for i in every:
            w = int(specs[i].get("wave") or 0)
            d = {j for j in every if int(specs[j].get("wave") or 0) < w}
            for n in specs[i].get("needs") or []:
                j = n - 1
                if j == i or j not in every:
                    notes.append(f"task {i + 1}: need {n} ignored (unknown task)")
                    continue
                d.add(j)
            deps[i] = d

        results: dict[int, dict] = {}
        seq_of: dict[int, int] = {}     # task number = start order (stable labels)
        handles: dict[int, dict] = {}   # i -> the worker's mailbox (see one())
        t0 = time.monotonic()
        deadline = _worker_timeout(ctx)
        _emit()                         # batch start: every row queued
        done: set[int] = set()
        started_any = False
        stopped = False
        seq = 0
        pending = set(every)

        def dep_block(i: int) -> str:
            ds = sorted(deps[i])
            if not ds:
                return ""
            w = int(specs[i].get("wave") or 0)
            barrier = {j for j in every if int(specs[j].get("wave") or 0) < w}
            head = ("EARLIER WAVE REPORTS" if deps[i] == barrier else
                    "DEPENDENCY REPORTS (" +
                    ", ".join(f"task {seq_of[j]}" for j in ds) + ")")
            def _cut(j: int) -> str:
                # a dependency report that gets cut must stay readable: the
                # full text goes to a file and the cut names it, or the
                # downstream worker silently loses the tail of its input
                rep = str(results[j].get("report") or "")
                if len(rep) > 2000:
                    path = _save_report(ctx, rep, seq_of.get(j, j + 1))
                    rep = _cut_report(rep, 2000) + (
                        f"\n[cut — full report of task {seq_of.get(j, j + 1)} in "
                        f"{path}, open it with read_file]" if path
                        else "\n[report truncated]")
                return (f"task {seq_of.get(j, j + 1)} "
                        f"({results[j].get('status', '?')}): {rep}")

            return (f"{head} (already finished):\n---\n"
                    + "\n".join(_cut(j) for j in ds) + "\n---\nYour job:\n")

        with _pool(cap) as pool:
            futs: dict = {}
            while True:
                # a stop pressed mid-run: let the running workers finish, start
                # nothing new (the wave engine gated the same way between waves)
                ev = stop_ev if stop_ev is not None else getattr(ctx, "interrupt", None)
                if not stopped and started_any and ev is not None and ev.is_set():
                    stopped = True
                if not stopped:
                    for i in sorted(pending):
                        if len(futs) >= cap:
                            break     # the rest waits here, not in the pool:
                                      # a stop must still be able to hold it back
                        if deps[i] <= done:
                            pending.discard(i)
                            seq += 1
                            seq_of[i] = seq
                            started_any = True
                            p = dict(specs[i])
                            blk = dep_block(i)
                            if blk:
                                p["prompt"] = blk + str(p.get("prompt") or "")
                            h = {"i": i, "t0": time.monotonic(),
                                 "on_note": _worker_note,
                                 "deadline": threading.Event()}
                            handles[i] = h
                            _worker_begin(i, seq)
                            futs[pool.submit(one, p, ev, h)] = i
                if not futs:
                    if not pending or stopped:
                        break
                    i = min(pending)      # ready set empty while tasks wait: cycle
                    notes.append("dependency cycle detected — ignoring the "
                                 f"'needs' of task {i + 1} to break it")
                    deps[i] = set()
                    continue
                # a timed wait, so a worker that never comes back (it ignored
                # its cancel event) still lets this loop run its deadline sweep
                finished, _ = wait(list(futs), timeout=0.5, return_when=FIRST_COMPLETED)
                for fu in finished:
                    i = futs.pop(fu)
                    try:
                        results[i] = fu.result()
                    except Exception as e:
                        results[i] = {"report": f"ERROR: {type(e).__name__}: {e}",
                                      "status": "error", "model": "", "steps": 0,
                                      "ok": False}
                    done.add(i)
                    _worker_end(i, results[i])
                if deadline > 0:
                    # The deadline fired and the worker is still not back after
                    # the grace: write its timeout report here (keeping what it
                    # already delivered) and take its slot back, so neither the
                    # worker budget nor the batch waits on a wedged thread. The
                    # thread keeps running as a straggler; its own release is a
                    # no-op, because one() finds the box cleared (_steal_slot).
                    for fu, i in list(futs.items()):
                        h = handles.get(i) or {}
                        box = h.get("box")
                        if not h.get("timed_out") or not isinstance(box, dict):
                            continue
                        try:
                            slots = getattr(ctx, "_worker_slots", None)
                            if slots is None:
                                closed = bool(box.get("closed"))
                            else:
                                with _slots_cond(slots):
                                    closed = bool(box.get("closed"))
                        except Exception:
                            closed = True
                        if closed:
                            continue    # its finally ran: the result is on its way
                        if time.monotonic() - h.get("t_out", t0) <= _TIMEOUT_GRACE:
                            continue
                        futs.pop(fu)
                        _steal_slot(ctx, box)
                        body = _partial_report(h)
                        results[i] = {"report": ((body + "\n") if body else "") + (
                                      f"[worker cancelled: over its {deadline:g}s "
                                      "wall-clock deadline (cfg.worker_timeout) — the "
                                      "text above is partial work, not an answer]"),
                                      "status": "timeout",
                                      "model": str(specs[i].get("model") or ""),
                                      "steps": 0, "ok": False}
                        done.add(i)
                        _worker_end(i, results[i])
            if stopped:
                for i in sorted(pending):
                    w = int(specs[i].get("wave") or 0)
                    results[i] = {"report": f"[stopped before wave {w}]" if w else
                                  "[stopped before it started]",
                                  "status": "stopped", "model": str(specs[i].get("model") or ""),
                                  "steps": 0, "ok": False}
                    _worker_end(i, results[i])   # never a "queued" row at the end

        _emit()      # the last row is in: refresh the counts before the summary
        # every report must survive the tool-result limit: past ~5 tasks full
        # reports would be cut in the middle of the batch, so share the room
        # A steer or the Background button can turn this batch into a job read
        # back by jobs(read), which has less room (its own limit minus the job
        # header): size for the smaller, or task 1's header is what gets cut
        from ..agent import _result_limit
        from ..jobs import _read_room
        total = min(_result_limit(ctx.cfg, "task"), _read_room(ctx) - 200)
        room = max(600, min(_MAX_REPORT, total // len(specs) - 250))
        blocks = []
        for i in sorted(results, key=lambda k: (seq_of.get(k, 10 ** 6), k)):
            res = results[i]
            w = int(specs[i].get("wave") or 0)
            n = seq_of.get(i, i + 1)
            report = str(res.get("report", ""))
            if len(report) > room:
                path = _save_report(ctx, report, n)
                report = _cut_report(report, room) + (
                    f"\n[report truncated — full text in {path}, open it with read_file]"
                    if path else "\n[report truncated]")
            status = res.get("status", "?")
            if multi:
                head = (f"=== task {n} report (wave {w}; {status}; "
                        f"model {res.get('model') or 'default'}, "
                        f"{res.get('steps', 0)} tool calls) ===")
            else:
                head = (f"=== task {n} report ({status}; model {res.get('model') or 'default'}, "
                        f"{res.get('steps', 0)} tool calls) ===")
            if status != "done":
                head += ("\n[incomplete — treat as a lead, not an answer: re-run it narrower, "
                         "do the rest yourself, or say so in your summary]")
            blocks.append(f"{head}\n{report}")
        out = "\n\n".join(blocks)
        # the whole batch can still overflow the tool-result budget (that is
        # what the jobs(read) room above sizes for): save it whole and point at
        # the file, instead of losing the last workers in silence
        # the scoreboard goes first: the one line the orchestrator reads
        sts = {i: _worker_status(results[i]) for i in results}
        nd = sum(1 for s in sts.values() if s == "done")
        nt = sum(1 for s in sts.values() if s == "timeout")
        bad = [f"{seq_of.get(i, i + 1)}:"
               + " ".join(str(specs[i].get("prompt") or "").split())[:30]
               for i in sorted(sts) if sts[i] not in ("done", "timeout")]
        shown = bad[:8] + ([f"+{len(bad) - 8} more"] if len(bad) > 8 else [])
        score = (f"{len(sts)} workers: {nd} done, {len(bad)} failed"
                 + (f" ({', '.join(shown)})" if bad else "")
                 + f", {nt} timed out, elapsed {time.monotonic() - t0:.0f}s")
        tail = ("\n\n(" + "; ".join(notes) + ")") if notes else ""
        # size the cut for EVERYTHING around it (scoreboard, notes, the pointer
        # itself): otherwise the agent's own result cut lands on the
        # "[batch cut — ... in <path>]" line and the pointer is lost
        room_all = max(200, total - len(score) - len(tail) - 240)
        if len(out) > room_all:
            path = _save_report(ctx, out, 0)
            out = out[:room_all] + (
                f"\n[batch cut — the full merged report is in {path}, "
                "open it with read_file]" if path else "\n[batch truncated]")
        _emit(final=True)
        return score + "\n\n" + out + tail

    class _BgStop:
        """Stop check for a batch: its own cancel event, or the tree-wide Stop
        (a real Stop still drains the engine)."""
        def __init__(self, base, cancel):
            self._b, self._c = base, cancel

        def is_set(self):
            return bool(self._b and self._b.is_set()) or self._c.is_set()

    from ..jobs import get_jobs, pop_bg, wants_bg
    base_ev = getattr(ctx, "interrupt", None)
    label = str(specs[0].get("prompt") or "")[:80]
    ui = getattr(ctx, "ui", None)

    if bool(args.get("background")):
        def _bg_fn(cancel, emit):
            emit("info", f"task batch: {len(specs)} worker(s) in background")
            text = _run_engine(stop_ev=_BgStop(base_ev, cancel))
            if cancel.is_set():
                return "stopped", None, text
            return "done", None, text

        # a manager keeps working while its team runs: lend its slot for the
        # rest of its run (no reclaim) so the team is never starved by it
        _lend_slot(ctx)
        job = get_jobs(ctx).start("task", label, _bg_fn, ui=ui, ctx=ctx)
        if getattr(ctx, "_delegate_depth", 0) > 0:
            return (f"job {job['id']} started in background (task batch, "
                    f"{len(specs)} worker(s)) — the done notice goes to the main agent, "
                    f"not to you: call jobs(action='wait', job={job['id']}) before your "
                    f"final report, then jobs(action='read', job={job['id']})")
        return (f"job {job['id']} started in background (task batch, "
                f"{len(specs)} worker(s)) — the reports arrive in your inbox "
                f"when done; check jobs(action='list')")

    if ui is not None and hasattr(ui, "info"):
        try:
            ui.info(f"task: {len(specs)} worker(s) started" if len(specs) <= cap else
                    f"task: {len(specs)} tasks, {cap} at a time (max_workers)")
        except Exception:
            pass

    # Foreground: the engine runs on its own thread, so the Background button
    # or a steer can free this agent while the workers carry on as a job.
    call_id = CALL_ID.get()
    batch_cancel, finished, box = threading.Event(), threading.Event(), {}

    def _engine_thread():
        try:
            box["text"] = _run_engine(stop_ev=_BgStop(base_ev, batch_cancel))
        except BaseException as e:
            box["err"] = e
        finally:
            finished.set()

    def _adopted(cancel, emit):
        emit("info", f"task batch: {len(specs)} worker(s) (backgrounded while running)")
        while not finished.wait(0.2):
            if cancel.is_set():
                batch_cancel.set()
        if "err" in box:
            return "error", None, f"{type(box['err']).__name__}: {box['err']}"
        return ("stopped" if cancel.is_set() else "done"), None, box["text"]

    # a manager waiting on its own team gives its slot back meanwhile, or a
    # full max_total_workers would leave the team waiting on that very slot
    lent = _lend_slot(ctx)
    threading.Thread(target=contextvars.copy_context().run, args=(_engine_thread,),
                     daemon=True, name="godgpt-task-engine").start()
    while not finished.wait(0.1):
        if wants_bg(ctx, call_id):
            job = get_jobs(ctx).start("task", label, _adopted, ui=ui, ctx=ctx)
            if getattr(ctx, "_delegate_depth", 0) > 0:
                # notify_done only reaches the MAIN agent: a manager must wait
                return (f"backgrounded as job {job['id']} (task batch, {len(specs)} "
                        f"worker(s)) — the workers keep running, but the done notice "
                        f"goes to the main agent, not to you: call jobs(action='wait', "
                        f"job={job['id']}) before your final report, then "
                        f"jobs(action='read', job={job['id']})")
            return (f"backgrounded as job {job['id']} (task batch, {len(specs)} worker(s)) — "
                    f"the workers keep running; you get a notice when they are done, then read "
                    f"the reports with jobs(action='read', job={job['id']})")
    pop_bg(ctx, call_id)              # finished first: a late request is moot
    if lent:
        _reclaim_slot(ctx, getattr(ctx, "interrupt", None))
    if "err" in box:
        raise box["err"]
    return box["text"]


TOOLS = [
    Tool("task", "Delegate an investigation that would read many files (codebase survey, cross-file "
                 "bug hunt, dependency report). Workers run in parallel with fresh, small context and "
                 "return a concise report. One entry per independent investigation; your instructions say "
                 "how many run at once, the others wait for a free slot. "
                 "Split wide jobs into several bounded tasks instead of one huge one. "
                 "Give each worker a job title with task.role (researcher|builder|tester|reviewer|manager, "
                 "plus custom titles from config worker_roles or .godgpt/agents/<name>.md files): "
                 "it sets the persona and a fitting toolset — builders/testers also get write/shell "
                 "tools when the session allows them, a manager may delegate its own sub-workers "
                 "(bounded by max_delegate_depth / max_total_workers). "
                 "Choose each worker's model yourself: mechanical jobs take the small/fast model, "
                 "design or debugging jobs the strongest one (see the model property). "
                 "Order dependent subtasks with task.wave (barrier: wave 1 starts only after ALL "
                 "wave-0 workers finish and gets their reports) or, finer, task.needs: a task starts "
                 "the moment the tasks it needs return — a builder whose one researcher finished does "
                 "not idle while unrelated researchers keep digging. "
                 "background=true runs the whole batch detached: you get a job id "
                 "immediately, keep working, and the reports arrive in your inbox "
                 "when done (manage with the jobs tool).",
         {"type": "object", "properties": {
             "background": {"type": "boolean",
                            "description": "run the batch in the background and return "
                                           "immediately with a job id; the reports are "
                                           "delivered when it finishes (jobs tool)"},
             "tasks": {"type": "array", "items": {"type": "object", "properties": {
                 "prompt": {"type": "string",
                            "description": "one bounded job, self-contained: the worker sees nothing else"},
                 "tools": {"type": "array", "items": {"type": "string"},
                           "description": "optional subset of read tool names (default: all read tools)"},
                 "role": {"type": "string",
                          "enum": ["researcher", "builder", "tester", "reviewer", "manager"],
                          "description": "optional job title: sets the worker's persona and default "
                                         "toolset (builder gets write/edit/run, tester gets run, "
                                         "manager can delegate its own sub-workers; researcher and "
                                         "reviewer stay read-only). Custom titles from config "
                                         "worker_roles are accepted too"},
                 "model": {"type": "string",
                           "description": "optional model for THIS task: a named profile from the list "
                                          "in your instructions (a profile can point at a different "
                                          "provider/base_url), or any model id the worker server "
                                          "hosts (raw ids run on that server's provider). "
                                          "Omit for the default worker model"},
                 "max_steps": {"type": "integer",
                               "description": "optional step budget for this worker (default: the "
                                              "worker_max_steps setting). Give a wide job more steps; "
                                              "a worker that still runs out resumes once with double"},
                 "wave": {"type": "integer",
                          "description": "optional phase number (default 0). Wave 0 runs first; wave 1 "
                                         "starts only after ALL wave-0 workers finish and automatically "
                                         "receives their reports. Use for pipelines like research wave -> "
                                         "build wave -> verify wave"},
                 "needs": {"type": "array", "items": {"type": "integer"},
                           "description": "optional 1-based task numbers this task waits for (finer than "
                                          "waves): it starts as soon as THOSE reports are in, and its "
                                          "prompt receives exactly those reports"}},
                 "required": ["prompt"]},
                 "description": "independent investigations, one entry each"}},
          "required": ["tasks"]}, _task, "read"),
]
