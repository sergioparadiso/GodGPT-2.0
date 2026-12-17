"""Harness-vs-model matrix: `python -m godgpt --bench-matrix`.

A head-to-head between two agent CLIs is really two questions tangled together:
which HARNESS (agent loop, tools, subagents) is better, and which MODEL is
better. Running one CLI against one model cannot separate them. This runner
scores the SAME suite on every cell of the grid:

                    model ->  qwen (local)        claude (subscription)
    harness  godgpt           your loop, Qwen     your loop, Claude
             claude-code      Claude Code + Qwen  Claude Code + Claude

The two axes are made possible by two pieces of plumbing that already exist:

* GodGPT side: `--provider openai --base-url ... --model ...` (or the
  GODGPT_* env vars) points our loop at any OpenAI-compatible endpoint, and
  `--provider claude-cli` (godgpt/claude_cli.py) uses the Claude subscription
  as the model *inside* our loop.
* Claude Code side: ANTHROPIC_BASE_URL + ANTHROPIC_AUTH_TOKEN (see
  bench_claude.claude_env) point the `claude` CLI at any Anthropic-compatible
  /v1/messages endpoint, so Claude Code's own agent loop can drive Qwen.

Reading the grid: a row difference at fixed column = harness effect. A column
difference at fixed row = model effect. Cells that need a feature the harness
does not have (persistent memory) are n/a, not failed.

Cost note: the Claude Code CLI reports its own USD; GodGPT has no price book,
so its cost cell is derived from the Claude CLI's own number for the same model
when available (marked ~), otherwise blank.
"""
from __future__ import annotations

import copy
import json
import time
from pathlib import Path

from . import __version__
from .bench import SUITE
from .bench_claude import build_env, run_suite_claude


# ---------------------------------------------------------------------------
# cells
# ---------------------------------------------------------------------------

def default_cells(qwen_base: str = "", qwen_model: str = "",
                  claude_base: str = "", claude_token: str = "") -> list[dict]:
    """The 2x2 grid. A cell with no way to reach its model is skipped, so the
    same command works on a box with only one of the two endpoints up.

    qwen_*  = the OpenAI-compatible endpoint GodGPT should drive (and whose
              Anthropic twin claude_base is, for the Claude Code side).
    claude_base = Anthropic-compatible URL for the claude CLI; when empty the
              claude-code cells use the CLI's own login.
    """
    cells = []
    if qwen_base and qwen_model:
        cells.append({"harness": "godgpt", "model": qwen_model, "axis": "qwen",
                      "provider": "openai", "base_url": qwen_base,
                      "label": f"godgpt x {qwen_model}"})
    cells.append({"harness": "godgpt", "model": "claude-cli", "axis": "claude",
                  "provider": "claude-cli", "label": "godgpt x claude-cli"})
    # "model" is what we actually pass on the command line ("" = let the CLI use
    # its own login default); "model_name" is display-only. Passing the display
    # string as --model makes the CLI reject it as unrecognized_model.
    for axis, model, base, shown in (("qwen", qwen_model, claude_base, qwen_model),
                                     ("claude", "opus", "", "claude (opus)")):
        # the qwen column drives Claude Code through the gateway; the claude
        # column must use the CLI's OWN login (its default model does not exist
        # on a local gateway, and the subscription is where Claude lives).
        if axis == "qwen" and not (claude_base and qwen_model):
            continue
        cells.append({"harness": "claude-code", "model": model,
                      "model_name": shown, "axis": axis, "claude_base": base,
                      "label": f"claude-code x {shown}"})
    return cells


def _godgpt_cfg(cfg, cell):
    """A cfg copy whose endpoint is this cell's model (GodGPT harness)."""
    c = copy.copy(cfg)
    if cell.get("provider") == "claude-cli":
        c.endpoint = copy.copy(cfg.endpoint)
        c.endpoint.provider = "claude-cli"
        c.endpoint.model = cell.get("model_name") or "opus"
    else:
        c.endpoint = copy.copy(cfg.endpoint)
        c.endpoint.provider = cell.get("provider", "openai")
        c.endpoint.base_url = cell.get("base_url", "")
        c.endpoint.model = cell.get("model", "")
        c.endpoint.api_key = cell.get("api_key", "") or "none"
    return c


