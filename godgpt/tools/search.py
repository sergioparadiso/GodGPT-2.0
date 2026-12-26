"""Search tools: filename globbing and regex text search, read-only.

Both tools skip the usual noise directories (files.SKIP_DIRS) and report paths
relative to the project root so the model can feed them straight back into
read_file / edit_file.
"""
from __future__ import annotations

import re
from pathlib import Path

from . import Tool
from .files import SKIP_DIRS, resolve

_MAX_FILE_BYTES = 4_000_000   # search_text skips files bigger than this
_SCAN_CAP = 4000              # files examined before search_text gives up
_LINE_LEN = 200               # matched lines are truncated to this
_WALK_CAP = 20000             # glob_files stops walking after this many real entries
_WALK_HARD = 400_000          # ... or this many including node_modules & co
_BRACE_CAP = 64               # most patterns one {a,b} glob may expand to
_MATCH_PREFIX = 4000          # a regex is only tried on line[:_MATCH_PREFIX]


def _rel(ctx, p) -> str:
    try:
        return p.relative_to(ctx.root).as_posix()
    except ValueError:
        return p.as_posix()


def _skipped(base, p) -> bool:
    """True when a SKIP_DIRS directory sits above p (or p is such a dir itself).
    Judged against the search base, so an explicit path="data" still searches
    inside it; automatic walking never does."""
    try:
        parts = p.relative_to(base).parts
    except ValueError:
        return False
    if not parts:
        return False
    if any(part in SKIP_DIRS for part in parts[:-1]):
        return True                 # no stat: most of a big walk ends here
    if parts[-1] not in SKIP_DIRS:
        return False
    try:
        is_dir = p.is_dir()
    except OSError:
        is_dir = False
    return is_dir


def _literal(pattern: str) -> bool:
    """True when the regex is plain text (escaped punctuation included): it
    cannot backtrack, so it is safe to run over a whole minified line."""
    return not re.search(r"[\\.^$*+?{}\[\]|()]", re.sub(r"\\[^A-Za-z0-9\s]", "", pattern))


def _excerpt(line: str, at: int) -> str:
    """The matched line, cut to _LINE_LEN around the match."""
    if at < _LINE_LEN - 40:
        return line.strip()[:_LINE_LEN]
    a = max(0, at - 60)
    return "…" + line[a:a + _LINE_LEN].strip()


def _bad_pattern(pattern: str) -> str:
    """Glob patterns are relative to the search base: an absolute pattern or a
    '..' part would let the walk escape the project root."""
    parts = re.split(r"[\\/]+", pattern)
    if pattern.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", pattern):
        return f"ERROR: absolute glob pattern '{pattern}' refused (patterns are relative to path)"
    if ".." in parts:
        return f"ERROR: glob pattern '{pattern}' contains '..' (would leave the project root)"
    return ""


def _split_brace(pattern: str):
    """Alternatives of the first balanced {a,b} group spliced into the pattern,
    or None when there is none ('{x}' without a comma stays literal)."""
    for start, ch in enumerate(pattern):
        if ch != "{":
            continue
        depth, cuts = 0, [start]
        for i in range(start, len(pattern)):
            c = pattern[i]
            if c == "{":
                depth += 1
            elif c == "," and depth == 1:
                cuts.append(i)
            elif c == "}":
                depth -= 1
                if depth == 0:
                    if len(cuts) == 1:
                        break
                    cuts.append(i)
                    return [pattern[:start] + pattern[a + 1:b] + pattern[i + 1:]
                            for a, b in zip(cuts, cuts[1:])]
    return None


def _expand(pattern: str) -> list[str]:
    """Shell-style brace expansion: pathlib has none, so '*.{ts,html}' would
    silently match nothing. Raises ValueError past _BRACE_CAP patterns."""
    out: list[str] = []
    queue = [pattern]
    while queue:
        p = queue.pop(0)
        alts = _split_brace(p)
        if alts is not None:
            queue = alts + queue
        elif p and p not in out:
            out.append(p)
        if len(out) + len(queue) > _BRACE_CAP:
            raise ValueError(f"glob pattern '{pattern}' expands to more than {_BRACE_CAP} patterns")
    return out or [pattern]


