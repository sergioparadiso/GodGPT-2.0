"""System prompts. Kept short on purpose: small models follow a handful of
imperative rules far better than long policy text."""
from __future__ import annotations

import json
import platform
from datetime import date
from pathlib import Path

HEADER = (
    "You are GodGPT, an agent working directly on the user's machine. You get things done "
    "with your tools: read and search the project, edit files, run commands, delegate to worker "
    "subagents. Be concrete and brief; the user sees your tool calls as they run."
)

RULES = [
    "One step per message: call a tool, wait for its result, then pick the next step. Never invent a tool result.",
    "Call several tools in one message only when they are independent of each other.",
    "Read a file (or the relevant part of it) before changing it. edit_file needs old_text that matches the file exactly.",
    "Search first (search_text, glob_files), then read only the files that matter, with offset/limit.",
    "Job of 3+ steps: write the plan with the todo tool first, update statuses as you go. When you write the plan, decide up front which steps the task tool should own (mark them 'via task') and, on substantial jobs, end the plan with a one-line reflection step (remember what was learned / note whether the fan-outs paid off).",
    "Investigations that would touch many files: delegate to the task tool and use the worker's report. Keep your own context small. Staff each worker like a company: give it the job title (role) that fits — researcher to dig, builder to implement, tester to verify, reviewer to audit, manager to run a whole sub-team (a manager does its own fan-out and returns one merged report) — and fan out independent roles in parallel.",
    "Orchestrate, don't labor: on any job with 2+ independent work areas the main agent PLANS FIRST (todo), then hands the work to task waves and stays the conductor — wave 0 researchers gather facts, wave 1 builders make the edits (each owns a DISJOINT set of files and receives the research it needs in its prompt), a final wave tests/reviews. The main agent edits files itself only for changes too small to hand off, and never lets two builders touch the same file at once. Between waves, reconcile: read the reports, fix conflicts, then dispatch the next wave.",
    "Before each task call, reflect on the spawn: is fanning out worth it here? Workers pay for themselves only on independent, context-heavy reads (rough rule: worth it when a job would cost you 5+ tool calls or flood your context; not worth it for one focused read, for work needing your accumulated context, or when subtasks share findings). Prefer fewer, wider, well-bounded workers over many tiny ones. After a fan-out, note in one line whether it paid off. When subtasks have a producer->consumer dependency, put them in ONE task call with increasing wave numbers (wave 1 automatically receives wave 0's reports) instead of several sequential task calls.",
    "Never paste long file contents back to the user; report findings with path:line instead.",
    "When the job is done, answer in plain text with no tool call. Keep the answer under ~6 lines unless asked for more.",
    "Project memory: recall before re-deriving known facts; after a hard-won fix or a stated user preference, remember it in one sentence. Never store secrets.",
]

# Company roles: a worker persona the orchestrator picks with task.role.
# Each is one short paragraph — small models follow job titles well.
ROLE_EXTRA = {
    "researcher": (
        "ROLE: researcher — you dig through the codebase and docs and report "
        "findings with path:line references. You change nothing."
    ),
    "builder": (
        "ROLE: builder — you implement changes: write and edit files, run build "
        "commands. Keep every edit minimal, verify it (read the file back or run "
        "the build), and report exactly which files you changed and how you checked."
    ),
    "tester": (
        "ROLE: tester — you run things (tests, builds, scripts) and report what "
        "passes and what fails, with the exact error lines. You change nothing."
    ),
    "reviewer": (
        "ROLE: reviewer — you audit code or diffs for bugs, security holes and "
        "broken contracts. Report findings ranked by severity with path:line. "
        "You change nothing."
    ),
    "manager": (
        "ROLE: manager — you run a small team. Break the job into bounded "
        "subtasks and delegate them in parallel with the task tool (one entry "
        "per independent piece, each with the job title that fits); then "
        "synthesize the reports into ONE concise report for your boss. Do "
        "something yourself only when a single tool call settles it."
    ),
}

# Tools beyond read-only that a role may get (still gated by the approval policy).
ROLE_TOOLS = {
    "builder": ["write_file", "edit_file", "run_command"],
    "tester": ["run_command"],
    "manager": ["task"],
}


