"""Worker subagents: bounded side jobs that keep the main agent's context small.

The `task` tool (tools/task.py) calls run_task(). A worker sees the world
through ctx.fork_worker(): same endpoint, root, UI and approvals, but its
own todo list and attachment queue, a worker system prompt, the worker
step limit, and — unless the user allowed more — read-only tools only.

run_task returns a structured dict (report text + status + model + steps) so
the task tool can tell the orchestrator exactly how the job went, and retry a
failed job on a stronger model without guessing from prose.
"""
from __future__ import annotations

from . import llm
import time
import uuid

from .agent import Agent
from .ui_stamp import hub_mark, result_line


def _stamp(agent) -> None:
    """Give a forked worker its own identity on the shared UI (ui_stamp):
    every event it emits carries agent{id, uid, role, label, parent} from its hub
    record, and its final arrives as agent_final, not the chat's done."""
    if getattr(agent, "id", None) is None:
        return   # no hub, no identity to stamp
    rec = getattr(agent, "_inst", None) or {}
    from .ui_stamp import StampUI
    agent.ctx.ui = StampUI(agent.ctx.ui, {
        "id": agent.id,
        # hub ids restart at 1 with the server; the worker log does not
        "uid": uuid.uuid4().hex[:12],
        "role": str(getattr(agent, "job", "") or rec.get("role") or "worker"),
        "label": str(rec.get("label") or ""),
        "parent": rec.get("parent")})


def _run_marked(agent, prompt: str) -> str:
    """agent.run(prompt) with started/ended/result on its hub record (the
    Agents tab shows duration + outcome). Exceptions propagate unchanged.

    agent.run() skips ui.final when it is stopped, hits a provider error or
    halts on a repeat loop (it RETURNS a marker text), and when it raises:
    those exits are closed here so the webview never keeps a dead group open."""
    hub_mark(agent, started=time.time(), ended=None, result="")
    res = ""
    try:
        res = agent.run(prompt) or "(worker returned nothing)"
        return res
    except llm.Interrupted:
        res = "[worker stopped]"
        raise
    except Exception as e:
        res = f"ERROR: worker crashed: {type(e).__name__}: {e}"
        raise
    finally:
        agent.final_report = res   # uncut, for the Agents tab's 'Copy report'
        hub_mark(agent, ended=time.time(), result=result_line(res))
        if not getattr(agent.ctx.ui, "_told", True):
            try:
                close = getattr(agent.ctx.ui, "agent_closed", None)
                if close is not None:
                    close(res or "[worker ended without a report]", ok=False)
            except Exception:
                pass   # closing the story must never break the run


def _fork(ctx, spec):
    """fork_worker + the slot box of the task tool's one() that runs this
    worker: a manager finds it on its ctx and lends the slot back while its
    own team runs (tools/task.py _lend_slot). The swarm flag travels the same
    way, so a manager's team inherits its chat's swarm mode."""
    w = ctx.fork_worker()
    box = spec.get("_slot_box")
    if box is not None:
        try:
            w._slot_box = box
        except Exception:
            pass
    try:
        from .tools.task import _swarm_on
        w.swarm = _swarm_on(ctx)
    except Exception:
        pass
    # the batch's wall-clock deadline event (cfg.worker_timeout): watch it the
    # same way the worker watches its own cancel event, so an overdue worker
    # aborts its model stream / running command within a poll tick
    h = spec.get("_worker_handle")
    ev = h.get("deadline") if isinstance(h, dict) else None
    if ev is not None:
        try:
            from .agent import _AnySet
            w.interrupt = _AnySet(w.interrupt, ev)
            w.stop_event = w.interrupt
        except Exception:
            pass
    return w


def _publish(spec, agent) -> None:
    """Hand the batch that spawned this worker the handles it needs on it (see
    tools/task.py one()): its OWN cancel event — the same per-worker signal
    POST /api/agent/stop uses — its hub id and its Agent instance (for the
    partial report and the progress row)."""
    h = spec.get("_worker_handle")
    if not isinstance(h, dict):
        return
    # only the worker's OWN cancel event: the composite interrupt of a
    # hand-built ctx also holds the tree-wide stop, and the deadline sets
    # whatever it finds here -- that would stop every agent, not this one
    # (the batch's "deadline" event, wired in by _fork, still reaches it)
    try:
        ws = getattr(agent.ctx, "worker_stop", None)
        if ws is not None:
            h["stop"] = ws
    except Exception:
        pass
    try:
        h["agent"] = agent
        h["hub"] = getattr(agent, "id", None)
    except Exception:
        pass
    note = h.get("on_note")
    if callable(note):
        try:
            note(h, getattr(agent, "id", None))
        except Exception:
            pass


