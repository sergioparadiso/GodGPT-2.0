"""File tools: read, list, write, edit. All paths are relative to the project
root and confined to it."""
from __future__ import annotations

import difflib
import itertools
import json
import os
from pathlib import Path

from . import Tool

_BIG_FILE_BYTES = 20 * 1024 * 1024   # read_file streams a window above this instead of loading it

SKIP_DIRS = {".git", "node_modules", "dist", "build", "__pycache__", ".venv", "venv",
             ".next", "out", "target", ".idea", ".tox", ".mypy_cache", ".pytest_cache", "data"}


def resolve(ctx, p: str) -> Path:
    if not str(p).strip():
        raise ValueError("path is empty")
    path = (ctx.root / str(p)).resolve()
    if path != ctx.root and ctx.root not in path.parents:
        raise ValueError(f"'{p}' is outside the project root ({ctx.root}); run with --root to change it")
    return path


def _read_text(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return p.read_text(encoding="utf-8", errors="replace")


def _write_atomic(p: Path, data: bytes) -> None:
    """Encode/build fully BEFORE touching the target: write_text() truncates
    first, so a lone surrogate (UnicodeEncodeError) or a disk-full error used
    to leave the file EMPTY. tmp + os.replace never destroys the original."""
    tmp = p.with_name(p.name + f".godgpt-tmp{os.getpid()}")
    tmp.write_bytes(data)
    os.replace(tmp, p)


def _emit_diff(ctx, rel: str, before: str | None, after: str):
    """Best-effort: hand the UI a unified diff so approvals/history can show
    what actually changed. Never breaks the tool call."""
    cb = getattr(ctx.ui, "diff", None)
    if cb is None:
        return
    try:
        old = (before or "").splitlines(keepends=True)
        new = (after or "").splitlines(keepends=True)
        d = "".join(difflib.unified_diff(old, new, "a/" + rel, "b/" + rel, n=2))
        if d:
            cb(rel, d[:20000])
    except Exception:
        pass


def preview_diff(ctx, name: str, args: dict) -> str:
    """Pre-approval preview: the unified diff this edit_file/write_file call
    WOULD produce, computed from its args without touching the disk. Lets the
    approval card show a review instead of raw JSON (the human sees exactly
    what Allow permits). Returns '' for anything we can't preview (other
    tools, missing/unreadable anchor, path outside the jail). Never raises."""
    try:
        if not isinstance(args, dict):
            return ""
        rel = str(args.get("path") or "")
        if not rel:
            return ""
        # NOTE: a Path HAS a built-in .root (its drive) — getattr would grab
        # it. Accept a Ctx (has .root) or a bare Path root, in that order.
        root = Path(ctx.root if not isinstance(ctx, Path) else ctx)
        p = (root / rel).resolve()
        if p != root and root not in p.parents:
            return ""  # outside the project jail: the tool would refuse anyway
        before = _read_text(p) if p.is_file() else None
        if name == "write_file":
            if args.get("content") is None:
                return ""
            c = args.get("content")
            after = (json.dumps(c, indent=2, ensure_ascii=False)
                     if isinstance(c, (dict, list)) else str(c))
        elif name == "edit_file":
            if before is None:
                return ""
            old, new = str(args.get("old_text", "")), str(args.get("new_text", ""))
            if not old or before.count(old) == 0:
                return ""  # the tool would fail; nothing meaningful to preview
            after = (before.replace(old, new) if args.get("replace_all")
                     else before.replace(old, new, 1))
        else:
            return ""
        return "".join(difflib.unified_diff(
            (before or "").splitlines(keepends=True),
            after.splitlines(keepends=True),
            "a/" + rel, "b/" + rel, n=2))[:8000]
    except Exception:
        return ""



def _fmt_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n / 1:.0f} {unit}"
        n /= 1024
    return f"{n}?"


def _nearest(text: str, needle: str) -> str:
    """Help small models self-correct: show the closest-looking lines."""
    first = next((ln.strip() for ln in needle.splitlines() if ln.strip()), "")
    if not first:
        return ""
    lines = text.splitlines()
    near = difflib.get_close_matches(first, [ln.strip() for ln in lines], n=2, cutoff=0.6)
    if not near:
        return ""
    out = ["", "Closest lines in the file:"]
    for want in near:
        for i, ln in enumerate(lines, 1):
            if ln.strip() == want:
                out.append(f"{i:5d} | {ln}")
                break
    return "\n".join(out)


