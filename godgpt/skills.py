"""Skills: step-by-step recipes as files, loaded on demand.

Claude Code's idea, kept small. A skill is a folder with a SKILL.md:

    .godgpt/skills/screenshot-webview/SKILL.md
    user-level: ~/.godgpt/skills/<name>/SKILL.md

with optional frontmatter:

    ---
    description: how to screenshot the webview end to end
    ---
    1. start the mock server …

Progressive disclosure: only name + description go into the system prompt (the
index); the body is loaded only when the agent calls the `skill` tool — so a
library of long recipes costs almost no tokens. Cached by (path, mtime) scan.
"""
from __future__ import annotations

import threading
from pathlib import Path

_INDEX_CHARS = 900        # budget for the always-injected index
_LOCK = threading.Lock()
_cache: dict[str, tuple[tuple, list]] = {}


def _parse(text: str, fallback_name: str) -> tuple[str, str]:
    """(description, body) — frontmatter 'description:' if present, else the
    first non-heading line."""
    body = text.strip()
    desc = ""
    if body.startswith("---"):
        end = body.find("\n---", 3)
        if end != -1:
            fm = body[3:end]
            nl = body.find("\n", end + 1)
            body = body[nl + 1:].strip() if nl != -1 else ""
            for line in fm.splitlines():
                k, _, v = line.partition(":")
                if k.strip().lower() == "description" and v.strip():
                    desc = v.strip()
                    break
    if not desc:
        for line in body.splitlines():
            t = line.strip().lstrip("#").strip()
            if t:
                desc = t[:120]
                break
    return desc or fallback_name, body


def _dirs(root) -> list[Path]:
    out = [Path.home() / ".godgpt" / "skills"]
    out.append(Path(root) / ".godgpt" / "skills")
    return [d for d in out if d.is_dir()]


def scan(root) -> list[dict]:
    """[{name, description, path}] — cached; the key is every SKILL.md mtime."""
    key = str(root)
    files = []
    for d in _dirs(root):
        try:
            files.extend(sorted(d.glob("*/SKILL.md")))
        except OSError:
            pass
    try:
        stamp = tuple((str(f), f.stat().st_mtime_ns) for f in files)
    except OSError:
        stamp = tuple(str(f) for f in files)
    with _LOCK:
        hit = _cache.get(key)
        if hit and hit[0] == stamp:
            return hit[1]
    # user dir is scanned first, so "last occurrence wins" = project overrides user
    dedup: dict[str, dict] = {}
    for f in files:
        name = f.parent.name
        try:
            desc, _ = _parse(f.read_text(encoding="utf-8", errors="replace"), name)
        except OSError:
            continue
        dedup[name] = {"name": name, "description": desc, "path": str(f)}
    out = list(dedup.values())
    with _LOCK:
        _cache[key] = (stamp, out)
    return out


def load(root, name: str) -> str:
    """Full skill body (frontmatter stripped), or an error listing what exists."""
    name = str(name or "").strip().strip("/").lower()
    for s in scan(root):
        if s["name"].lower() == name:
            try:
                _, body = _parse(
                    Path(s["path"]).read_text(encoding="utf-8", errors="replace"),
                    s["name"])
                return body
            except OSError as e:
                return f"ERROR: cannot read skill {name}: {e}"
    names = ", ".join(s["name"] for s in scan(root)) or "(none)"
    return f"ERROR: no skill named {name!r}. Available: {names}"


def index_block(root) -> str:
    """The always-injected index: names + descriptions only, capped."""
    skills = scan(root)
    if not skills:
        return ""
    lines = ["Skills — step-by-step recipes on disk; read one with the skill "
             "tool before re-deriving a procedure:"]
    used = 0
    for s in skills:
        row = f"- {s['name']}: {s['description']}"
        if used + len(row) > _INDEX_CHARS:
            lines.append(f"- … {len(skills)} total, see the skill tool")
            break
        lines.append(row)
        used += len(row)
    return "\n".join(lines)
