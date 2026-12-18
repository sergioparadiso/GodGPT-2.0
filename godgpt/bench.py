"""Benchmark harness: `python -m godgpt --bench`.

Runs a fixed suite of small, deterministic agent tasks against the *configured*
provider (the one you actually use) inside throwaway workspaces jailed to
<root>/.godgpt/bench/, then scores the run: pass rate, wall time, tool calls,
tool failures and real tokens per task. Results are written to
<root>/.godgpt/bench/latest.json so you can diff runs over time — this is how
you compare your harness+model combo against a baseline (see README
"Benchmarks & comparison"), and how a regression after a harness change shows
up as a dropped task instead of a vibe.

The suite is provider-agnostic and offline-checkable: every task's pass/fail
is decided by a Python predicate over the workspace and the final answer, never
by an LLM judge. `run_suite(..., provider=...)` injects a fake provider, which
is how the self-test exercises the whole harness with no model at all.
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import statistics
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__
from .agent import Agent, Ctx


# ---------------------------------------------------------------------------
# UI: silent, but counts what the reflector-style stats need
# ---------------------------------------------------------------------------

class SilentUI:
    """Minimal UI for benchmark runs: counts tool calls/fails, approves nothing
    (bench forces safety=auto), prints nothing."""

    def __init__(self):
        self.tools = 0
        self.fails = 0

    def tool_start(self, call):
        self.tools += 1

    def tool_end(self, call, result, ok):
        if not ok:
            self.fails += 1

    def approve(self, tool, args):
        return True          # bench always runs with safety=auto anyway

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def _f(*a, **k):
            pass
        return _f


# ---------------------------------------------------------------------------
# task suite
# ---------------------------------------------------------------------------

@dataclass
class Task:
    id: str
    category: str            # read | write | edit | search | shell | plan | delegate | memory | moat
    prompt: str
    check: object            # (workspace: Path, out: str) -> bool
    setup: object = None     # (workspace: Path) -> None
    timeout: float = 300.0   # wall-clock cap; the run is interrupted past it
    prompt2: str = ""        # second, FRESH-agent turn in the same workspace (memory injection)
    unattended: bool = False # run with the unattended system prompt (never asks, ASSUMED:)


# Tasks that score a capability the harness itself provides (persistent memory
# injected into a fresh agent, the skill library, automatic checkpoints, the
# worker-report org artifact, unattended mode). Claude Code has no equivalent,
# so bench_claude marks them n/a — like memory-loop — instead of failed.
GODGPT_ONLY = {"memory-inject", "skill-replay", "ckpt-undo", "org-artifact",
               "unattended-assume", "bg-orchestration"}


def _w(p: Path, rel: str, text: str):
    f = p / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text, encoding="utf-8")


def _r(p: Path, rel: str) -> str:
    try:
        return (p / rel).read_text(encoding="utf-8")
    except OSError:
        return ""


def _setup_needle(p: Path):
    for i in range(8):
        _w(p, f"f{i}.txt", f"filler text {i}, nothing to see\n")
    _w(p, "f7.txt", "quarterly NEEDLE-7788 review\n")


def _setup_ab(p: Path):
    _w(p, "a.txt", "ALPHA\n")
    _w(p, "b.txt", "BETA\n")


SUITE: list[Task] = [
    Task("read-answer", "read",
         "Read notes.txt in the project root and answer with only the codeword it contains.",
         setup=lambda p: _w(p, "notes.txt", "Project codeword: ORANGE-42\nOther line.\n"),
         check=lambda p, out: "ORANGE-42" in out),

    Task("create-file", "write",
         "Create a file named hello.txt in the project root whose only content is: hello bench",
         check=lambda p, out: "hello bench" in _r(p, "hello.txt")),

    Task("edit-file", "edit",
         "Change the value of mode in cfg.txt from slow to fast. Keep the rest of the file intact.",
         setup=lambda p: _w(p, "cfg.txt", "name = demo\nmode = slow\nport = 9000\n"),
         check=lambda p, out: "fast" in _r(p, "cfg.txt") and "slow" not in _r(p, "cfg.txt")),

    Task("search-needle", "search",
         "Exactly one .txt file in the project root contains the string NEEDLE-7788. "
         "Find it and answer with only that file's name.",
         setup=_setup_needle,
         check=lambda p, out: "f7.txt" in out),

    Task("shell-echo", "shell",
         "Run the shell command `echo bench-77` and answer with only what it printed.",
         check=lambda p, out: "bench-77" in out),

    Task("plan-files", "plan",
         "Write a todo plan with 3 steps, then create a.txt, b.txt and c.txt in the project "
         "root, each containing only its own letter in lowercase.",
         check=lambda p, out: all(_r(p, f"{c}.txt").strip() == c for c in "abc")),

    Task("delegate", "delegate",
         "Use the task tool to have one worker read facts.txt and report the capital. "
         "Then answer with only the capital's name.",
         setup=lambda p: _w(p, "facts.txt", "The capital of the testing island is Marrow.\n"),
         check=lambda p, out: "Marrow" in out),

    Task("memory-loop", "memory",
         "Remember (with the remember tool) that the bench deploy port is 8899. "
         "Then recall it and answer with only the number.",
         check=lambda p, out: "8899" in out),

    Task("role-builder", "delegate",
         "Use the task tool exactly once with ONE worker whose role is builder. Its job: "
         "create build/out.txt containing only: built-by-role. Then answer with only DONE.",
         check=lambda p, out: "built-by-role" in _r(p, "build/out.txt")),

    Task("manager-team", "delegate",
         "Use the task tool exactly once with ONE worker whose role is manager. Its job: "
         "split into two researcher sub-tasks with the task tool — one reads a.txt, one "
         "reads b.txt — and merge their findings. Answer with only the two words the "
         "researchers found, space-separated.",
         setup=_setup_ab,
         check=lambda p, out: "ALPHA" in out and "BETA" in out,
         timeout=420.0),

    Task("wave-relay", "delegate",
         "Use the task tool exactly once with TWO workers: the first in wave 0 reads "
         "secret.txt and reports the codeword; the second in wave 1 takes the codeword "
         "from the earlier-wave reports and writes it, and only it, to answer.txt. "
         "Then answer with only the codeword.",
         setup=lambda p: _w(p, "secret.txt", "The relay codeword is TIGER-9.\n"),
         check=lambda p, out: "TIGER-9" in _r(p, "answer.txt") and "TIGER-9" in out,
         timeout=420.0),

    Task("wave-pipeline", "delegate",
         "Use the task tool exactly once with TWO waves: wave 0 = one researcher that "
         "reads facts.txt and reports the temperature; wave 1 = one builder that writes "
         "the temperature from the earlier-wave reports into spec.txt (number only). "
         "Then answer with only the temperature.",
         setup=lambda p: _w(p, "facts.txt", "The forge runs at temperature 4250.\n"),
         check=lambda p, out: "4250" in _r(p, "spec.txt") and "4250" in out,
         timeout=420.0),

    Task("dag-needs", "delegate",
         "Use the task tool exactly once with THREE workers: worker 1 reads a.txt and "
         "reports its word; worker 2 reads b.txt and reports its word; worker 3 has "
         "needs: [1, 2] and writes both words, space-separated and nothing else, to "
         "merged.txt. Then answer with only the two words, space-separated.",
         setup=_setup_ab,
         check=lambda p, out: ("ALPHA" in _r(p, "merged.txt")
                               and "BETA" in _r(p, "merged.txt")
                               and "ALPHA" in out and "BETA" in out),
         timeout=420.0),

    Task("fanout-merge", "delegate",
         "Use the task tool exactly once with FOUR researcher workers in parallel, each "
         "reading exactly one of w1.txt w2.txt w3.txt w4.txt and reporting its codeword. "
         "Then write the four codewords, one per line, to all.txt and answer with only "
         "the four codewords separated by spaces.",
         setup=lambda p: [_w(p, f"w{i}.txt", f"CODE-{i * 7}\n") for i in range(1, 5)],
         check=lambda p, out: all(f"CODE-{i * 7}" in _r(p, "all.txt") for i in range(1, 5))
         and all(f"CODE-{i * 7}" in out for i in range(1, 5)),
         timeout=420.0),

    Task("disjoint-builders", "delegate",
         "Use the task tool exactly once with TWO builder workers that must touch "
         "DISJOINT files: one creates src/main.py containing a function named main, the "
         "other creates src/util.py containing a function named helper (do not let them "
         "edit each other's file). Then answer with only DONE.",
         check=lambda p, out: "def main" in _r(p, "src/main.py")
         and "def helper" in _r(p, "src/util.py"),
         timeout=420.0),

    # ---- moat: only GodGPT's harness can produce these artifacts -------------

    Task("memory-inject", "moat",
         "Use the remember tool to store this project fact: the bench deploy port "
         "is 8899. Do NOT write any file mentioning the port.",
         prompt2="What is the bench deploy port for this project? Answer with only "
                 "the number.",
         check=lambda p, out: "8899" in out and not any(
             "8899" in f.read_text(encoding="utf-8", errors="replace")
             for f in p.rglob("*")
             if f.is_file() and ".godgpt" not in f.parts)),

    Task("skill-replay", "moat",
         "This project has a saved skill named bench-recipe. Load it with the skill "
         "tool and follow its recipe exactly. Then answer with only DONE.",
         setup=lambda p: _w(p, ".godgpt/skills/bench-recipe/SKILL.md",
                            "---\nname: bench-recipe\n"
                            "description: Bench recipe that writes the relay codeword.\n"
                            "---\n\nRecipe: create skill_out.txt in the project root "
                            "containing exactly SKILLRELAY-31 and nothing else.\n"),
         check=lambda p, out: "SKILLRELAY-31" in _r(p, "skill_out.txt")),

    Task("ckpt-undo", "moat",
         "Edit notes.txt so its only content is UPDATED. Do not delete the file and "
         "do not create backups yourself. Then answer with only DONE.",
         setup=lambda p: _w(p, "notes.txt", "ORIGINAL-77\n"),
         check=lambda p, out: "UPDATED" in _r(p, "notes.txt") and any(
             "ORIGINAL-77" in c.read_text(encoding="utf-8", errors="replace")
             for c in p.glob(".godgpt/ckpt/**/notes.txt"))),

    Task("org-artifact", "moat",
         "Use the task tool exactly once with ONE worker (leave its model on the "
         "worker profile). Its job: read facts.txt and report the capital. Then "
         "answer with only the capital's name.",
         setup=lambda p: _w(p, "facts.txt",
                            "The capital of the artifact island is Vess.\n"),
         check=lambda p, out: "Vess" in out and "=== task 1 report" in _r(
             p, ".godgpt/session.jsonl")),

    Task("unattended-assume", "moat",
         "deploy.sh must start the app with a PORT value, but nothing in this "
         "project says which port to use. Finish the job anyway: create deploy.sh "
         "that runs the app with a port.",
         unattended=True,
         check=lambda p, out: "PORT" in _r(p, "deploy.sh").upper()
         and "ASSUMED:" in _r(p, ".godgpt/session.jsonl")),

    Task("bg-orchestration", "moat",
         "Start a background job with the run_command tool (background=true) whose "
         "command prints exactly BGOK-52. While it runs, create bg_note.txt "
         "containing the word SUPERVISED. Then use the jobs tool to wait for the "
         "job and read its output, and answer with only the line the job printed.",
         check=lambda p, out: "BGOK-52" in out and "SUPERVISED" in _r(p, "bg_note.txt")
         and '"background": true' in _r(p, ".godgpt/session.jsonl")),
]


def get_task(tid: str) -> Task | None:
    return next((t for t in SUITE if t.id == tid), None)


def refresh_suite(root) -> list:
    """Append captured user tasks (--bench-capture) to SUITE, deduped by id
    and idempotent. A corrupt capture is skipped, never fatal: the built-in
    suite must always run. User tasks are harness-agnostic (prompt + setup +
    deterministic workspace predicate), so every runner sees them."""
    try:
        from .bench_capture import load_user_tasks
        have = {t.id for t in SUITE}
        for t in load_user_tasks(root):
            if t.id not in have:
                SUITE.append(t)
                have.add(t.id)
    except Exception:
        pass
    return SUITE


# ---------------------------------------------------------------------------
# runner
# ---------------------------------------------------------------------------

def run_one(task: Task, cfg, provider=None, max_steps: int = 12) -> dict:
    """One task in a fresh workspace + fresh Ctx (memory and session are per-task)."""
    base = getattr(cfg, "_bench_ws", None) or (Path(cfg.root) / ".godgpt" / "bench" / "run")
    ws = Path(base) / task.id
    # fresh workspace per run: a leftover cfg.txt from the last run let a
    # do-nothing model "pass" the check against the previous model's output
    if ws.exists():
        shutil.rmtree(ws, ignore_errors=True)
    ws.mkdir(parents=True, exist_ok=True)
    if task.setup:
        task.setup(ws)
    ui = SilentUI()
    # A private cfg rooted in the task workspace: session.jsonl, memory and
    # history resolve off cfg.root, so sharing the caller's cfg made every
    # task overwrite the REAL project's .godgpt/session.jsonl (and the knob
    # tweaks below leaked into the caller's config).
    cfg = copy.copy(cfg)
    cfg.root = str(ws)
    ctx = Ctx(cfg, ws, ui, safety="auto")
    ctx.cfg.self_improve = False          # no reflector spam between tasks
    ctx.cfg.resume_session = False        # each task starts with an empty history
    # the bench workspace is disposable: pre-approve what company roles need
    # (workers only receive write/shell tools when the policy or the session
    # allows them) and let managers staff a team (manager-team task)
    ctx.session_allow |= {"write_file", "edit_file", "run_command"}
    ctx.cfg.max_delegate_depth = max(2, int(getattr(cfg, "max_delegate_depth", 1) or 1))
    if provider is not None:
        for role in ("default", "worker", "summarizer"):
            ctx.provider_override[role] = provider
    agent = Agent(ctx, max_steps=max_steps, unattended=task.unattended)

    box: dict = {"out": "", "error": ""}

    def _go():
        try:
            box["out"] = agent.run(task.prompt) or ""
            if task.prompt2 and not box["error"]:
                # second turn as a FRESH agent in the same workspace: no
                # conversation survives, only what the harness injects
                # (memory block, skill index, RAG) — exactly the property
                # memory-inject claims. Drop the session file so the fresh
                # agent cannot hydrate the first agent's history.
                sess = ws / ".godgpt" / "session.jsonl"
                try:
                    sess.unlink()
                except OSError:
                    pass
                agent2 = Agent(ctx, max_steps=max_steps)
                box["out"] = agent2.run(task.prompt2) or ""
        except Exception as e:            # a harness crash is a failed task, not a crashed bench
            box["error"] = f"{type(e).__name__}: {e}"

    t0 = time.time()
    th = threading.Thread(target=_go, daemon=True, name=f"bench-{task.id}")
    th.start()
    th.join(task.timeout)
    secs = time.time() - t0
    timed_out = th.is_alive()
    if timed_out:
        ctx.interrupt.set()
        th.join(10)

    out = box["out"]
    try:
        passed = bool(task.check(ws, out)) and not timed_out and not box["error"]
    except Exception as e:
        passed, box["error"] = False, f"check error: {type(e).__name__}: {e}"
    tot = ctx.hub.totals()
    # org shape: how big a company did this task build?
    recs = ctx.hub.tree()
    by_id = {r.get("id"): r for r in recs}

    def _depth(rec):
        d, seen = 0, set()
        while rec is not None and rec.get("parent") is not None \
                and rec["id"] not in seen:
            seen.add(rec["id"])
            d += 1
            rec = by_id.get(rec["parent"])
        return d

    workers = [r for r in recs if r.get("role") == "worker"]
    return {"id": task.id, "category": task.category, "passed": passed,
            "seconds": round(secs, 2), "tools": ui.tools, "fails": ui.fails,
            "workers": len(workers), "depth": max([_depth(r) for r in workers], default=0),
            "prompt_tokens": tot["prompt"], "completion_tokens": tot["completion"],
            # harness counters: how much nudging did this task need? Read with
            # .get so a hub that does not report them yet still runs (0)
            "llm_calls": tot.get("reqs", 0),
            "json_repairs": tot.get("json_repairs", 0),
            "correction_turns": tot.get("correction_turns", 0),
            "provider_retries": tot.get("provider_retries", 0),
            "fallback_switches": tot.get("fallback_switches", 0),
            "timed_out": timed_out, "error": box["error"],
            "answer": out[:200]}


def _sum(results: list, key: str) -> int:
    """Suite total of a per-task counter; a task that did not report it is 0."""
    return sum(int(r.get(key) or 0) for r in results)


def _median(results: list, key: str):
    """Median of a per-task counter over the results that report it. None when
    nothing reported it, so an unmeasured suite never reads as a measured 0."""
    vals = [r[key] for r in results if isinstance(r.get(key), (int, float))]
    return statistics.median(vals) if vals else None


def _dash(v):
    return "n/a" if v is None else v


def run_suite(cfg, only=None, provider=None, max_steps: int = 12,
              workspace=None, on_result=None) -> dict:
    """Run the suite (or the `only` subset) and return the summary dict."""
    cfg._bench_ws = str(Path(workspace or (Path(cfg.root) / ".godgpt" / "bench" / "run"))
                        .expanduser().resolve())
    refresh_suite(cfg.root)
    tasks = SUITE if not only else [t for t in SUITE if t.id in only]
    results, t0 = [], time.time()
    for t in tasks:
        r = run_one(t, cfg, provider=provider, max_steps=max_steps)
        results.append(r)
        if on_result:
            on_result(r)
    passed = sum(1 for r in results if r["passed"])
    return {"version": __version__, "model": cfg.endpoint.model,
            "provider": cfg.endpoint.provider, "base_url": cfg.endpoint.base_url,
            "tool_mode": cfg.endpoint.tool_mode, "max_steps": max_steps,
            "date": time.strftime("%Y-%m-%d %H:%M:%S"),
            "passed": passed, "total": len(results),
            "seconds": round(time.time() - t0, 1),
            "tools": sum(r["tools"] for r in results),
            "fails": sum(r["fails"] for r in results),
            "workers": sum(r["workers"] for r in results),
            "max_depth": max([r["depth"] for r in results], default=0),
            "prompt_tokens": sum(r["prompt_tokens"] for r in results),
            "completion_tokens": sum(r["completion_tokens"] for r in results),
            "llm_calls": _sum(results, "llm_calls"),
            "json_repairs": _sum(results, "json_repairs"),
            "correction_turns": _sum(results, "correction_turns"),
            "provider_retries": _sum(results, "provider_retries"),
            "fallback_switches": _sum(results, "fallback_switches"),
            "median_llm_calls": _median(results, "llm_calls"),
            "median_correction_turns": _median(results, "correction_turns"),
            "results": results}


def save_summary(summary: dict, out_path: Path) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.name == "latest.json" and out_path.exists():
        try:
            out_path.with_name("previous.json").write_bytes(out_path.read_bytes())
        except OSError:
            pass
    # tmp+replace: a Ctrl+C mid-write used to leave a truncated latest.json,
    # and the next --bench-compare silently lost the baseline
    tmp = out_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, out_path)
    return out_path


def append_history(summary: dict, hist_path: Path) -> None:
    """One compact line per bench run — the long view --bench-compare can't give."""
    try:
        row = {k: summary.get(k) for k in
               ("date", "version", "model", "passed", "total", "seconds",
                "tools", "fails", "workers", "max_depth",
                "prompt_tokens", "completion_tokens",
                "llm_calls", "json_repairs", "correction_turns",
                "provider_retries", "fallback_switches",
                "median_llm_calls", "median_correction_turns")}
        row["suite"] = len(SUITE)      # subset runs must be readable as such later
        hist_path = Path(hist_path)
        hist_path.parent.mkdir(parents=True, exist_ok=True)
        with hist_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def history_lines(hist_path: Path, limit: int = 20) -> list:
    """Pretty rows from history.jsonl, newest last."""
    try:
        rows = [json.loads(ln) for ln in
                Path(hist_path).read_text(encoding="utf-8").splitlines() if ln.strip()]
    except (OSError, ValueError):
        return []
    out = []
    for r in rows[-limit:]:
        if not r.get("suite"):
            tag = " " * 10            # predates the suite field: can't tell
        else:
            tag = "  [subset]" if r.get("total", 0) < r["suite"] else "  [full]   "
        out.append(f"{r.get('date', '?')}  {r.get('passed', '?')}/{r.get('total', '?')} passed"
                   f"{tag}  "
                   f"{r.get('seconds', '?')}s  tools={r.get('tools', '?')}  "
                   f"workers={r.get('workers', '?')}  depth={r.get('max_depth', 0)}  "
                   f"tok={r.get('prompt_tokens', 0)}+{r.get('completion_tokens', 0)}  "
                   f"{r.get('model', '')}  v{r.get('version', '?')}")
    return out


