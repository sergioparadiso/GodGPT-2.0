"""Headless adapter: the SAME bench suite against the Hermes agent CLI.

`hermes -z "prompt"` runs one non-interactive turn with approvals bypassed
(hermes_cli/_parser.py: oneshot). We drive it exactly like bench_claude drives
`claude -p`: same workspaces, same setup(), same check() predicates, same
timeouts, prompts translated 1:1. Honest differences, recorded per run:

* hermes reports only a TOTAL token count (via --usage-file JSON), so
  prompt/completion are not split (total lands in prompt_tokens);
* its exit code is 0 even when the API call failed, so failure is detected
  from the usage file's `completed` flag and an "API call failed" marker in
  stdout — never from rc;
* no subagent stats in one-shot mode -> workers/depth report 0;
* the model is chosen per run via HERMES_INFERENCE_MODEL (the config file's
  default gets rewritten by the CLI and can 404);
* --ignore-rules keeps the run isolated from the bench workspace's files the
  way a fresh Claude workspace is.

The endpoint itself (e.g. a local Ollama at http://127.0.0.1:11435/v1) is
configured once in ~/.hermes/config.yaml as a `custom` provider; the bench
only swaps HERMES_INFERENCE_MODEL between cells.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from . import __version__
from .bench import SUITE
from .bench_claude import NA_TASKS, _NA_REASON, translate

# where the hermes bootstrap installs the CLI (its venv launcher);
# override with --hermes-cmd or the HERMES_CMD env var
HERMES_DEFAULT = (os.environ.get("HERMES_CMD")
                  or shutil.which("hermes")
                  or os.path.expandvars(
                      r"%LOCALAPPDATA%\hermes\hermes-agent\venv\Scripts\hermes.exe"))


def hermes_available(cmd: str = "") -> bool:
    c = cmd or HERMES_DEFAULT
    return bool(c) and Path(c).exists()


def run_one_hermes(task, model: str, hermes_cmd: str = "",
                   timeout: float | None = None, root=None) -> dict:
    """One task through hermes -z in a fresh workspace; result shaped like
    bench.run_one's so sweep/versus can join the cells."""
    # resolve(): hermes runs with cwd=the task workspace, so a relative base
    # would land the usage file INSIDE the workspace and the reader would
    # never find it (cfg.root defaults to ".")
    base = (Path(root or ".") / ".godgpt" / "bench" / "hermes-run").resolve()
    ws = base / task.id
    if ws.exists():
        shutil.rmtree(ws, ignore_errors=True)
    ws.mkdir(parents=True, exist_ok=True)
    if task.setup:
        task.setup(ws)
    uf = base / f"usage-{task.id}.json"
    try:
        uf.unlink()
    except OSError:
        pass
    argv = [hermes_cmd or HERMES_DEFAULT, "-z", translate(task.prompt),
            "--usage-file", str(uf), "--ignore-rules"]
    env = {**os.environ, "HERMES_INFERENCE_MODEL": model,
           "HERMES_ACCEPT_HOOKS": "1"}
    t0 = time.time()
    err = ""
    out = ""
    try:
        proc = subprocess.run(argv, cwd=str(ws), capture_output=True,
                              timeout=timeout or task.timeout, env=env,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = proc.stdout.decode("utf-8", "replace").strip()
        if "API call failed" in out:
            err = out[:160]
    except subprocess.TimeoutExpired:
        err = "timeout"
    except OSError as e:
        err = f"cannot run hermes: {e}"
    secs = time.time() - t0
    usage: dict = {}
    try:
        usage = json.loads(uf.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    if not err and usage and usage.get("completed") is False:
        err = "hermes reported completed=false"
    passed = False
    if not err:
        try:
            passed = bool(task.check(ws, out))
        except Exception as e:
            err = f"check error: {type(e).__name__}: {e}"
    tok = int(usage.get("total_tokens") or 0)
    return {"id": task.id, "category": task.category, "passed": passed,
            "seconds": round(secs, 1), "tools": 0, "fails": 0, "workers": 0,
            "depth": 0, "prompt_tokens": tok, "completion_tokens": 0,
            "cost_usd": 0.0, "error": err, "answer": out[:200]}


def run_suite_hermes(task_ids=None, model: str = "", hermes_cmd: str = "",
                     on_result=None, root=None) -> dict:
    from .bench import refresh_suite
    refresh_suite(root if root is not None else ".")
    tasks = [t for t in SUITE if not task_ids or t.id in task_ids]
    t0 = time.time()
    results = []
    for t in tasks:
        # GodGPT-only tasks the Hermes CLI cannot exercise: mark n/a exactly
        # like bench_claude does, so rows stay comparable across harnesses.
        if t.id in NA_TASKS:
            r = {"id": t.id, "category": t.category, "passed": None,
                 "seconds": 0.0, "tools": 0, "fails": 0, "workers": 0,
                 "depth": 0, "prompt_tokens": 0, "completion_tokens": 0,
                 "cost_usd": 0.0,
                 "error": _NA_REASON.get(t.id, "n/a (GodGPT-only capability)")}
        else:
            r = run_one_hermes(t, model, hermes_cmd=hermes_cmd, root=root)
        results.append(r)
        if on_result:
            on_result(r)
    scored = [r for r in results if r["passed"] is not None]
    passed = sum(1 for r in scored if r["passed"])
    return {"version": __version__, "model": model, "provider": "hermes",
            "base_url": "", "harness": "hermes", "tool_mode": "native",
            "max_steps": 0, "date": time.strftime("%Y-%m-%d %H:%M:%S"),
            "passed": passed, "total": len(scored),
            "seconds": round(time.time() - t0, 1),
            "tools": sum(r["tools"] for r in scored),
            "fails": sum(r["fails"] for r in scored),
            "workers": sum(r["workers"] for r in scored),
            "max_depth": max([r["depth"] for r in scored], default=0),
            "cost_usd": 0.0,
            "prompt_tokens": sum(r["prompt_tokens"] for r in scored),
            "completion_tokens": sum(r["completion_tokens"] for r in scored),
            "results": results}


def hermes_main(cfg, ui, only=None, out=None, model="", hermes_cmd="") -> int:
    """CLI front for --bench-hermes (mirrors claude_main)."""
    root = Path(cfg.root)
    cmd = hermes_cmd or getattr(cfg, "hermes_command", "") or HERMES_DEFAULT
    if not hermes_available(cmd):
        ui.error(f"bench-hermes: hermes CLI not found at {cmd!r} — install the "
                 "hermes agent or set --hermes-cmd")
        return 1
    if not model:
        ui.error("bench-hermes: --hermes-model is required (hermes picks its "
                 "model from env per run)")
        return 1
    tasks = [t for t in SUITE if not only or t.id in only]
    ui.info(f"bench-hermes: {len(tasks)} tasks through `hermes -z` "
            f"(model {model}, jailed to .godgpt/bench/hermes-run/)")

    def _show(r):
        mark = {True: "PASS", False: "FAIL", None: "n/a"}[r["passed"]]
        print(f"  {mark} {r['id']:<14} {r['seconds']:>7.1f}s  tok={r['prompt_tokens']:>8}"
              f"{'  ' + r['error']}".rstrip())

    s = run_suite_hermes(task_ids=only, model=model, hermes_cmd=cmd,
                         on_result=_show, root=str(root))
    from .bench_claude import save_claude_summary
    p = save_claude_summary(s, Path(out) if out else
                            root / ".godgpt" / "bench" / "hermes-latest.json")
    pct = 100.0 * s["passed"] / s["total"] if s["total"] else 0.0
    print(f"bench-hermes: {s['passed']}/{s['total']} passed ({pct:.0f}%) in "
          f"{s['seconds']}s — {s['prompt_tokens']} tokens")
    print(f"bench-hermes: results saved to {p}")
    return 0 if s["passed"] == s["total"] else 1
