"""Git tools: status, diff, log (read) and commit, push (approval-gated).

Every command runs `git` directly via subprocess with the project root as cwd
— never through a shell, so quoting can't be abused. Output is stdout+stderr
combined and truncated. If the root is not a git repo each tool returns a
clear ERROR line instead of a traceback.
"""
from __future__ import annotations

import re
import shlex
import subprocess

from . import Tool

_CAP = 4000
_TIMEOUT = 60.0
# flags git_diff may prepend; anything else starting with '-' is rejected so a
# model can't smuggle --output= or other dangerous options through the args string
_SAFE_DIFF_FLAGS = {"--staged", "--cached", "--stat", "--name-only", "--name-status",
                    "--shortstat", "--numstat", "-w", "--word-diff"}
_NAME_RE = re.compile(r"^[A-Za-z0-9._/@~^:-]+$")


def _trunc(s: str, cap: int = _CAP) -> str:
    if len(s) > cap:
        return s[:cap] + f"\n...[truncated, {len(s) - cap} more chars]"
    return s


def _git(ctx, *argv: str) -> tuple[int, str]:
    """Run git in ctx.root, return (returncode, combined output). rc=-1 for
    infrastructure failures (no git binary, timeout)."""
    try:
        proc = subprocess.run(
            ["git", *argv], cwd=str(ctx.root), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError:
        return -1, "ERROR: git executable not found on PATH"
    except subprocess.TimeoutExpired:
        return -1, f"ERROR: git {' '.join(argv[:2])} timed out after {_TIMEOUT:.0f}s"
    except OSError as e:
        return -1, f"ERROR: cannot run git: {e}"
    out = proc.stdout.decode("utf-8", "replace").replace("\r\n", "\n").strip()
    return proc.returncode, _trunc(out)


def _repo_check(ctx) -> str | None:
    rc, out = _git(ctx, "rev-parse", "--is-inside-work-tree")
    if rc != 0:
        return f"ERROR: not a git repository: {ctx.root} ({out.splitlines()[-1] if out else 'no git'})"
    return None


def _branch(ctx) -> str:
    rc, out = _git(ctx, "branch", "--show-current")
    if rc != 0 or not out:
        rc2, head = _git(ctx, "rev-parse", "--short", "HEAD")
        return out or (head if rc2 == 0 else "(unknown)")
    return out


def t_status(args, ctx):
    err = _repo_check(ctx)
    if err:
        return err
    rc, out = _git(ctx, "status", "--porcelain")
    if rc != 0:
        return f"ERROR: git status failed\n{out}"
    return f"branch: {_branch(ctx)}\n" + (out or "(clean)")


def t_diff(args, ctx):
    err = _repo_check(ctx)
    if err:
        return err
    argv = ["diff", "--no-color"]
    raw = str(args.get("args") or "").strip()
    if raw:
        try:
            parts = shlex.split(raw)
        except ValueError:
            parts = raw.split()          # unbalanced quotes: fall back to a plain split
        for p in parts:
            if p.startswith("-") and p not in _SAFE_DIFF_FLAGS:
                return (f"ERROR: diff arg '{p}' not allowed (flags must be one of: "
                        f"{', '.join(sorted(_SAFE_DIFF_FLAGS))}; paths are fine)")
        argv += parts
    rc, out = _git(ctx, *argv)
    if rc != 0:
        return f"ERROR: git diff failed\n{out}"
    return out or "(no diff)"


def t_log(args, ctx):
    err = _repo_check(ctx)
    if err:
        return err
    try:
        n = int(args.get("n") or 10)
    except (TypeError, ValueError):
        n = 10
    n = min(max(1, n), 50)
    rc, out = _git(ctx, "log", f"--oneline", f"-n", str(n))
    if rc != 0:
        return f"ERROR: git log failed (empty repo?)\n{out}"
    return out or "(no commits)"


def t_commit(args, ctx):
    err = _repo_check(ctx)
    if err:
        return err
    message = str(args.get("message") or "").strip()
    if not message:
        return "ERROR: missing 'message'"
    files = args.get("files") or []
    if isinstance(files, str):
        files = [files]
    files = [str(f).strip() for f in files if str(f).strip()]
    if files:
        from .files import resolve
        add_list = []
        for f in files:
            if f == ".":
                add_list = ["-A"]        # explicit opt-in: only '.' adds everything
                break
            try:
                p = resolve(ctx, f)
            except ValueError as e:
                return f"ERROR: {e}"
            add_list.append(str(p.relative_to(ctx.root).as_posix()))
        rc, out = _git(ctx, "add", "-A") if add_list == ["-A"] else _git(ctx, "add", "--", *add_list)
        if rc != 0:
            return f"ERROR: git add failed\n{out}"
    rc, out = _git(ctx, "commit", "-m", message)
    if rc != 0:
        return f"ERROR: git commit failed (exit {rc})\n{out}"
    m = re.search(r"\[[^\[\]]+ ([0-9a-f]{7,40})\]", out)
    sha = m.group(1) if m else ""
    if not sha:
        rc2, head = _git(ctx, "rev-parse", "--short", "HEAD")
        sha = head if rc2 == 0 else "?"
    return f"committed {sha}\n{out}"


def t_push(args, ctx):
    err = _repo_check(ctx)
    if err:
        return err
    remote = str(args.get("remote") or "origin").strip()
    branch = str(args.get("branch") or "").strip() or _branch(ctx)
    for name, val in (("remote", remote), ("branch", branch)):
        if not val or val.startswith("-") or not _NAME_RE.match(val):
            return f"ERROR: unsafe {name} '{val}' (only letters, digits and . _ / @ ~ ^ : - allowed)"
    # A branch containing ':' is a full refspec ('git push origin :main' DELETES
    # the remote branch, 'HEAD:main' overwrites another one); '^'/'~' are rev
    # expressions. Only a plain, existing local branch may be pushed.
    if any(c in branch for c in ":^~"):
        return f"ERROR: unsafe branch '{branch}' (':', '^' and '~' are not allowed; give a local branch name)"
    # _NAME_RE alone is NOT enough for a remote: 'https://evil.tld/x.git' passes
    # it, and git treats such a string as a URL — the model could push the whole
    # repo anywhere. A remote must be a name the repo already knows.
    rc, remotes_out = _git(ctx, "remote")
    known = {r.strip() for r in (remotes_out or "").splitlines() if r.strip()}
    if remote not in known:
        return (f"ERROR: remote '{remote}' is not a configured remote "
                f"(known: {', '.join(sorted(known)) or 'none'}) — pushing to an "
                "arbitrary URL is refused")
    rc, _ = _git(ctx, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    if rc != 0:
        return f"ERROR: '{branch}' is not a local branch (refs/heads/{branch} does not exist)"
    # explicit refspec: the local branch to the same-named remote branch, nothing else
    rc, out = _git(ctx, "push", remote, f"refs/heads/{branch}:refs/heads/{branch}")   # never --force, never extra args
    if rc != 0:
        return f"ERROR: git push failed (exit {rc})\n{out}"
    return out or "push ok"


TOOLS = [
    Tool("git_status", "Show 'git status --porcelain' plus the current branch for the project root.",
         {"type": "object", "properties": {}, "required": []}, t_status, "read"),
    Tool("git_diff", "Show a diff. Optional args string: a path to diff, and/or one of "
                     "--staged/--stat/--name-only (other flags rejected).",
         {"type": "object", "properties": {
             "args": {"type": "string", "description": "e.g. '--staged' or 'src/app.py'"}},
          "required": []}, t_diff, "read"),
    Tool("git_log", "Recent commits, oneline format.",
         {"type": "object", "properties": {
             "n": {"type": "integer", "description": "how many (default 10, max 50)"}},
          "required": []}, t_log, "read"),
    Tool("git_commit", "Commit with a message. files: paths to git add first; empty = commit what is "
                       "already staged; the literal '.' stages everything (git add -A). Returns the short hash.",
         {"type": "object", "properties": {
             "message": {"type": "string"},
             "files": {"type": "array", "items": {"type": "string"},
                       "description": "paths to add before committing (optional)"}},
          "required": ["message"]}, t_commit, "shell"),
    Tool("git_push", "git push <remote> <branch> (defaults: origin, current branch). Never force.",
         {"type": "object", "properties": {
             "remote": {"type": "string", "description": "default origin"},
             "branch": {"type": "string", "description": "default current branch"}},
          "required": []}, t_push, "shell"),
]