def run_cell(cfg, cell, only=None, on_result=None) -> dict:
    """One (harness, model) cell over the suite (or the `only` subset)."""
    if cell["harness"] == "godgpt":
        from .bench import run_suite
        c = _godgpt_cfg(cfg, cell)
        c.safety = "auto"
        c.self_improve = False
        s = run_suite(c, only=only, on_result=on_result,
                      workspace=Path(cfg.root) / ".godgpt" / "bench" / "matrix" / cell_id(cell))
        s["harness"] = "godgpt"
        s["axis"] = cell.get("axis", "")
        s["label"] = cell["label"]
        return s
    env, replace = build_env(cell.get("claude_base", ""), cell.get("claude_token", ""))
    s = run_suite_claude(task_ids=only,
                         claude_cmd=getattr(cfg, "claude_command", "claude") or "claude",
                         model=cell.get("model", ""),
                         env=env, replace_env=replace, endpoint=cell.get("claude_base", ""),
                         label=cell["label"], on_result=on_result, root=str(Path(cfg.root)))
    s["harness"] = "claude-code"
    s["axis"] = cell.get("axis", "")
    s["label"] = cell["label"]
    s["model"] = cell.get("model_name") or cell.get("model") or "claude (login)"
    return s


def cell_id(cell: dict) -> str:
    return f"{cell['harness']}__{cell.get('axis', 'x')}"


