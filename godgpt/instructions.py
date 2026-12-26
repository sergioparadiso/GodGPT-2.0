"""User-authored instruction files (the CLAUDE.md feature, à la Claude Code).

Three kinds of file are picked up, broadest scope first so the most specific
instructions land last in the prompt:

  1. ~/.godgpt/CLAUDE.md                     — user-level, applies everywhere
  2. <root>/CLAUDE.md, <root>/.claude/CLAUDE.md, <root>/CLAUDE.local.md
     and every ancestor directory up to the drive root — project-level.
     AGENTS.md is read at a level only when none of the three exist there.

Inside any of them, `@relative/path.md` imports another file inline: resolved
against the *containing file's* directory, refused if it escapes that subtree,
max 4 hops deep, each file expanded once per load (cycle guard).

The rendered block goes into the system prompt (prompt.build_system). It is
cached per root: every call re-runs a cheap existence+mtime scan and only
re-reads / re-renders when something actually changed. Thread-safe.
"""
from __future__ import annotations

import re
import threading
from pathlib import Path

_MAX_CHARS = 24000            # budget for the whole rendered block
_MAX_HOPS = 4                 # @import recursion depth
_NAMES = ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md")
_FALLBACK = "AGENTS.md"

_HEADER = ("Project instructions — written by the user for this repo; follow "
           "them unless they conflict with higher-priority rules:")

# @path/to/file.md — the lookbehind keeps emails, URLs and word@file out of it
_IMPORT_RE = re.compile(r"(?<![\w/])@([\w./\-]+\.[A-Za-z0-9]{1,8})")
# code is never an import: fenced blocks (three backticks, an unclosed fence
# runs to the end), then single-line inline code spans
_DOC_EXTS = (".md", ".markdown", ".mdx", ".txt", ".rst")
_CODE_RE = re.compile(r"`{3}.*?(?:`{3}|\Z)|`[^`\n]+`", re.S)

_LOCK = threading.Lock()
_CACHE: dict[str, tuple[tuple, str]] = {}


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------