def _walk(walker, patterns):
    """Chain walker(pattern) over the patterns, each path once."""
    if len(patterns) == 1:
        yield from walker(patterns[0])
        return
    seen = set()
    for pat in patterns:
        for p in walker(pat):
            if p not in seen:
                seen.add(p)
                yield p


def _inside(root, p) -> bool:
    """True when p's REAL location (symlinks followed) is under the root."""
    try:
        return p.resolve().is_relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return False


def _glob(args, ctx):
    path = str(args.get("path") or ".")
    pattern = str(args.get("pattern") or "**/*")
    try:
        patterns = _expand(pattern)
    except ValueError as e:
        return f"ERROR: {e}"
    bad = next(filter(None, map(_bad_pattern, patterns)), "")
    if bad:
        return bad
    root = Path(ctx.root).resolve()
    try:
        limit = min(max(1, int(args.get("limit") or 300)), 300)
    except (TypeError, ValueError):
        limit = 300
    try:
        base = resolve(ctx, path)
        if not base.exists():
            return f"ERROR: path not found: {path}"
        if base.is_file():
            return _rel(ctx, base)
        found, real, capped = [], 0, False
        # cap the walk: a huge tree would otherwise fully materialize (and sort)
        # before we ever return; _WALK_CAP entries is plenty for a tool whose
        # output limit is 300 anyway. Noise directories don't count towards it —
        # node_modules alone could use the cap up and hide the project's files.
        for n, p in enumerate(_walk(base.glob, patterns), 1):
            if n > _WALK_HARD:
                capped = True
                break
            try:
                if _skipped(base, p):
                    continue
                real += 1
                if real > _WALK_CAP:
                    capped = True
                    break
                if not _inside(root, p):
                    continue
                found.append(_rel(ctx, p) + ("/" if p.is_dir() else ""))
            except OSError:
                continue
    except Exception as e:  # outside root, bad glob, FS weirdness — always ERROR text
        return f"ERROR: {e}"
    found = sorted(found)
    note = ("(walk capped: the tree is too big, some files were never looked at; "
            "narrow the pattern or path)")
    if not found:
        return f"0 matches for pattern '{pattern}' under {path}" + (f"\n{note}" if capped else "")
    lines = found[:limit]
    if len(found) > limit:
        lines.append(f"... capped at {limit} (narrow the pattern)")
    if capped:
        lines.append(note)
    return "\n".join(lines)