def _dump(cells: list[dict], p: Path, tasks: int, final: bool = False,
          seconds: float = 0.0) -> None:
    """Write the partial (or final) grid. Written after every cell so a
    background run can be polled with --matrix-show."""
    body = {"version": __version__, "date": time.strftime("%Y-%m-%d %H:%M:%S"),
            "suite": len(SUITE), "tasks": tasks, "seconds": seconds,
            "complete": final, "cells": cells}
    try:
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(body, indent=2, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# table
# ---------------------------------------------------------------------------

def _shared_ids() -> list[str]:
    """Task ids every cell can be scored on (per_task_table's SHARED block:
    the GodGPT-only moat tasks are excluded so the godgpt row is not inflated
    against cells where they are n/a by design)."""
    from .bench import GODGPT_ONLY
    return [t.id for t in SUITE if t.id not in GODGPT_ONLY and t.id != "memory-loop"]


def _pct(cell: dict) -> str:
    # percentages over the SHARED task ids only, computed from the cell's own
    # results (same filter as per_task_table) — a cell total that includes
    # moat tasks would not be comparable with one that excludes them
    tot = cell.get("total") or 0
    if not tot:
        return "skipped"        # dead cell: no scored tasks at all
    shared = set(_shared_ids())
    rs = [x for x in cell.get("results", [])
          if x.get("id") in shared and x.get("passed") is not None]
    if rs:
        ok = sum(1 for x in rs if x["passed"])
        return f"{ok}/{len(rs)} ({100.0 * ok / len(rs):.0f}%)"
    return f"{cell.get('passed', 0)}/{tot} ({100.0 * cell.get('passed', 0) / tot:.0f}%)"


def matrix_table(cells: list[dict]) -> str:
    """Rows = harness, columns = model axis. The point of the whole exercise:
    read a row for the harness effect, a column for the model effect."""
    by = {(c.get("harness"), c.get("axis")): c for c in cells}
    harnesses = sorted({c.get("harness") for c in cells})
    axes = [a for a in ("qwen", "claude") if any(c.get("axis") == a for c in cells)]
    extra = sorted({c.get("axis") for c in cells} - set(axes))
    axes += extra
    lines = []
    hw = max([len(h) for h in harnesses] + [8])
    cw = 26
    corner = "harness \\ model"
    lines.append(f"{corner:<{hw}}  " + "  ".join(f"{a:^{cw}}" for a in axes))
    for h in harnesses:
        row = []
        for a in axes:
            c = by.get((h, a))
            if not c:
                row.append("-".center(cw))
                continue
            cost = c.get("cost_usd")
            tail = f" ${cost:.2f}" if cost else ""
            row.append(f"{_pct(c)} {c.get('seconds', 0):.0f}s{tail}".center(cw))
        lines.append(f"{h:<{hw}}  " + "  ".join(row))
    lines.append("")
    for c in cells:
        lines.append(f"  {c.get('label'):<34} model={c.get('model', ''):<24} "
                     f"tools={c.get('tools', 0):>4} workers={c.get('workers', 0):>3} "
                     f"depth={c.get('max_depth', 0)} "
                     f"tok={c.get('prompt_tokens', 0)}+{c.get('completion_tokens', 0)}")
    return "\n".join(lines)


def per_task_table(cells: list[dict]) -> str:
    """Same tasks down the rows, one pass/fail column per cell — shows WHICH
    tasks a harness wins, not just the aggregate. Split into a SHARED block
    (every cell scored on identical tasks — the only fair comparison) and a
    MOAT block (GodGPT-only capabilities; external cells are n/a by design
    and excluded from the shared totals)."""
    from .bench import GODGPT_ONLY
    all_ids = [t.id for t in SUITE]
    shared = [i for i in all_ids if i not in GODGPT_ONLY and i != "memory-loop"]
    moat = [i for i in all_ids if i in GODGPT_ONLY or i == "memory-loop"]
    ids = shared
    w = max([len(i) for i in all_ids] + [10])
    cw = 12
    lines = ["SHARED TASKS (parity — identical task set in every cell)"]
    lines.append(f"{'task':<{w}}  " + "  ".join(f"{c['label'][:cw]:^{cw}}" for c in cells))
    for i in ids:
        row = []
        for c in cells:
            r = next((x for x in c.get("results", []) if x["id"] == i), None)
            if r is None:
                row.append("-".center(cw))
                continue
            mark = {True: "PASS", False: "FAIL", None: "n/a"}[r["passed"]]
            row.append(f"{mark} {r['seconds']:>5.0f}s"[:cw].ljust(cw))
        lines.append(f"{i:<{w}}  " + "  ".join(row))
    # shared totals per cell
    tot = []
    for c in cells:
        rs = [x for x in c.get("results", []) if x["id"] in shared]
        ok = sum(1 for x in rs if x["passed"])
        tot.append(f"{ok}/{sum(1 for x in rs if x['passed'] is not None)}".ljust(cw))
    lines.append(f"{'SHARED TOTAL':<{w}}  " + "  ".join(tot))
    lines.append("")
    lines.append("MOAT TASKS (GodGPT-only; external cells n/a by design)")
    for i in moat:
        row = []
        for c in cells:
            r = next((x for x in c.get("results", []) if x["id"] == i), None)
            if r is None:
                row.append("-".center(cw))
                continue
            row.append({True: "PASS", False: "FAIL",
                        None: "n/a"}[r["passed"]].center(cw))
        lines.append(f"{i:<{w}}  " + "  ".join(row))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI front
# ---------------------------------------------------------------------------

def matrix_main(cfg, ui, only=None, out=None, cells=None, qwen_base="", qwen_model="",
                qwen_key="", claude_base="", claude_token="", claude_model="",
                godgpt_claude_model="", per_task=False) -> int:
    root = Path(cfg.root)
    cells = cells or default_cells(qwen_base or cfg.endpoint.base_url,
                                   qwen_model or cfg.endpoint.model,
                                   claude_base, claude_token)
    if qwen_key:
        for c in cells:
            c["api_key"] = qwen_key
    if claude_model:
        for c in cells:
            if c["harness"] == "claude-code" and c.get("axis") == "claude":
                c["model"] = claude_model
                c["model_name"] = claude_model
    if godgpt_claude_model:
        for c in cells:
            if c["harness"] == "godgpt" and c.get("provider") == "claude-cli":
                c["model_name"] = godgpt_claude_model
    n = len(only or SUITE)
    ui.info(f"bench-matrix: {len(cells)} cells x {n} tasks -> "
            f"{', '.join(c['label'] for c in cells)}")
    p = Path(out) if out else root / ".godgpt" / "bench" / "matrix-latest.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    results, t0 = [], time.time()
    for cell in cells:
        print(f"\n=== {cell['label']} ===")
        shown = []

        def _show(r, acc=shown):
            mark = {True: "PASS", False: "FAIL", None: "n/a"}[r["passed"]]
            print(f"  {mark} {r['id']:<14} {r['seconds']:>7.1f}s "
                  f"tools={r.get('tools', 0):>3} workers={r.get('workers', 0)}"
                  f"{'  ' + r.get('error', '')}".rstrip())

        try:
            s = run_cell(cfg, cell, only=only, on_result=_show)
        except Exception as e:                      # one dead cell must not kill the grid
            ui.error(f"cell {cell['label']} failed: {type(e).__name__}: {e}")
            s = {"harness": cell["harness"], "axis": cell.get("axis", ""),
                 "label": cell["label"], "model": cell.get("model", ""),
                 "passed": 0, "total": 0, "seconds": 0.0, "tools": 0, "workers": 0,
                 "max_depth": 0, "prompt_tokens": 0, "completion_tokens": 0,
                 "results": [], "error": f"{type(e).__name__}: {e}"}
        results.append(s)
        # keep the file live: a full grid takes an hour+, and a background run
        # must be readable (and partially usable) before the last cell lands.
        _dump(results, p, n)
    _dump(results, p, n, final=True, seconds=round(time.time() - t0, 1))
    print()
    print(matrix_table(results))
    if per_task:
        print()
        print(per_task_table(results))
    print(f"\nbench-matrix: saved to {p} in {round(time.time() - t0, 1)}s")
    return 0


def matrix_show(root: Path, out=None) -> str:
    """Re-print the last matrix without re-running anything."""
    p = Path(out) if out else Path(root) / ".godgpt" / "bench" / "matrix-latest.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    return (f"matrix from {d.get('date')} (suite {d.get('suite')}, "
            f"{d.get('tasks')} tasks)\n" + matrix_table(d.get("cells", []))
            + "\n\n" + per_task_table(d.get("cells", [])))