def run_task(spec, ctx) -> dict:
    """spec: {"prompt": str, "tools": [names]?, "model": str?, "role": str?}
    -> {"report": str, "status": done|limit|stuck|stopped|error, "model": str,
        "steps": int, "ok": bool}."""
    names = spec.get("tools") or [t.name for t in ctx.registry.tools.values()
                                  if t.level == "read"
                                  and t.name not in ("task", "ask_user")]
    # A worker may be handed a write tool only under auto/yolo (matching the
    # main agent's gate) or with an explicit session approval; the task tool
    # reaches a worker only through the depth gate (managers within
    # max_delegate_depth) — no unbounded agent trees.
    from .tools.task import _may_have_task
    allowed = [n for n in dict.fromkeys(names)
               if n in ctx.registry.tools
               and (n != "task" or _may_have_task(ctx))
               and (ctx.registry.tools[n].level == "read"
                    or ctx.safety in ("auto", "yolo") or n in ctx.session_allow)]
    if not allowed:
        return {"report": "ERROR: no permitted tools for this worker (task was not run).",
                "status": "error", "model": "", "steps": 0, "ok": False}
    role = str(spec.get("role") or "").strip().lower()
    persona = ""
    ep_role = "worker"
    if role:
        from .prompt import role_defs
        # pass the root so file-defined roles (.godgpt/agents/<name>.md) reach
        # the worker too — task.py resolves them, this call must agree
        personas, role_tools = role_defs(ctx.cfg, getattr(ctx, "root", None))
        persona = personas.get(role, "")
        # a role whose persona relies on delegation (manager, or any custom
        # role listing "task") but whose task tool was filtered out by the
        # depth gate needs to hear that, or it will try to delegate anyway
        if role and "task" in role_tools.get(role, []) and "task" not in allowed:
            persona += ("\n(note: the task tool is not available at the current "
                        "max_delegate_depth — do the work yourself)")
        # a job title doubles as an endpoint profile only if config defines one;
        # otherwise the worker keeps the worker role's model/server
        ep_role = role if role in getattr(ctx.cfg, "roles", {}) else "worker"
    a = Agent(_fork(ctx, spec), role=ep_role, tool_names=allowed, worker=True,
              model=spec.get("model"),
              extra_system=persona, job=role,
              label=(f"{role}: " if role else "") + str(spec.get("prompt") or "")[:100])
    # what 'Re-run' in the Agents tab starts again (serve_cmds.rerun_worker)
    a.team = spec.get("_team")      # same-batch teammates (presence.py)
    a.job_spec = {"prompt": str(spec.get("prompt") or ""), "role": role,
                  "model": str(spec.get("model") or ""), "tools": list(allowed),
                  "max_steps": spec.get("max_steps") or 0}
    _stamp(a)
    _publish(spec, a)
    # announce the worker the moment it exists: a worker that spends minutes in
    # its first provider call emits nothing else, and without this the chat has
    # no group for it at all (only the strip/board show it) until its first
    # tool call — the UI reads as "one worker vanished"
    try:
        a.ctx.ui.info(f"#{a.id} {role or 'worker'} started: "
                      + " ".join(str(spec.get("prompt") or "").split())[:120])
    except Exception:
        pass
    try:  # per-task budget beats the global worker_max_steps
        if int(spec.get("max_steps") or 0) > 0:
            a.max_steps = int(spec["max_steps"])
    except (TypeError, ValueError):
        pass
    model = a.model_name()
    try:
        text = _run_marked(a, str(spec.get("prompt") or ""))
        # A transient provider drop (mid-stream reset, connection refused) ends
        # the worker with "[provider error]" and the agent refuses to re-stream
        # into the shared bubble. A FRESH worker has empty history, so re-running
        # the same job streams cleanly — one automatic retry so a flaky endpoint
        # doesn't silently kill a whole research wave. A stop is not a drop, and
        # a spent usage limit would only refuse the fresh worker too.
        if (text.startswith("[provider error]") and not ctx.interrupt.is_set()
                and not a._quota_hit):
            a2 = Agent(_fork(ctx, spec), role=ep_role, tool_names=allowed, worker=True,
                       model=spec.get("model"), extra_system=persona, job=role,
                       label=(f"{role}: " if role else "") + str(spec.get("prompt") or "")[:100])
            a2.job_spec = a.job_spec
            a2.team = a.team
            _stamp(a2)
            _publish(spec, a2)
            try:
                a2.ctx.ui.info(f"#{a2.id} {role or 'worker'} retrying after a provider drop")
            except Exception:
                pass
            try:
                if int(spec.get("max_steps") or 0) > 0:
                    a2.max_steps = int(spec["max_steps"])
            except (TypeError, ValueError):
                pass
            try:
                text2 = _run_marked(a2, str(spec.get("prompt") or ""))
                if not text2.startswith("[provider error]"):
                    a, text = a2, text2   # recovered — keep the fresh agent's stats
            except llm.Interrupted:
                return {"report": "[worker stopped]", "status": "stopped",
                        "model": model, "steps": a._tool_calls_done, "ok": False}
            except Exception:
                pass   # keep the original error text
    except llm.Interrupted:
        return {"report": "[worker stopped]", "status": "stopped",
                "model": model, "steps": a._tool_calls_done, "ok": False}
    except Exception as e:
        return {"report": f"ERROR: worker crashed: {type(e).__name__}: {e}",
                "status": "error", "model": model,
                "steps": a._tool_calls_done, "ok": False}
    status = "done"
    if text == "[stopped by user]":
        status = "stopped"
    elif text.startswith("[provider error]"):
        status = "error"
    elif text.startswith("[error]"):
        status = "error"
    elif getattr(a, "_stuck", False):
        status = "stuck"      # halted in a repeat loop: a partial report, not a success
    else:
        rec = next((r for r in (ctx.hub.tree() if ctx.hub else [])
                    if r.get("id") == a.id), None)
        if rec is not None and rec.get("status") == "limit":
            status = "limit"
    ok = status == "done" and not text.startswith("ERROR")
    return {"report": text, "status": status, "model": model,
            "steps": a._tool_calls_done, "ok": ok}