def _search(args, ctx):
    pattern = str(args.get("pattern", "")).strip()
    if not pattern:
        return "ERROR: 'pattern' is required (a regular expression)"
    path = str(args.get("path") or ".")
    glob = str(args.get("glob") or "**/*")
    try:
        patterns = _expand(glob)
    except ValueError as e:
        return f"ERROR: {e}"
    bad = next(filter(None, map(_bad_pattern, patterns)), "")
    if bad:
        return bad
    root = Path(ctx.root).resolve()
    flags = re.M | (re.I if args.get("ignore_case", True) else 0)
    try:
        rx = re.compile(pattern, flags)
    except re.error as e:
        return f"ERROR: bad regex: {e}"
    try:
        max_hits = min(max(1, int(args.get("max_hits") or 60)), 60)
    except (TypeError, ValueError):
        max_hits = 60
    try:
        base = resolve(ctx, path)
    except ValueError as e:
        return f"ERROR: {e}"
    if base.is_file():
        walk = iter([base])
    elif base.is_dir():
        walk = _walk(base.rglob, patterns)
    else:
        return f"ERROR: path not found: {path}"

    hits: list[str] = []
    scanned = 0
    literal = _literal(pattern)
    cut = 0                         # long lines whose tail the regex never saw
    capped_hits = capped_scan = False
    try:
        for p in walk:
            try:
                if (not p.is_file() or _skipped(base, p) or not _inside(root, p)
                        or p.stat().st_size > _MAX_FILE_BYTES):
                    continue
            except OSError:
                continue
            scanned += 1
            if scanned > _SCAN_CAP:
                capped_scan = True
                break
            try:
                raw = p.open("rb").read(_MAX_FILE_BYTES)
            except OSError:
                continue
            if b"\x00" in raw[:4096]:
                continue
            text = raw.decode("utf-8", "replace")
            rel = _rel(ctx, p)
            per_file = 0
            for i, line in enumerate(text.splitlines(), 1):
                # a regex gets a bounded prefix only: a nested-quantifier pattern
                # on a megabyte minified line would otherwise backtrack
                # catastrophically and pin the thread. Plain text cannot, so it
                # is looked up in the whole line.
                m = rx.search(line if literal else line[:_MATCH_PREFIX])
                if not m:
                    cut += not literal and len(line) > _MATCH_PREFIX
                    continue
                hits.append(f"{rel}:{i}: {_excerpt(line, m.start())}")
                per_file += 1
                if per_file >= 5 or len(hits) >= max_hits:
                    break
            if len(hits) >= max_hits:
                capped_hits = True
                break
    except Exception:  # bad glob or FS weirdness mid-walk: return what we have
        pass
    long_note = (f"({cut} line(s) over {_MATCH_PREFIX} chars were only searched at their "
                 "start; use a plain-text pattern to search them whole)") if cut else ""
    if not hits:
        return (f"0 matches for {pattern} under {path} ({scanned} files searched) — "
                f"try ignore_case, a shorter pattern, or a different glob"
                + (f"\n(scan capped at {_SCAN_CAP} files; narrow path/glob)" if capped_scan else "")
                + (f"\n{long_note}" if long_note else ""))
    out = hits
    if capped_hits:
        out.append(f"... capped at {max_hits} hits (narrow the pattern or path)")
    if capped_scan:
        out.append(f"(scan capped at {_SCAN_CAP} files; narrow path/glob)")
    if long_note:
        out.append(long_note)
    return "\n".join(out)


_GLOB_PARAMS = {"type": "object", "properties": {
    "path": {"type": "string", "description": "directory to search, default project root"},
    "pattern": {"type": "string", "description": "glob pattern, e.g. '**/*.py' or '**/*.{ts,html}' (default '**/*')"},
    "limit": {"type": "integer", "description": "max paths returned (default and max 300)"}},
  "required": []}

_SEARCH_PARAMS = {"type": "object", "properties": {
    "pattern": {"type": "string", "description": "regular expression to find"},
    "path": {"type": "string", "description": "file or directory to search, default project root"},
    "glob": {"type": "string", "description": "only files matching this glob, e.g. '*.py' or '*.{ts,html}' (default all)"},
    "ignore_case": {"type": "boolean", "description": "default true"},
    "max_hits": {"type": "integer", "description": "total hits to return (default and max 60)"}},
  "required": ["pattern"]}

_GLOB_DESC = ("Find files by glob pattern (default '**/*' = everything, recursively). "
              "Returns root-relative paths, dirs end with '/'. Skips .git/node_modules/venv/dist noise. "
              "Use this to see what exists before reading.")
_SEARCH_DESC = ("Search file contents with a regular expression (multiline, ignore_case by default). "
                "Returns 'path:line: text', up to 5 hits per file. The way to find code — do not grep via run_command.")

TOOLS = [
    Tool("glob_files", _GLOB_DESC, _GLOB_PARAMS, _glob, "read"),
    Tool("search_text", _SEARCH_DESC, _SEARCH_PARAMS, _search, "read"),
    # Aliases under the grep_* names other agent harnesses use — models trained
    # on those toolsets call them by name; same behaviour, same args.
    Tool("grep_files", _GLOB_DESC, _GLOB_PARAMS, _glob, "read"),
    Tool("grep_code", _SEARCH_DESC, _SEARCH_PARAMS, _search, "read"),
]