def _inside(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except Exception:
        return False


def _scan(root) -> list[Path]:
    """Existence-only walk: return the instruction files in load order
    (user-level first, then farthest ancestor first, root last)."""
    found: list[Path] = []
    try:
        home = Path.home() / ".godgpt" / "CLAUDE.md"
        if home.is_file():
            found.append(home)
    except Exception:
        pass

    try:
        cur = Path(root).resolve()
    except Exception:
        cur = Path(root)

    levels: list[list[Path]] = []
    for _ in range(64):                       # hard cap on walk depth
        group: list[Path] = []
        for rel in _NAMES:
            p = cur / rel
            if p.is_file():
                group.append(p)
        if not group:
            p = cur / _FALLBACK
            if p.is_file():
                group.append(p)
        if group:
            levels.append(group)
        parent = cur.parent
        if parent == cur or len(str(parent)) >= len(str(cur)):
            break
        cur = parent

    for group in reversed(levels):            # farthest ancestor first
        found.extend(group)

    out, seen = [], set()
    for p in found:
        try:
            key = str(p.resolve())
        except Exception:
            key = str(p)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------

def _label(p: Path, root: Path) -> str:
    for base, pre in ((root, ""), (Path.home(), "~")):
        try:
            r = p.relative_to(base)
        except Exception:
            continue
        s = str(r).replace("\\", "/")
        return (pre + "/" + s) if pre else s
    return str(p).replace("\\", "/")


def _sig(p) -> tuple:
    """Cache stamp of a file. The size is in it because two writes within one
    clock tick (~16 ms on Windows) leave the same mtime."""
    st = Path(p).stat()
    return st.st_mtime_ns, st.st_size


def _expand_imports(text: str, path: Path, seen: set, hops: int, imports: list | None = None) -> str:
    base = path.parent
    try:
        base = base.resolve()
    except Exception:
        pass

    # @pytest.fixture / @app.route inside inline code or a fenced block must
    # reach the model verbatim, never be treated as an import
    code_spans = [(c.start(), c.end()) for c in _CODE_RE.finditer(text)]

    def repl(m):
        raw = m.group(1)
        if any(s <= m.start() < e for s, e in code_spans):
            return m.group(0)
        try:
            rp = (base / raw).resolve()
        except Exception:
            return m.group(0)
        if not _inside(rp, base):
            return f"[import blocked: {raw}]"
        if rp in seen:
            return f"[import already included: {raw}]"
        if hops > _MAX_HOPS:
            return f"[import depth limit: {raw}]"
        # record for the cache stamp BEFORE reading: an edit to an imported
        # file must invalidate the render (a missing file is recorded as None
        # so creating it later invalidates too)
        if imports is not None:
            try:
                imports.append((str(rp), _sig(rp)))
            except OSError:
                imports.append((str(rp), None))
        if not rp.is_file():
            # a path-looking or doc-file target (@notes/gone.md, @README.md)
            # is a broken import worth flagging; anything else is most likely
            # a decorator (@app.route, @pytest.fixture) or prose: leave it be
            if "/" in raw or raw.lower().endswith(_DOC_EXTS):
                return f"[missing import: {raw}]"
            return m.group(0)
        try:
            sub = rp.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return f"[missing import: {raw}]"
        seen.add(rp)
        return _expand_imports(sub, rp, seen, hops + 1, imports)

    return _IMPORT_RE.sub(repl, text)


def _render(root, files: list[Path], max_chars: int, imports: list | None = None) -> str:
    root = Path(root)
    sections: list[str] = []
    seen: set = set()
    if imports is None:
        imports = []
    for p in files:
        try:
            # add the RESOLVED PATH (not str): _expand_imports checks
            # `rp in seen` with Path objects — a str here meant top-level
            # files were never recognized and got injected twice via @import
            seen.add(p.resolve())
        except Exception:
            pass
        try:
            body = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        body = _expand_imports(body, p, seen, 1, imports).strip()
        if not body:
            continue
        sections.append(f"== {_label(p, root)} ==\n{body}")

    budget = max_chars - len(_HEADER) - 1
    parts, used, dropped = [], 0, 0
    for i, sec in enumerate(sections):
        cost = len(sec) + (1 if parts else 0)
        if used + cost <= budget:
            parts.append(sec)
            used += cost
            continue
        extra = len(sections) - i - 1
        note = (f"\n[... truncated at {max_chars} chars"
                + (f"; {extra} more file(s) omitted" if extra else "") + " ...]")
        room = budget - used - (1 if parts else 0) - len(note)
        if room > 120:
            parts.append(sec[:room] + note)
        elif extra and used + (1 if parts else 0) + len(note) <= budget:
            parts.append(note.strip())
        break

    if not parts:
        return ""
    return _HEADER + "\n" + "\n".join(parts)


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------

def load_instructions(root, max_chars: int = _MAX_CHARS) -> str:
    """Render the instruction block for one project root ('' when none found)."""
    key = str(root)
    files = _scan(root)
    try:
        stamp = tuple((str(p), _sig(p)) for p in files)
    except Exception:
        stamp = tuple(str(p) for p in files)
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None and hit[0] == stamp and _imports_fresh(hit[2]):
            return hit[1]
    imports: list = []
    block = _render(root, files, max_chars, imports) if files else ""
    with _LOCK:
        _CACHE[key] = (stamp, block, tuple(imports))
    return block


def _imports_fresh(imports: tuple) -> bool:
    """A cache hit is only valid while every @imported file still has the
    stamp it had at render time (None = it did not exist then)."""
    for path, sig in imports:
        try:
            if _sig(path) != sig:
                return False
        except OSError:
            if sig is not None:
                return False
    return True


def invalidate(root=None) -> None:
    """Drop the cache for one root (or all of it)."""
    with _LOCK:
        if root is None:
            _CACHE.clear()
        else:
            _CACHE.pop(str(root), None)
