"""Head-to-head: the SAME bench suite against Claude Code CLI.

`python -m godgpt --bench-claude [--task ID ...]` runs each task's prompt in a
throwaway workspace through `claude -p ... --output-format json` (headless,
permissions bypassed — the bench workspace is disposable), scores it with the
EXACT same check() predicates the GodGPT bench uses, and writes
.godgpt/bench/claude-latest.json in the same summary shape. `--bench-versus`
then prints the side-by-side table (pass rate, seconds, tokens, cost, subagents
spawned) from the two latest.json files.

Fairness rules:
- same workspaces, same setup(), same checks, same wall-clock timeouts;
- prompts are translated 1:1 for tool vocabulary ("task tool" -> "Task tool"),
  never simplified — the difficulty is identical;
- tasks that need a feature Claude Code does not have (persistent project
  memory) are marked n/a, not failed;
- Claude Code's own JSON reports tokens and USD cost, so the comparison shows
  what the same outcome costs on each side.

This measures the COMBINATION (harness + model) the same way --bench does:
GodGPT runs whatever model godgpt.json points at; Claude runs whatever model
the Claude CLI is logged into. That is the comparison users actually care about.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from . import __version__
from .bench import GODGPT_ONLY, SUITE, get_task


# prompts speak GodGPT's tool names; translate to Claude Code's vocabulary.
# Order matters: longest/most specific first.
_TRANSLATIONS = [
    ("Use the task tool exactly once with ONE worker whose role is manager. Its job: "
     "split into two researcher sub-tasks with the task tool",
     "Spawn ONE subagent (Task tool) whose job is to split the work into two "
     "further sub-searches (read a.txt, read b.txt)"),
    ("Use the task tool exactly once with ONE worker whose role is builder. Its job: ",
     "Use the Task tool exactly once with ONE subagent. Its job: "),
    ("Use the task tool exactly once with TWO workers: ",
     "Use the Task tool exactly once with TWO subagents: "),
    ("Use the task tool exactly once with TWO waves: ",
     "Use the Task tool with TWO phases: "),
    ("Use the task tool exactly once with THREE workers: ",
     "Use the Task tool exactly once with THREE subagents: "),
    ("Use the task tool exactly once with FOUR researcher workers in parallel, each ",
     "Use the Task tool with FOUR parallel research subagents, each "),
    ("Use the task tool exactly once with THREE workers: ",
     "Use the Task tool with THREE subagents: "),
    ("Use the task tool exactly once with TWO builder workers that must touch "
     "DISJOINT files: ",
     "Use the Task tool with TWO parallel subagents that must touch DISJOINT files: "),
    ("worker 3 has needs: [1, 2] and writes",
     "worker 3 starts only after workers 1 and 2 have reported, and writes"),
    ("Use the task tool to have one worker ",
     "Use the Task tool to have one subagent "),
    ("Use the task tool exactly once with TWO workers ",
     "Use the Task tool exactly once with TWO subagents "),
    ("the task tool", "the Task tool"),
]

# tasks whose check depends on a GodGPT-only harness feature (persistent
# memory, the skill library, automatic checkpoints, the worker-report org
# artifact, unattended mode): reported as n/a, excluded from both pass rates.
NA_TASKS = {"memory-loop"} | GODGPT_ONLY
_NA_REASON = {
    "memory-loop": "n/a (no persistent memory in Claude Code)",
    "memory-inject": "n/a (no persistent memory injected into fresh runs)",
    "skill-replay": "n/a (no .godgpt skill library)",
    "ckpt-undo": "n/a (no automatic pre-write checkpoints)",
    "org-artifact": "n/a (no GodGPT worker-report artifact to score)",
    "unattended-assume": "n/a (no unattended ASSUMED: mode)",
    "bg-orchestration": "n/a (no background jobs with wake-on-completion)",
}


def translate(prompt: str) -> str:
    out = prompt
    for old, new in _TRANSLATIONS:
        out = out.replace(old, new)
    return out


def claude_env(base_url: str = "", token: str = "", extra: dict | None = None) -> dict:
    """Env vars to point the Claude Code CLI at an ARBITRARY Anthropic-compatible
    endpoint instead of claude.ai — this is what separates the harness from the
    model: `claude` driven against a local vLLM/LM Studio /v1/messages serves any
    model (e.g. Qwen) through Claude Code's own agent loop.

    Returns {} when nothing is overridden, so callers can pass it straight to
    subprocess.run(env=...) semantics via os.environ | result. `token` defaults
    to "bench-dummy" because the CLI refuses to run with a base_url override and
    no auth source; a real gateway key goes here instead.
    """
    out: dict = {}
    if base_url:
        out["ANTHROPIC_BASE_URL"] = base_url
        out["ANTHROPIC_AUTH_TOKEN"] = token or "bench-dummy"
    elif token:
        out["ANTHROPIC_AUTH_TOKEN"] = token
    out.update(extra or {})
    return out


# An ANTHROPIC_API_KEY inherited from the shell outranks the claude.ai login and
# silently reroutes traffic to api.anthropic.com, so it must be REMOVED (an empty
# string still counts as "a key is set") whenever we are not pointing at our own
# gateway. Callers pass this as subprocess env with replace_env=True.
_AUTH_REROUTE = ("ANTHROPIC_API_KEY",)


def build_env(base_url: str = "", token: str = "", extra: dict | None = None):
    """(env_dict, replace_env). With a gateway we scrub the inherited API key and
    hand back a full environment; without one we return None so the CLI keeps its
    own login and every inherited setting untouched."""
    over = claude_env(base_url, token, extra)
    if not base_url:
        return None, False
    env = {k: v for k, v in os.environ.items() if k not in _AUTH_REROUTE}
    env.update(over)
    return env, True


def quota_blocked(data: dict, err: str = "") -> str:
    """Non-empty when the CLI could not run because the SUBSCRIPTION/QUOTA is
    spent (HTTP 429, "hit your 5-hour limit"), rather than the model failing the
    task. Scoring a throttled call as a FAIL blames the harness for a billing
    window — the caller marks it n/a and stops the cell instead.

    Trust ONLY the structured signal (api_error_status == 429) and needles
    matched against stderr/exit text (`err`) — NEVER the model's final result
    payload, which can legitimately discuss rate limits and would otherwise n/a
    the task and abort the cell. Exception: with terminal_reason == 'api_error'
    the payload IS the error text. An api_error that is not about quota (a 500,
    a dropped connection) returns 'api error: ...': n/a for this task only, the
    caller stops the suite for 'quota...' alone."""
    status = data.get("api_error_status")
    reason = str(data.get("terminal_reason") or "")
    errtext = str(err or "").lower()
    if status == 429 or "429" in str(status):
        return f"quota/429: {str(data.get('result') or err)[:120]}".strip()
    api_error = reason == "api_error"
    if api_error:
        errtext += " " + str(data.get("result") or "").lower()
    for needle in ("hit your", "5-hour limit", "weekly limit", "rate limit",
                   "out of credits", "usage limit"):
        if needle in errtext:
            return f"quota: {str(data.get('result') or err)[:120]}".strip()
    if api_error:
        return f"api error: {str(data.get('result') or err)[:120]}".strip()
    return ""


def run_one_claude(task, claude_cmd: str = "claude", timeout: float | None = None,
                   model: str = "", env: dict | None = None,
                   replace_env: bool = False, root=None) -> dict:
    """One task through the Claude Code CLI in a fresh workspace. Returns a
    result dict shaped like bench.run_one's so the comparison can join them."""
    # root-anchored, NOT cwd-relative: --root D:\proj launched from elsewhere
    # used to build (and rmtree) workspaces in the launch dir while results
    # went to --root — two runs from different cwds collided
    base = Path(root or ".") / ".godgpt" / "bench" / "claude-run"
    ws = base / task.id
    if ws.exists():
        shutil.rmtree(ws, ignore_errors=True)
    ws.mkdir(parents=True, exist_ok=True)
    if task.setup:
        task.setup(ws)
    prompt = translate(task.prompt)
    argv = [claude_cmd, "-p", prompt, "--output-format", "json",
            "--dangerously-skip-permissions"]
    if model:
        argv += ["--model", model]
    t0 = time.time()
    err = ""
    data: dict = {}
    sub_env = env if replace_env else ({**os.environ, **env} if env else None)
    try:
        proc = subprocess.run(argv, cwd=str(ws), capture_output=True,
                              timeout=timeout or task.timeout, env=sub_env,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        raw = proc.stdout.decode("utf-8", "replace").strip()
        # the CLI prints one JSON object for --output-format json
        try:
            data = json.loads(raw)
        except ValueError:
            err = f"unparseable CLI output: {raw[:200]}"
        if proc.returncode != 0 and not err:
            err = f"exit {proc.returncode}: {proc.stderr.decode('utf-8', 'replace')[:200]}"
    except subprocess.TimeoutExpired:
        err = "timeout"
    except OSError as e:
        err = f"cannot run claude: {e}"
    secs = time.time() - t0

    out = str(data.get("result") or "")
    passed = False
    if not err:
        try:
            passed = bool(task.check(ws, out))
        except Exception as e:
            err = f"check error: {type(e).__name__}: {e}"
    blocked = quota_blocked(data, err)
    if blocked:
        passed, err = None, blocked
    usage = data.get("usage") or {}
    # Claude reports most prompt tokens in the cache fields (input_tokens is a
    # ~6-token sliver) — count them all, like ClaudeCliProvider._usage_total does
    p_tok = (int(usage.get("input_tokens") or 0)
             + int(usage.get("cache_read_input_tokens") or 0)
             + int(usage.get("cache_creation_input_tokens") or 0))
    sub = data.get("subagent_stats") or {}
    return {"id": task.id, "category": task.category, "passed": passed,
            "seconds": round(secs, 1), "tools": int(data.get("num_turns") or 0),
            "fails": 0, "workers": int(sub.get("spawned") or 0),
            "depth": 1 + (1 if int(sub.get("spawned_by_subagents") or 0) else 0),
            "prompt_tokens": p_tok,
            "completion_tokens": int(usage.get("output_tokens") or 0),
            "cost_usd": round(float(data.get("total_cost_usd") or 0.0), 4),
            "error": err, "timeout": task.timeout}


def run_suite_claude(task_ids=None, claude_cmd: str = "claude", model: str = "",
                     on_result=None, env: dict | None = None,
                     endpoint: str = "", label: str = "",
                     replace_env: bool = False, root=None) -> dict:
    """`env` re-points the CLI at another Anthropic-compatible endpoint (see
    claude_env), so the SAME harness can be scored on a non-Anthropic model."""
    from .bench import refresh_suite
    refresh_suite(root if root is not None else ".")
    tasks = [t for t in SUITE if (not task_ids or t.id in task_ids)]
    t0 = time.time()
    results = []
    for t in tasks:
        if t.id in NA_TASKS:
            r = {"id": t.id, "category": t.category, "passed": None,
                 "seconds": 0.0, "tools": 0, "fails": 0, "workers": 0, "depth": 0,
                 "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0,
                 "error": _NA_REASON.get(t.id, "n/a (GodGPT-only capability)")}
        else:
            r = run_one_claude(t, claude_cmd=claude_cmd, model=model, env=env,
                               replace_env=replace_env, root=root)
        results.append(r)
        if on_result:
            on_result(r)
        # a spent subscription throttles every remaining call identically; running
        # the rest of the suite would just mint fake failures
        if r["passed"] is None and str(r.get("error", "")).startswith("quota"):
            for rest in tasks[tasks.index(t) + 1:]:
                if rest.id in NA_TASKS:
                    continue
                skip = {"id": rest.id, "category": rest.category, "passed": None,
                        "seconds": 0.0, "tools": 0, "fails": 0, "workers": 0,
                        "depth": 0, "prompt_tokens": 0, "completion_tokens": 0,
                        "cost_usd": 0.0, "error": "n/a (subscription quota spent)"}
                results.append(skip)
                if on_result:
                    on_result(skip)
            break
    scored = [r for r in results if r["passed"] is not None]
    passed = sum(1 for r in scored if r["passed"])
    return {"version": __version__, "model": model or "claude-cli default",
            "provider": "claude-code", "base_url": endpoint,
            "harness": label or "claude-code", "tool_mode": "native",
            "max_steps": 0, "date": time.strftime("%Y-%m-%d %H:%M:%S"),
            "passed": passed, "total": len(scored),
            "seconds": round(time.time() - t0, 1),
            "tools": sum(r["tools"] for r in scored),
            "fails": sum(r["fails"] for r in scored),
            "workers": sum(r["workers"] for r in scored),
            "max_depth": max([r["depth"] for r in scored], default=0),
            "cost_usd": round(sum(r.get("cost_usd", 0.0) for r in scored), 4),
            "prompt_tokens": sum(r["prompt_tokens"] for r in scored),
            "completion_tokens": sum(r["completion_tokens"] for r in scored),
            "results": results}


def save_claude_summary(summary: dict, out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(out_path)
    return out_path


def claude_main(cfg, ui, only=None, out=None, versus=False, model="",
                base_url="", token="") -> int:
    """CLI front for --bench-claude / --bench-versus (mirrors bench_main).

    base_url/token re-point the Claude Code CLI at another Anthropic-compatible
    endpoint, which is how the SAME harness gets scored on a non-Anthropic model
    (Qwen through vLLM) — the harness-vs-model split.
    """
    root = Path(cfg.root)
    if versus and not only:
        # --bench-versus alone: just print the table from the two latest files
        gp = root / ".godgpt" / "bench" / "latest.json"
        cp = root / ".godgpt" / "bench" / "claude-latest.json"
        try:
            g = json.loads(gp.read_text(encoding="utf-8"))
            c = json.loads(cp.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            ui.error(f"bench versus: need both .godgpt/bench/latest.json and "
                     f"claude-latest.json ({e}) — run --bench and --bench-claude first")
            return 1
        print(versus_table(g, c))
        return 0
    tasks = [t for t in SUITE if (not only or t.id in only)]
    env, replace = build_env(base_url, token)
    ui.info(f"bench-claude: {len(tasks)} tasks through the Claude Code CLI "
            f"(headless, permissions bypassed, jailed to .godgpt/bench/claude-run/)")
    if base_url:
        ui.info(f"bench-claude: endpoint override -> {base_url} "
                f"(model {model or 'CLI default'} — same harness, different model)")
    if not shutil.which(getattr(cfg, "claude_command", "claude") or "claude"):
        ui.error("bench-claude: the `claude` CLI is not on PATH — install Claude Code "
                 "or set claude_command")
        return 1

    def _show(r):
        mark = {True: "✔", False: "✖", None: "–"}[r["passed"]]
        extra = f"  {r['error']}".rstrip()
        print(f"  {mark} {r['id']:<14} {r['seconds']:>7.1f}s  turns={r['tools']:>3} "
              f"subagents={r['workers']}  ${r.get('cost_usd', 0):.3f}{extra}")

    s = run_suite_claude(task_ids=only, claude_cmd=getattr(cfg, "claude_command", "claude")
                         or "claude", model=model, on_result=_show, env=env,
                         replace_env=replace,
                         endpoint=base_url, root=str(root),
                         label=f"claude-code{'/' + base_url if base_url else ''}")
    # run the same tasks on GodGPT too when --versus asked for a fresh pair
    default = Path(out) if out else root / ".godgpt" / "bench" / (
        "claude-subset-latest.json" if only else "claude-latest.json")
    p = save_claude_summary(s, default)
    pct = 100.0 * s["passed"] / s["total"] if s["total"] else 0.0
    print(f"bench-claude: {s['passed']}/{s['total']} passed ({pct:.0f}%) in {s['seconds']}s — "
          f"{s['workers']} subagents, ${s.get('cost_usd', 0):.3f}, "
          f"{s['prompt_tokens']}+{s['completion_tokens']} tokens")
    print(f"bench-claude: results saved to {p}")
    if versus:
        # a subset claude run compares against the godgpt run of the same subset
        gp = root / ".godgpt" / "bench" / ("subset-latest.json" if only else "latest.json")
        if only and not gp.exists():
            gp = root / ".godgpt" / "bench" / "latest.json"
        try:
            g = json.loads(gp.read_text(encoding="utf-8"))
            print()
            print(versus_table(g, s))
        except (OSError, ValueError):
            print("bench-claude: no matching godgpt run to compare against yet — "
                  "run --bench with the same --task picks")
    return 0 if s["passed"] == s["total"] else 1


def versus_table(godgpt: dict, claude: dict) -> str:
    """Side-by-side from the two summary dicts. Split in two sections so the
    parity numbers never mix with tasks the other harness cannot attempt:
    SHARED tasks (both sides scored, the only fair pass-rate comparison) and
    MOAT tasks (GodGPT-only capabilities; the other side is n/a by design)."""
    from .bench import GODGPT_ONLY
    g = {r["id"]: r for r in godgpt.get("results", [])}
    c = {r["id"]: r for r in claude.get("results", [])}
    all_ids = [t.id for t in SUITE if t.id in g or t.id in c]
    shared = [i for i in all_ids if i not in GODGPT_ONLY and i != "memory-loop"]
    moat = [i for i in all_ids if i in GODGPT_ONLY or i == "memory-loop"]
    w = max([len(i) for i in all_ids] + [10])
    lines = ["SHARED TASKS (identical for both harnesses — the parity table)"]
    lines.append(f"{'task':<{w}}  {'godgpt':^17}  {'claude code':^17}")
    lines.append(f"{'':<{w}}  {'pass  sec  tok':<17}  {'pass  sec  tok  $':<17}")

    def cell(r, money=False):
        if r is None:
            return "-".center(17 if not money else 22)
        p = {True: "PASS", False: "FAIL", None: "n/a"}[r["passed"]]
        s = f"{p} {r['seconds']:>6.1f} {r['prompt_tokens'] + r['completion_tokens']:>7}"
        if money:
            s += f" {r.get('cost_usd', 0):>7.3f}"
        return s

    def _gp(ids):
        rs = [g[i] for i in ids if i in g]
        return (sum(1 for r in rs if r["passed"]), len(rs),
                round(sum(r["seconds"] for r in rs), 1))

    def _cp(ids):
        rs = [c[i] for i in ids if i in c and c[i]["passed"] is not None]
        return (sum(1 for r in rs if r["passed"]), len(rs),
                round(sum(r["seconds"] for r in rs), 1))

    for i in shared:
        lines.append(f"{i:<{w}}  {cell(g.get(i))}  {cell(c.get(i), True)}")
    gs, gt, gsec = _gp(shared)
    cs, ct, csec = _cp(shared)
    lines.append(f"{'SHARED TOTAL':<{w}}  {gs}/{gt} {gsec:>8.0f}s   "
                 f"{cs}/{ct} {csec:>7.0f}s ${sum(c[i].get('cost_usd', 0) for i in shared if i in c):.3f}")
    lines.append("")
    lines.append("MOAT TASKS (GodGPT-only capabilities — n/a on the other side, "
                 "never counted in the parity totals)")
    for i in moat:
        cr = c.get(i)
        note = str(cr.get("error", ""))[:40] if cr else ""
        lines.append(f"{i:<{w}}  {cell(g.get(i))}  n/a  {note}")
    lines.append("")
    lines.append(f"TOTAL   godgpt: {godgpt.get('passed')}/{godgpt.get('total')} "
                 f"in {godgpt.get('seconds')}s, {godgpt.get('workers')} workers, "
                 f"depth {godgpt.get('max_depth')}, model {godgpt.get('model')}")
    lines.append(f"        claude: {claude.get('passed')}/{claude.get('total')} "
                 f"in {claude.get('seconds')}s, {claude.get('workers')} subagents, "
                 f"cost ${claude.get('cost_usd', 0):.3f}")
    return "\n".join(lines)