def t_read(args, ctx):
    p = resolve(ctx, args.get("path", ""))
    if not p.exists():
        return f"ERROR: file not found: {args.get('path')}"
    if not p.is_file():
        return f"ERROR: not a file: {args.get('path')} (use list_dir)"
    from ..media import kind_of
    k = kind_of(p)
    if k in ("image", "audio", "video"):
        return f"NOTE: {args.get('path')} is {k} media, not text. Use read_image to show it to a vision model."
    offset = max(1, int(args.get("offset") or 1))
    limit = min(max(1, int(args.get("limit") or 200)), 1000)
    size = p.stat().st_size
    if size > _BIG_FILE_BYTES:
        # never load a multi-GB file: stream just the requested window
        try:
            with p.open("r", encoding="utf-8", errors="replace", newline="") as f:
                win = list(itertools.islice(f, offset - 1, offset - 1 + limit + 1))
        except OSError as e:
            return f"ERROR: cannot read {args.get('path')}: {e}"
        more = len(win) > limit
        chunk = [ln.rstrip("\r\n") for ln in win[:limit]]
        if not chunk:
            return (f"ERROR: offset {offset} past end of file "
                    f"({args.get('path')} is {size / 1048576:.0f} MB, total lines unknown)")
        out = [f"{args.get('path')} — {size / 1048576:.0f} MB, total lines unknown (large file, "
               f"streamed), showing {offset}-{offset + len(chunk) - 1}:"]
        out += [f"{offset + i:5d} | {ln}" for i, ln in enumerate(chunk)]
        if more:
            out.append(f"... more lines (call again with offset={offset + len(chunk)})")
        return "\n".join(out)
    text = _read_text(p)
    lines = text.splitlines()
    total = len(lines)
    if offset > total and total:
        return f"ERROR: offset {offset} past end of file ({total} lines)"
    chunk = lines[offset - 1: offset - 1 + limit]
    shown = f"showing {offset}-{offset + len(chunk) - 1}" if chunk else "no lines in range"
    out = [f"{args.get('path')} — {total} lines, {shown}:"]
    out += [f"{offset + i:5d} | {ln}" for i, ln in enumerate(chunk)]
    end = offset - 1 + len(chunk)
    if end < total:
        out.append(f"... {total - end} more lines (call again with offset={end + 1})")
    return "\n".join(out)


def t_list(args, ctx):
    p = resolve(ctx, args.get("path") or ".")
    if not p.is_dir():
        return f"ERROR: not a directory: {args.get('path')}"
    depth = min(max(1, int(args.get("depth") or 1)), 3)
    entries, truncated = [], False

    def walk(d, pre, left):
        nonlocal truncated
        try:
            kids = sorted(d.iterdir(), key=lambda x: (x.is_file(), x.name.lower()))
        except OSError:
            return
        for k in [x for x in kids if x.is_dir()] + [x for x in kids if x.is_file()]:
            if len(entries) >= 300:
                truncated = True
                return
            if k.name in SKIP_DIRS or (k.name.startswith(".") and k.name not in (".gitignore", ".env.example")):
                continue
            if k.is_dir():
                # a symlinked dir could point outside the jail: only descend
                # when its real target is still inside the root
                try:
                    inside = k.resolve().is_relative_to(Path(ctx.root).resolve())
                except OSError:
                    inside = False
                if not inside:
                    entries.append(f"{pre}{k.name}/ (symlink, not followed)")
                    continue
                entries.append(f"{pre}{k.name}/")
                if left > 1:
                    walk(k, pre + "  ", left - 1)
            else:
                try:
                    sz = k.stat().st_size
                except OSError:
                    sz = 0
                entries.append(f"{pre}{k.name} ({_fmt_size(sz)})")

    walk(p, "", depth)
    head = (args.get("path") or ".") + ":"
    if not entries:
        return head + " (empty or all skipped)"
    r = head + "\n" + "\n".join(entries)
    if truncated:
        r += "\n... capped at 300 entries (descend with path=...)"
    return r


def _syntax_warn(msg, line) -> str:
    return f"\nWARNING: SYNTAX ERROR after this edit: {msg}" + (f" (line {line})" if line else "")