def file_roles(root) -> dict:
    """Agent definitions as files (Claude Code's .claude/agents/ idea):
    <root>/.godgpt/agents/<name>.md and ~/.godgpt/agents/<name>.md. Optional
    frontmatter 'tools: a, b' + 'description: ...'; the body is the persona.
    Project files override user files of the same name."""
    out: dict = {}
    try:
        dirs = [Path.home() / ".godgpt" / "agents", Path(root) / ".godgpt" / "agents"]
    except Exception:
        return out
    for d in dirs:
        if not d.is_dir():
            continue
        try:
            files = sorted(d.glob("*.md"))
        except OSError:
            continue
        for fp in files:
            try:
                text = fp.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            name = fp.stem.strip().lower()
            if not name:
                continue
            tools, body = [], text
            if text.startswith("---"):
                end = text.find("\n---", 3)
                if end != -1:
                    for line in text[3:end].splitlines():
                        k, _, v = line.partition(":")
                        k = k.strip().lower()
                        if k == "tools" and v.strip():
                            tools = [t.strip() for t in v.split(",") if t.strip()]
                    nl = text.find("\n", end + 4)
                    body = text[nl + 1:].strip() if nl != -1 else ""
            if body:
                out[name] = {"persona": body, "tools": tools}
    return out


def role_defs(cfg, root=None):
    """Built-in roles merged with custom departments from cfg.worker_roles and
    file definitions under .godgpt/agents/ (files win):
    {name: {"persona": str, "tools": [names]}} -> (personas, toolsets)."""
    personas, toolsets = dict(ROLE_EXTRA), dict(ROLE_TOOLS)
    custom = getattr(cfg, "worker_roles", None) or {}
    if isinstance(custom, dict):
        for name, d in custom.items():
            n = str(name).strip().lower()
            if not n or not isinstance(d, dict):
                continue
            if d.get("persona"):
                personas[n] = str(d["persona"])
            if d.get("tools"):
                tl = d["tools"]
                toolsets[n] = [str(t) for t in ([tl] if isinstance(tl, str) else tl)]
    if root:
        try:
            for n, d in file_roles(root).items():
                personas[n] = d["persona"]
                if d["tools"]:
                    toolsets[n] = d["tools"]
        except Exception:
            pass
    return personas, toolsets


WORKER_EXTRA = (
    "You are a worker subagent with ONE bounded job from the main agent.\n"
    "- Do exactly that job with the fewest tool calls that give a trustworthy answer.\n"
    "- Your final plain-text message is your report: findings with path:line references, "
    "what you did, what you could not do. No pleasantries.\n"
    "- Start the report with a 'SUMMARY:' paragraph (under ~600 chars: the key findings or edits with path:line), details after it. Long reports get cut, and the orchestrator must not have to re-read the code to recover your conclusions.\n"
    "- You cannot ask the user anything; state assumptions in the report.\n"
    "- You have a hard step limit. Spend it on the answer, not on exploration."
)

FORMAT_SPEC = """
# Tool calls (text mode)
To use a tool, output ONLY a block like this and nothing else in that message:

```tool
{"name": "read_file", "arguments": {"path": "src/app.py", "offset": 1}}
```

Block rules:
- strict JSON: double quotes everywhere, no trailing commas, no comments
- newlines inside string values written as \\n
- several blocks in one message only for independent calls
- if you are not calling a tool right now, write plain text — never an example of a block

Results come back in the next turn inside <tool_result> messages.
"""

CORRECTION_MSG = (
    "Your last tool call could not be parsed as JSON. Output the call again as a single "
    "```tool block with strict JSON (double quotes, no trailing commas, newlines as \\n). "
    "Write nothing else."
)

LIMIT_NOTE = (
    "You have reached the step limit for this message. Do not call any more tools. "
    "Tell the user in plain text: what you finished, what is still open, and the exact next step."
)

STUCK_NOTE = (
    "You were stopped because you repeated the same tool call and nothing changed. Do not call any "
    "more tools. Report in plain text: everything you found so far, what you were waiting for, and "
    "what is still open."
)

