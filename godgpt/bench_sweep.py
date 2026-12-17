"""Model sweep: `python -m godgpt --bench-sweep`.

The versus/matrix tables answer "which harness, which frontier model" on ONE
model pair. The sweep answers the design claim of the whole project — the
harness lifts SMALLER models — by running the suite across a ladder of models
on one harness and reporting the pass-rate curve, per task category where it
breaks. Two harness kinds are supported per entry:

  godgpt:<model>   our loop against an OpenAI-compatible endpoint
                   (--sweep-base-url, e.g. a local Ollama /v1)
  claude-code:<model> / hermes:<model>
                   the external CLI's own loop against its configured endpoint

Every entry scores the SAME tasks with the SAME predicates; results land in
.godgpt/bench/sweep-latest.json and print as one table. Use --sweep-tasks to
restrict to the shared (non-moat) subset so every harness is scored on
identical tasks — moat tasks are n/a for external harnesses by construction.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from . import __version__
from .bench import GODGPT_ONLY, SUITE


def shared_task_ids(root=None) -> list[str]:
    """Task ids every harness can attempt: excludes the moat tasks AND the
    memory round-trip (no persistent memory in claude-code / hermes one-shot),
    so a sweep row is always scored on an identical task set. Captured user
    tasks (prompt + setup + workspace predicate) are harness-agnostic and
    join the shared set when a root is given."""
    if root is not None:
        from .bench import refresh_suite
        refresh_suite(root)
    return [t.id for t in SUITE
            if t.id not in GODGPT_ONLY and t.id != "memory-loop"]


def _summary_row(label: str, s: dict) -> dict:
    return {"label": label, "harness": s.get("harness", ""),
            "model": s.get("model", ""), "passed": s.get("passed", 0),
            "total": s.get("total", 0), "seconds": s.get("seconds", 0.0),
            "tools": s.get("tools", 0), "fails": s.get("fails", 0),
            "workers": s.get("workers", 0),
            "prompt_tokens": s.get("prompt_tokens", 0),
            "completion_tokens": s.get("completion_tokens", 0),
            "cost_usd": s.get("cost_usd", 0.0),
            "results": [{"id": r["id"], "passed": r["passed"]}
                        for r in s.get("results", [])]}


def run_sweep(cfg, ui, entries: list[str], only=None, base_url="",
              hermes_cmd="", out=None) -> dict:
    """entries: ["godgpt:qwen3.8:latest", "hermes:gemma4:12b", ...]."""
    rows = []
    for ent in entries:
        kind, _, model = ent.partition(":")
        if not model:
            ui.error(f"sweep: bad entry {ent!r} (want harness:model)")
            continue
        print(f"\n=== sweep {kind} x {model} ===")

        def _show(r):
            mark = {True: "PASS", False: "FAIL", None: "n/a"}[r["passed"]]
            print(f"  {mark} {r['id']:<16} {r['seconds']:>7.1f}s"
                  f"{'  ' + str(r.get('error', ''))[:60]}".rstrip())

        try:
            if kind == "godgpt":
                import copy
                from .bench import run_suite
                c = copy.copy(cfg)
                c.endpoint = copy.copy(cfg.endpoint)
                c.endpoint.provider = "openai"
                c.endpoint.base_url = base_url
                c.endpoint.model = model
                c.endpoint.api_key = "none"
                c.safety = "auto"
                c.self_improve = False
                s = run_suite(c, only=only, on_result=_show,
                              workspace=Path(cfg.root) / ".godgpt" / "bench"
                              / "sweep" / ("godgpt__" + "".join(
                                  ch if ch.isalnum() or ch in ".-" else "_"
                                  for ch in model)))
            elif kind == "hermes":
                from .bench_hermes import run_suite_hermes
                s = run_suite_hermes(task_ids=only, model=model,
                                     hermes_cmd=hermes_cmd, on_result=_show,
                                     root=str(Path(cfg.root)))
            elif kind in ("claude-code", "claude"):
                from .bench_claude import build_env, run_suite_claude
                env, replace = build_env()
                s = run_suite_claude(task_ids=only,
                                     claude_cmd=getattr(cfg, "claude_command",
                                                        "claude") or "claude",
                                     model=model, env=env, replace_env=replace,
                                     on_result=_show, root=str(Path(cfg.root)))
            else:
                ui.error(f"sweep: unknown harness {kind!r}")
                continue
        except Exception as e:
            ui.error(f"sweep {ent} failed: {type(e).__name__}: {e}")
            continue
        rows.append(_summary_row(f"{kind} x {model}", s))
        _dump(rows, Path(out) if out else
              Path(cfg.root) / ".godgpt" / "bench" / "sweep-latest.json",
              len(only or SUITE))
    return {"version": __version__, "date": time.strftime("%Y-%m-%d %H:%M:%S"),
            "tasks": len(only or SUITE), "rows": rows}


def _dump(rows: list[dict], p: Path, tasks: int) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    body = {"version": __version__, "date": time.strftime("%Y-%m-%d %H:%M:%S"),
            "tasks": tasks, "rows": rows}
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(body, indent=2, ensure_ascii=False),
                   encoding="utf-8")
    tmp.replace(p)


def sweep_table(d: dict) -> str:
    rows = d.get("rows", [])
    lines = [f"sweep from {d.get('date')} — {d.get('tasks')} tasks per row", ""]
    w = max([len(r["label"]) for r in rows] + [10]) if rows else 10
    lines.append(f"{'entry':<{w}}  {'passed':>8}  {'sec':>7}  {'tools':>5} "
                 f"{'fails':>5}  {'tokens':>9}  {'$':>6}")
    for r in rows:
        tok = r["prompt_tokens"] + r["completion_tokens"]
        cost = f"{r['cost_usd']:.2f}" if r.get("cost_usd") else "0"
        lines.append(f"{r['label']:<{w}}  {r['passed']:>3}/{r['total']:<4} "
                     f"{r['seconds']:>7.0f}  {r['tools']:>5}  {r['fails']:>5}  "
                     f"{tok:>9}  {cost:>6}")
    # per-task grid: rows = tasks, columns = entries (shows WHERE models break)
    if len(rows) > 1:
        ids = [t.id for t in SUITE
               if any(t.id in {x["id"] for x in r["results"]} for r in rows)]
        lines.append("")
        tw = max([len(i) for i in ids] + [10])
        cw = 12
        lines.append(f"{'task':<{tw}}  " +
                     "  ".join(f"{r['label'][:cw]:^{cw}}" for r in rows))
        for i in ids:
            cells = []
            for r in rows:
                x = next((q for q in r["results"] if q["id"] == i), None)
                if x is None:
                    cells.append("-".center(cw))
                else:
                    cells.append({True: "PASS", False: "FAIL",
                                  None: "n/a"}[x["passed"]].center(cw))
            lines.append(f"{i:<{tw}}  " + "  ".join(cells))
    return "\n".join(lines)


def sweep_main(cfg, ui, entries, only=None, base_url="", hermes_cmd="",
               out=None, show=False) -> int:
    p = Path(out) if out else Path(cfg.root) / ".godgpt" / "bench" / "sweep-latest.json"
    if show:
        try:
            print(sweep_table(json.loads(p.read_text(encoding="utf-8"))))
            return 0
        except (OSError, ValueError) as e:
            ui.error(f"sweep-show: no saved sweep yet ({e})")
            return 1
    if not entries:
        ui.error("bench-sweep: give at least one --sweep harness:model entry")
        return 1
    d = run_sweep(cfg, ui, entries, only=only, base_url=base_url,
                  hermes_cmd=hermes_cmd, out=out)
    _dump(d["rows"], p, d["tasks"])
    print()
    print(sweep_table(d))
    print(f"\nbench-sweep: saved to {p}")
    return 0
