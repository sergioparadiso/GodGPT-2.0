"""todo: the agent's visible step plan, kept on ctx.todo (list of dicts)."""
from __future__ import annotations

from . import Tool

_DONE = {"done", "completed", "complete", "finished"}
_DOING = {"doing", "in_progress", "in-progress", "active", "wip"}
_MARK = {"done": "[x]", "doing": "[>]", "pending": "[ ]"}


def _norm_status(s) -> str:
    s = str(s or "").strip().lower().replace(" ", "_")
    if s in _DONE:
        return "done"
    if s in _DOING:
        return "doing"
    return "pending"


def _todo(args, ctx):
    items = args.get("items")
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list) or not items:
        return "ERROR: items must be a list like [{\"content\": \"step\", \"status\": \"doing\"}, ...]"
    incoming = []
    for it in items:
        if isinstance(it, str):
            it = {"content": it}
        if not isinstance(it, dict):
            continue
        content = str(it.get("content", "")).strip()
        if not content:
            continue
        incoming.append({"content": content, "status": _norm_status(it.get("status"))})
    if not incoming:
        return "ERROR: no usable items — every item needs a non-empty 'content'"

    if args.get("merge"):
        plan = [t for t in (getattr(ctx, "todo", None) or []) if isinstance(t, dict)]
        for new in incoming:
            for old in plan:
                if old.get("content") == new["content"]:
                    old["status"] = new["status"]
                    break
            else:
                plan.append(new)
    else:
        plan = incoming
    # enforce the tool's own invariant ("exactly one [>] doing"): a merge can
    # append a second doing while an older one is still open — the LAST one
    # wins, the earlier ones fall back to pending (models do not re-read the
    # whole plan before updating one step)
    if sum(1 for t in plan if t.get("status") == "doing") > 1:
        last_doing = max(i for i, t in enumerate(plan) if t.get("status") == "doing")
        for i, t in enumerate(plan):
            if i != last_doing and t.get("status") == "doing":
                t["status"] = "pending"
    ctx.todo = plan

    lines = [f"{i}. {_MARK.get(t.get('status'), '[ ]')} {t.get('content', '')}"
             for i, t in enumerate(plan, 1)]
    return "todo updated:\n" + "\n".join(lines)


TOOLS = [
    Tool("todo", "Post or update the step plan for a multi-step job. Exactly one item may be [>] doing. "
                 "Call again whenever statuses change.",
         {"type": "object", "properties": {
             "items": {"type": "array", "items": {"type": "object", "properties": {
                 "content": {"type": "string", "description": "the step, one short sentence"},
                 "status": {"type": "string", "enum": ["pending", "doing", "done"],
                            "description": "default pending"}},
                 "required": ["content"]},
                 "description": "the whole plan (merge=false) or the steps that changed (merge=true)"},
             "merge": {"type": "boolean",
                       "description": "true: update steps by exact content and append new ones; "
                                      "false (default): replace the whole plan"}},
          "required": ["items"]}, _todo, "read"),
]
