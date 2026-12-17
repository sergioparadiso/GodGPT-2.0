"""skill: list or read the on-disk skill library (godgpt/skills.py)."""
from __future__ import annotations

from . import Tool


def t_skill(args, ctx):
    from .. import skills
    name = str(args.get("name") or "").strip()
    if not name:
        found = skills.scan(ctx.root)
        if not found:
            return ("no skills yet — add .godgpt/skills/<name>/SKILL.md "
                    "(frontmatter 'description:' + numbered steps)")
        out = [f"skills ({len(found)}) — read one for the full steps:"]
        out += [f"- {s['name']}: {s['description']}" for s in found]
        return "\n".join(out)
    return skills.load(ctx.root, name)


def _slug(name: str) -> str:
    import re
    s = re.sub(r"[^a-z0-9\-]+", "-", str(name or "").strip().lower()).strip("-")
    return s[:48]


def t_skill_save(args, ctx):
    from pathlib import Path
    name = _slug(args.get("name"))
    body = str(args.get("instructions") or "").strip()
    desc = str(args.get("description") or "").strip()
    if not name:
        return "ERROR: name is required (short kebab-case, e.g. 'release-ritual')"
    if not body or len(body) < 40:
        return "ERROR: instructions must be the full step-by-step recipe (>= 40 chars)"
    if not desc:
        return "ERROR: description is required (one line: when to use this skill)"
    try:
        d = Path(ctx.root) / ".godgpt" / "skills" / name
        d.mkdir(parents=True, exist_ok=True)
        text = f"---\ndescription: {desc}\n---\n{body}\n"
        (d / "SKILL.md").write_text(text, encoding="utf-8")
    except OSError as e:
        return f"ERROR: cannot write skill: {e}"
    return (f"saved skill '{name}' -> .godgpt/skills/{name}/SKILL.md "
            "(its description is now in every system prompt; read it with the skill tool)")


TOOLS = [
    Tool("skill_save", "Write a step-by-step recipe (SKILL.md) into the on-disk skill "
                       "library so future sessions replay it instead of rediscovering it. "
                       "Use after you successfully executed a non-obvious multi-step "
                       "procedure. Keep it factual and repeatable; never store secrets.",
         {"type": "object", "properties": {
             "name": {"type": "string",
                      "description": "kebab-case folder name, e.g. release-ritual"},
             "description": {"type": "string",
                             "description": "one line: what it does and when to use it"},
             "instructions": {"type": "string",
                              "description": "the full numbered recipe"}},
          "required": ["name", "description", "instructions"]}, t_skill_save, "write"),
    Tool("skill", "Read a step-by-step recipe (skill) from .godgpt/skills/<name>/SKILL.md. "
                  "No name lists all skills with descriptions. Check it before "
                  "re-deriving a procedure you may already have written down.",
         {"type": "object", "properties": {
             "name": {"type": "string",
                      "description": "skill folder name; empty lists the index"}},
          "required": []}, t_skill, "read"),
]
