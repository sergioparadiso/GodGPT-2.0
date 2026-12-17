"""jobs: manage background jobs started by run_command(background=true) or
task(background=true). Thin wrapper over godgpt/jobs.py — the registry does
the bookkeeping, this only formats it for the model."""
from __future__ import annotations

import time

from . import Tool
from .. import jobs as jobs_mod


def _runtime(j: dict) -> str:
    end = j.get("ended") or time.time()
    try:
        return f"{max(0, end - float(j.get('started') or end)):.0f}s"
    except (TypeError, ValueError):
        return "?"


def _jobs(args, ctx):
    action = str(args.get("action") or "list").strip().lower()
    if action == "list":
        rows = jobs_mod.list_jobs(ctx)
        if not rows:
            return ("no background jobs — start one with "
                    "run_command(background=true) or task(background=true)")
        lines = ["id  kind   status   runtime  exit  label"]
        for j in rows:
            ex = "-" if j.get("exit") is None else j["exit"]
            lines.append(f"{j['id']:<3} {j['kind']:<6} {j['status']:<8} "
                         f"{_runtime(j):<8} {str(ex):<5} {j['label'][:80]}")
        return "\n".join(lines)

    try:
        jid = int(args.get("job"))
    except (TypeError, ValueError):
        return "ERROR: action read/kill/wait needs job=<id> (see jobs(action='list'))"

    if action == "read":
        return jobs_mod.read_job(ctx, jid)
    if action == "kill":
        if jobs_mod.kill_job(ctx, jid):
            return f"job {jid}: stop requested — it exits shortly (confirm with jobs(action='list'))"
        return f"ERROR: job {jid} is not running (jobs(action='list') shows every job)"
    if action == "wait":
        try:
            timeout = int(args.get("timeout") or 60)
        except (TypeError, ValueError):
            timeout = 60
        timeout = max(1, min(timeout, 600))
        interrupt = getattr(ctx, "interrupt", None)
        deadline = time.monotonic() + timeout
        status = "unknown"
        while True:
            status = jobs_mod.wait_job(ctx, jid, max(0.1, deadline - time.monotonic()))
            if status != "running" or time.monotonic() >= deadline:
                break
            if interrupt is not None and interrupt.is_set():
                return (f"job {jid}: stopped waiting (user pressed Stop) — "
                        f"last status {status}; the job itself keeps running, "
                        f"check jobs(action='list')")
        head = (f"job {jid}: {status}" if status != "unknown"
                else f"ERROR: no job {jid} (jobs(action='list') shows every job)")
        if status == "stopped":
            head = (f"job {jid}: wait interrupted by user (stop) — the job "
                    f"itself keeps running; check jobs(action='list')")
        elif status.startswith("steered"):
            # wait_job answers "steered (job <status>)": report the REAL job state
            js = (status[len("steered (job "):-1]
                  if status.startswith("steered (job ") else "unknown")
            state = ("the job itself keeps running" if js == "running"
                     else f"job status: {js}")
            head = (f"job {jid}: wait interrupted by user (steer) — {state}; "
                    f"check jobs(action='list')")
        elif status == "running":
            head += f" (still running after {timeout}s)"
        return head + "\n" + jobs_mod.read_job(ctx, jid, max_chars=4000)
    return "ERROR: action must be one of list|read|kill|wait"


TOOLS = [
    Tool("jobs", "Manage background jobs: use after run_command(background=true) or "
                 "task(background=true). action=list shows every job (id, kind, status, "
                 "runtime, exit); action=read job=N returns its captured output; "
                 "action=kill job=N stops a running job; action=wait job=N blocks until "
                 "it finishes or timeout seconds pass (default 60, max 600).",
         {"type": "object", "properties": {
             "action": {"type": "string", "enum": ["list", "read", "kill", "wait"],
                        "description": "what to do (default list)"},
             "job": {"type": "integer", "description": "job id (from the start message or action=list)"},
             "timeout": {"type": "integer",
                         "description": "action=wait only: seconds to block (default 60, max 600)"}},
          "required": []}, _jobs, "read"),
]