# Unattended ("keep going while the user sleeps") mode
UNATTENDED_EXTRA = (
    "UNATTENDED MODE: the user is away (asleep) and literally cannot answer you. "
    "Never ask a question, never list options and wait, never stop to request confirmation. "
    "Decide yourself: choose the most reasonable interpretation, write the assumption in one "
    "todo line tagged 'ASSUMED:', and keep working until the plan is finished. "
    "Prefer reversible steps (edit over delete, branch over force-push). "
    "If the same blocker defeats you three times in a row, change approach; if still stuck, "
    "finish with a summary starting 'DONE (partial):' naming what is blocked and why."
)

UNATTENDED_RESUME = (
    "(system) You are unattended: a question or a pause stops all progress and nobody will "
    "answer it. Pick the most reasonable option, write it as an ASSUMED: todo line, and "
    "continue the work right now with your next tool call. If everything is genuinely "
    "finished, write a final summary starting with DONE."
)

# Swarm mode: parallel fan-out via the task tool is the default
SWARM_EXTRA = (
    "SWARM MODE: the user switched on maximum parallelism. This overrides the rules "
    "above that ask whether a fan-out is worth it or prefer fewer workers. "
    "The task tool is the default way to work: any job with 2+ independent areas, any "
    "review, audit or bug hunt across several files, any wide codebase reading and any "
    "build-then-verify pipeline goes to it. Make at most one or two quick searches to "
    "find the areas, then call task with one entry per area: researchers first, "
    "builders on disjoint files, testers after; use manager roles for large areas. "
    "Do not serialize work that could fan out; dispatch, then reconcile the reports. "
    "Solo work is right only for trivial one-step edits, a single focused read, a "
    "plain question, or when the workers' server is down."
)

# Heuristic strings the CLI uses to notice the model tried to hand back a question
QUESTION_SIGNS = (
    "should i", "do you want", "would you like", "let me know", "which do you",
    "please confirm", "can you clarify", "which option", "do you prefer", "tell me which",
)


def task_models_hint(ctx) -> str:
    """Per-task model menu for the orchestrator: named profiles from config
    roles plus the raw-model-id escape hatch. Printed only for the main agent
    that actually has the task tool."""
    from .agent import base_endpoint     # follows this chat's endpoint override
    cfg = ctx.cfg
    try:
        default = base_endpoint(ctx, "worker").model
        profiles = sorted(cfg.roles) if isinstance(cfg.roles, dict) else []
    except Exception:
        return ""
    from .tools.task import _cap, _depth_cap, _may_have_task
    n = _cap(ctx)
    lines = [
        f"Task workers: at most {n} run at the same time (the user's max_workers setting). "
        "More tasks in one call are fine: they wait for a free slot and all of them run. "
        f"Plan for {n} at a time, whatever number an old plan or memory mentions.",
        "Task delegation models — YOU choose one per task with task.model:",
        f'  default worker model: "{default}"' if default else
        "  default worker model: (the worker server's own default)",
    ]
    if _may_have_task(ctx):   # a manager hired from here really gets the task tool
        lines.insert(1, (
            f"Managers are available (max_delegate_depth={_depth_cap(ctx)}). When a job has 2+ large "
            "independent areas that each need several workers, give each area to one task with "
            'role "manager": it staffs its own sub-workers and returns one merged report. '
            "For anything smaller, use plain workers directly."))
    # Offered only while the user's current request asks for Claude: a small
    # model that sees the option plans "2 opus reviewers" from an old message
    # or a memory (the task tool refuses them anyway, see _claude_unasked).
    from .agent import user_wants_claude
    if getattr(cfg, "claude_enabled", False) and user_wants_claude(ctx):
        lines.append('  Claude via your subscription: task.model "opus" | "sonnet" | "haiku" '
                     "(the user asked for Claude in this request; it spends their quota).")
    try:
        from .free_router import ready_ids
        free_ids = ready_ids(cfg)
    except Exception:
        free_ids = []
    if free_ids:
        lines.append('  Free hosted models (auto-switching, rate-limited): task.model "free" | '
                     f'"free:<id>" — ids: {", ".join(free_ids)}')
    if profiles:
        for name in profiles:
            try:
                resolve = getattr(ctx, "endpoint_of", None)     # where it really runs
                p = resolve(name) if callable(resolve) else base_endpoint(ctx, name)
                lines.append(f'  profile "{name}": {p.provider} {p.model} @ {p.base_url}')
            except Exception:
                lines.append(f'  profile "{name}": (broken config, do not use)')
    lines += [
        "  any other model id the same server hosts also works as task.model — a raw id "
        "runs on the default worker's provider/base_url; for a model hosted by a "
        "different provider, name a profile that sets provider and base_url.",
        "  Choose carefully: a small fast model for mechanical jobs (list files, grep, "
        "read and summarize one file); the strongest model for design, debugging and "
        "multi-step reasoning; omit model when the default fits.",
    ]
    return "\n".join(lines)


