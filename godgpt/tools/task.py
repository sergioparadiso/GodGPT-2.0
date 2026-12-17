"""task: delegate bounded investigations to worker subagents.

Workers run in parallel threads with fresh, small context and read-only
tools. run_task lives in godgpt/subagent.py (drives a mini agent loop with the
worker role); importing it lazily keeps this module importable on its own.
"""
from __future__ import annotations

import contextvars
import re
import threading
import time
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
    try:
        return int(getattr(ctx.cfg, "max_total_workers", 0) or 0)
    except (TypeError, ValueError):
        return 0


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

    def one(spec, stop=None):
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
        try:
            return _one_inner(spec)
        finally:
            held = False
            slots = getattr(ctx, "_worker_slots", None)
            if slots is not None:
                with _slots_cond(slots):
                    box["closed"] = True
                    held, box["held"] = box["held"], False
            if held:
                _release_slot(ctx)

    def _one_inner(spec):
        try:
            res = run_task(spec, ctx)
        except (Exception, SystemExit) as e:   # SystemExit: provider refused to build
            return {"report": f"ERROR: {type(e).__name__}: {e}", "status": "error",
                    "model": str(spec.get("model") or ""), "steps": 0, "ok": False}
        # Divide-et-impera continuation: a worker that merely ran out of
        # budget gets ITS OWN PROGRESS handed back with a doubled budget on
        # the same model — cheaper and steadier than restarting from zero.
        if res.get("status") == "limit":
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
        if (not res.get("ok") and res.get("status") in ("limit", "error", "stuck")
                and not _unfixable_error(res)):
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
            return (f"{head} (already finished):\n---\n"
                    + "\n".join(f"task {seq_of[j]} ({results[j].get('status', '?')}): "
                                 f"{str(results[j].get('report') or '')[:2000]}" for j in ds)
                    + "\n---\nYour job:\n")

        with ThreadPoolExecutor(max_workers=cap) as pool:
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
                            futs[pool.submit(one, p, ev)] = i
                if not futs:
                    if not pending or stopped:
                        break
                    i = min(pending)      # ready set empty while tasks wait: cycle
                    notes.append("dependency cycle detected — ignoring the "
                                 f"'needs' of task {i + 1} to break it")
                    deps[i] = set()
                    continue
                finished, _ = wait(list(futs), return_when=FIRST_COMPLETED)
                for fu in finished:
                    i = futs.pop(fu)
                    try:
                        results[i] = fu.result()
                    except Exception as e:
                        results[i] = {"report": f"ERROR: {type(e).__name__}: {e}",
                                      "status": "error", "model": "", "steps": 0,
                                      "ok": False}
                    done.add(i)
            if stopped:
                for i in sorted(pending):
                    w = int(specs[i].get("wave") or 0)
                    results[i] = {"report": f"[stopped before wave {w}]" if w else
                                  "[stopped before it started]",
                                  "status": "stopped", "model": str(specs[i].get("model") or ""),
                                  "steps": 0, "ok": False}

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
                report = report[:room] + (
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
        if notes:
            out += "\n\n(" + "; ".join(notes) + ")"
        return out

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