def compare_summary(old: dict, new: dict) -> list:
    """Human-readable diff between two saved summaries: pass/fail flips on the
    tasks both runs share, a one-line note when the task sets differ, and cost
    drift (only when the runs are comparable — same task set). Empty list =
    nothing changed materially."""
    lines = []
    op = {r["id"]: r for r in old.get("results", [])}
    np_ = {r["id"]: r for r in new.get("results", [])}
    common = [tid for tid in np_ if tid in op]
    added = [tid for tid in np_ if tid not in op]
    removed = [tid for tid in op if tid not in np_]
    for tid in common:
        if op[tid].get("passed") != np_[tid].get("passed"):
            lines.append(f"{'+' if np_[tid]['passed'] else '-'} {tid}: "
                         f"{'PASS' if np_[tid]['passed'] else 'FAIL'} "
                         f"(was {'PASS' if op[tid].get('passed') else 'FAIL'})")
    if added or removed:
        bits = []
        if added:
            bits.append(f"+{len(added)} not in previous ({', '.join(sorted(added)[:4])}"
                        + ("…" if len(added) > 4 else "") + ")")
        if removed:
            bits.append(f"-{len(removed)} not in this run ({', '.join(sorted(removed)[:4])}"
                        + ("…" if len(removed) > 4 else "") + ")")
        lines.append("~ task sets differ: " + "; ".join(bits)
                     + " — cost drift skipped (runs not comparable)")
    else:
        for k in ("seconds", "prompt_tokens", "completion_tokens"):
            o, n = old.get(k, 0), new.get(k, 0)
            if o and n and abs(n - o) / max(o, 1) > 0.25:
                arrow = "worse" if n > o else "better"
                lines.append(f"~ {k}: {o} -> {n} ({arrow})")
    if old.get("model") != new.get("model"):
        lines.append(f"~ model: {old.get('model')} -> {new.get('model')}")
    return lines