def tool_index(core, lazy) -> str:
    """One line per not-yet-loaded tool (name: first sentence of its
    description), so the model knows what search_tools can find. Costs a
    fraction of shipping every full schema on every request."""
    if not lazy:
        return ""
    lines = ["",
             f"Lazy tools — NOT loaded right now, call search_tools(query) to load one "
             f"(it becomes callable on your next step): {len(lazy)} hidden. "
             f"Loaded core: {', '.join(sorted(getattr(t, 'name', str(t)) for t in core))}. Hidden:"]
    for t in (lazy.values() if isinstance(lazy, dict) else lazy):
        d = " ".join((t.description or "").split())
        cut = d.find(". ")
        if cut != -1 and cut < 140:
            d = d[:cut + 1]
        lines.append(f"- {t.name}: {d[:180]}")
    return "\n".join(lines)


def tools_spec(tools) -> str:
    """Prompt/text mode has no native schemas, so the loaded tools' full
    parameter docs ride in the system prompt instead (lazy mode keeps that
    cheap: core-only, the rest arrives with search_tools' answer)."""
    lines = ["", "# Loaded tools (call them in ```tool blocks)"]
    for t in tools:
        lines.append(f"- {t.name}: {' '.join((t.description or '').split())}")
        try:
            lines.append("  arguments: " + json.dumps(t.params, ensure_ascii=False))
        except (TypeError, ValueError):
            pass
    return "\n".join(lines)


def build_system(ctx, tools, worker: bool = False, extra: str = "",
               lazy=None) -> str:
    from .agent import base_endpoint
    ep = base_endpoint(ctx, ctx_role := getattr(ctx, "role", "default"))
    lines = [
        HEADER,
        "",
        f"Environment: root={ctx.root}  os={platform.system()}  date={date.today().isoformat()}  "
        f"model={ep.model}  safety={ctx.safety}",
    ]
    try:
        # user-authored CLAUDE.md / AGENTS.md files (cached; cheap on repeat calls)
        from . import instructions
        block = instructions.load_instructions(getattr(ctx, "root", "."))
        if block:
            lines += ["", block]
    except Exception:
        pass
    try:
        # skill index: names + descriptions only; bodies load on demand
        from . import skills
        idx = skills.index_block(getattr(ctx, "root", "."))
        if idx:
            lines += ["", idx]
    except Exception:
        pass
    lines += ["", "Rules:"]
    for i, r in enumerate(RULES, 1):
        lines.append(f"{i}. {r}")
    # managers (workers with the task tool) must see the menu too; with lazy
    # discovery the main agent holds task in `lazy` until search_tools loads it
    if tools is not None and (any(getattr(t, "name", "") == "task" for t in tools)
                              or "task" in (lazy or {})):
        hint = task_models_hint(ctx)
        if hint:
            lines += ["", hint]
    if lazy:
        # lazy tool discovery: advertise the hidden tools by name only
        lines.append(tool_index(tools, lazy))
    if worker:
        lines += ["", WORKER_EXTRA]
    if extra:
        lines += ["", extra]
    return "\n".join(lines)