def _syntax_note(p: Path, text: str) -> str:
    """After a successful write: compile a .py (never imported or run), parse
    a .json, `node --check` a .js when node is on PATH (10 s, skipped when
    absent). A WARNING line for the tool result, else ''. Never blocks or
    reverts the write, never raises."""
    try:
        suf = p.suffix.lower()
        if suf in (".py", ".pyw"):
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                try:
                    compile(text, str(p), "exec", dont_inherit=True)
                except SyntaxError as e:
                    return _syntax_warn(e.msg, e.lineno)
                except ValueError as e:          # e.g. a null byte
                    return _syntax_warn(str(e), None)
        elif suf == ".json":
            if p.name.lower().startswith(("tsconfig", "jsconfig")) or \
                    p.parent.name.lower() in (".vscode", ".devcontainer"):
                return ""                        # JSON-with-comments files
            try:
                json.loads(text.lstrip("\ufeff"))
            except json.JSONDecodeError as e:
                return _syntax_warn(e.msg, e.lineno)
        elif suf in (".js", ".mjs", ".cjs"):
            import re
            import shutil
            import subprocess
            node = shutil.which("node")
            if not node:
                return ""
            try:
                r = subprocess.run([node, "--check", str(p)], capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=10,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except (OSError, subprocess.TimeoutExpired):
                return ""
            if r.returncode != 0:
                lines = (r.stderr or "").splitlines()
                m = re.search(r":(\d+)\s*$", lines[0]) if lines else None
                msg = next((ln.strip() for ln in lines if "Error" in ln), "node --check failed")
                return _syntax_warn(msg[:200], int(m.group(1)) if m else None)
    except Exception:
        return ""
    return ""


def _ckpt(ctx, p: Path):
    """Pre-edit snapshot for /undo (best-effort; see godgpt/checkpoint.py)."""
    try:
        from ..checkpoint import get_book
        get_book(ctx).snapshot(p, Path(ctx.root))
    except Exception:
        pass


def t_write(args, ctx):
    p = resolve(ctx, args.get("path", ""))
    content = args.get("content")
    if content is None:
        return "ERROR: missing 'content'"
    if isinstance(content, (dict, list)):
        # models sometimes pass a JSON file's body as an object: str() would
        # write a Python repr (invalid JSON) and still report success
        content = json.dumps(content, indent=2, ensure_ascii=False)
    p.parent.mkdir(parents=True, exist_ok=True)
    _ckpt(ctx, p)
    before = _read_text(p) if p.is_file() else None
    try:
        _write_atomic(p, str(content).encode("utf-8"))
    except (UnicodeEncodeError, OSError) as e:
        return f"ERROR: nothing written to {args.get('path')}: {type(e).__name__}: {e}"
    _emit_diff(ctx, str(args.get("path")), before, str(content))
    return f"wrote {p.stat().st_size} bytes to {args.get('path')}" + _syntax_note(p, str(content))


def t_edit(args, ctx):
    p = resolve(ctx, args.get("path", ""))
    if not p.is_file():
        return f"ERROR: file not found: {args.get('path')}"
    old, new = str(args.get("old_text", "")), str(args.get("new_text", ""))
    if not old:
        return "ERROR: old_text is empty; use write_file to replace the whole file"
    raw = p.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        # rewriting a non-UTF-8 file as UTF-8 would corrupt it; say so instead
        # of crashing the tool call
        return (f"ERROR: {args.get('path')} is not valid UTF-8 "
                f"(encoding?); edit_file only edits UTF-8 files")
    count = text.count(old)
    if count == 0:  # line-ending mismatch: try the other flavor
        if "\r\n" not in text:      # LF file, CRLF anchor
            alt = old.replace("\r\n", "\n")
            if alt != old and text.count(alt):
                old, new, count = alt, new.replace("\r\n", "\n"), text.count(alt)
        else:                        # CRLF file, LF anchor (the common case:
            alt = old.replace("\r\n", "\n").replace("\n", "\r\n")  # models emit \n)
            if alt != old and text.count(alt):
                new = new.replace("\r\n", "\n").replace("\n", "\r\n")
                old, count = alt, text.count(alt)
    if count == 0:
        return f"ERROR: old_text not found in {args.get('path')}. Re-read the file and copy the exact text " \
               f"(indentation matters).{_nearest(text, old)}"
    if count > 1 and not args.get("replace_all"):
        return f"ERROR: old_text appears {count} times in {args.get('path')}; include more surrounding lines " \
               f"to make it unique, or pass replace_all=true"
    text = text.replace(old, new) if args.get("replace_all") else text.replace(old, new, 1)
    _ckpt(ctx, p)
    try:
        _write_atomic(p, (b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))
    except OSError as e:
        return f"ERROR: nothing written to {args.get('path')}: {e}"
    _emit_diff(ctx, str(args.get("path")), raw.decode("utf-8-sig", "replace"), text)
    return f"edited {args.get('path')}" + _syntax_note(p, text)


TOOLS = [
    Tool("read_file", "Read a text file with line numbers. Use offset/limit for big files (start offset=1). "
                      "Images/media: use read_image instead.",
         {"type": "object", "properties": {
             "path": {"type": "string", "description": "file path relative to the project root"},
             "offset": {"type": "integer", "description": "first line, 1-based (default 1)"},
             "limit": {"type": "integer", "description": "max lines (default 200, max 1000)"}},
          "required": ["path"]}, t_read, "read"),
    Tool("list_dir", "List files and directories (dirs end with '/'). Skips .git/node_modules/venv noise.",
         {"type": "object", "properties": {
             "path": {"type": "string", "description": "directory, default project root"},
             "depth": {"type": "integer", "description": "1-3 (default 1)"}},
          "required": []}, t_list, "read"),
    Tool("write_file", "Create or fully overwrite a file (UTF-8). Prefer edit_file for changes to existing code.",
         {"type": "object", "properties": {
             "path": {"type": "string"}, "content": {"type": "string"}},
          "required": ["path", "content"]}, t_write, "write"),
    Tool("edit_file", "Replace old_text with new_text in a file. old_text must match the file exactly "
                      "(copy it from read_file, indentation included) and be unique unless replace_all=true.",
         {"type": "object", "properties": {
             "path": {"type": "string"},
             "old_text": {"type": "string", "description": "exact current text to replace"},
             "new_text": {"type": "string", "description": "replacement text"},
             "replace_all": {"type": "boolean", "description": "replace every occurrence"}},
          "required": ["path", "old_text", "new_text"]}, t_edit, "write"),
]