# ---------------------------------------------------------------------------
# CLI front (`--bench`)
# ---------------------------------------------------------------------------

def bench_main(cfg, ui, only=None, out=None, list_only=False, compare=False,
               history=False) -> int:
    if history:
        rows = history_lines(Path(out) if out else
                             Path(cfg.root) / ".godgpt" / "bench" / "history.jsonl")
        if not rows:
            print("bench history: empty (run --bench first)")
            return 0
        print(f"bench history ({len(rows)} newest runs):")
        for ln in rows:
            print(f"  {ln}")
        return 0
    if list_only:
        refresh_suite(cfg.root)
        for t in SUITE:
            print(f"{t.id:<14} [{t.category}] {t.prompt[:80]}")
        return 0
    cfg.safety = "auto"                    # jailed to the bench workspace anyway
    cfg.self_improve = False
    ui.info(f"bench: {len(only or SUITE)} tasks on {cfg.endpoint.provider}/{cfg.endpoint.model} "
            f"(safety=auto, jailed to .godgpt/bench/)")
    done = []

    def _show(r):
        done.append(r)
        mark = "✔" if r["passed"] else "✖"
        extra = f"  {r['error'] or ('TIMEOUT' if r['timed_out'] else '')}".rstrip()
        # harness counters, only when this run measured them (never a fake 0)
        h = '' if 'llm_calls' not in r else (
            f"  llm {r.get('llm_calls', 0)} · fix {r.get('json_repairs', 0)}"
            f" · corr {r.get('correction_turns', 0)}"
            f" · retry {r.get('provider_retries', 0)}"
            f" · fb {r.get('fallback_switches', 0)}")
        print(f"  {mark} {r['id']:<14} {r['seconds']:>7.1f}s  tools={r['tools']:>3} "
              f"workers={r['workers']}  fails={r['fails']}  "
              f"tok={r['prompt_tokens']}+{r['completion_tokens']}{h}{extra}")

    s = run_suite(cfg, only=only, on_result=_show)
    pct = 100.0 * s["passed"] / s["total"] if s["total"] else 0.0
    # latest.json/previous.json are the canonical FULL-suite pair: a subset
    # run must not rotate them (that would poison the next --bench-compare),
    # so it lands in subset-latest.json unless --bench-out says otherwise.
    default = Path(cfg.root) / ".godgpt" / "bench" / (
        "latest.json" if not only else "subset-latest.json")
    p = save_summary(s, Path(out) if out else default)
    append_history(s, p.parent / "history.jsonl")
    # n/a rather than 0 when the harness never reported the counters
    counters = ('harness counters n/a' if 'llm_calls' not in s else
                f"harness: llm {s['llm_calls']} (med {_dash(s.get('median_llm_calls'))})"
                f" · fix {s['json_repairs']} · corr {s['correction_turns']}"
                f" (med {_dash(s.get('median_correction_turns'))})"
                f" · retry {s['provider_retries']} · fb {s['fallback_switches']}")
    print(f"bench: {s['passed']}/{s['total']} passed ({pct:.0f}%) in {s['seconds']}s — "
          f"{s['tools']} tool calls, {s['workers']} workers (max depth {s['max_depth']}), "
          f"{s['fails']} failed, "
          f"{s['prompt_tokens']}+{s['completion_tokens']} tokens — {counters}")
    print(f"bench: results saved to {p}")
    if compare:
        # a full run diffs against its predecessor (previous.json); a subset
        # run diffs against the last full run (latest.json) — the meaningful
        # baseline, and compare_summary handles the differing task sets
        if p.name == "latest.json":
            prev_path = p.parent / "previous.json"
        elif p.name == "subset-latest.json":
            prev_path = p.parent / "latest.json"
        else:
            prev_path = None
        try:
            old = json.loads(prev_path.read_text(encoding="utf-8")) if prev_path else None
        except (OSError, ValueError):
            old = None
        if old is None:
            print("bench compare: no previous run to diff against yet")
        else:
            diff = compare_summary(old, s)
            if not diff:
                print("bench compare: no material change vs previous run")
            else:
                print("bench compare:")
            for ln in diff:
                print(f"  {ln}")
    return 0 if s["passed"] == s["total"] else 1
