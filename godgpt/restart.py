"""Self-restart: let the running server swap itself onto the code on disk.

The VS Code extension is the supervisor. It starts the server with
GODGPT_SUPERVISED=1 and respawns it when it exits with RESTART_EXIT, then
reloads the chat panel (whose files it reads straight from the repo).

  1. request (the restart_server tool, or POST /api/restart)
  2. preflight: boot a throwaway server from the code on disk in a temp root.
     If it doesn't come up, the restart is refused and the error goes back
     to whoever asked, so a broken edit can't take the server down.
  3. the restart waits for the current turn to end. An unattended run pauses
     after its turn and saves its remaining budget to .godgpt/resume.json.
  4. the server exits with RESTART_EXIT. The new server restores the
     conversation from session.jsonl and continues the unattended run
     from resume.json.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

RESTART_EXIT = 75   # EX_TEMPFAIL: "run me again"
_PKG_PARENT = str(Path(__file__).resolve().parent.parent)   # dir that holds godgpt/


def supervised() -> bool:
    return os.environ.get("GODGPT_SUPERVISED") == "1"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def preflight(cfg, timeout: float = 45.0) -> str:
    """Boot the on-disk code as a throwaway server in a temp root, using the
    same config file. Returns '' when it answers /health, else the reason."""
    from .tools.shell import _kill_tree
    port = _free_port()
    env = dict(os.environ)
    env.pop("GODGPT_SUPERVISED", None)
    env["PYTHONPATH"] = _PKG_PARENT + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    with tempfile.TemporaryDirectory(prefix="godgpt-preflight-", ignore_cleanup_errors=True) as td:
        args = [sys.executable, "-m", "godgpt", "--serve", "--host", "127.0.0.1",
                "--port", str(port), "--root", td]
        cfile = str(getattr(cfg, "_file", "") or "")
        if hasattr(cfg, "_config_arg"):
            # layered config: the user file arrives via the inherited HOME, the
            # real root's project file via GODGPT_PROJECT_CONFIG (the child's
            # root is the temp dir), --config only when one was given explicitly
            cfile = str(cfg._config_arg or "")
            pfile = str(getattr(cfg, "_project_file", "") or "")
            if pfile and Path(pfile).is_file():
                env["GODGPT_PROJECT_CONFIG"] = pfile
        # A relative cfg._file resolves against *our* cwd (that's where it was
        # found), but the child runs in the temp root — absolutize it here so
        # the fix works even before this module itself is reloaded.
        if cfile and not Path(cfile).is_absolute():
            cfile = str(Path(cfile).resolve())  # relative to our cwd, where it was found
        if cfile and not Path(cfile).is_file():
            cfile = ""
        if cfile and Path(cfile).is_file():
            args += ["--config", cfile]
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kw["start_new_session"] = True
        errf = open(Path(td) / "stderr.txt", "w+", encoding="utf-8", errors="replace")
        try:
            proc = subprocess.Popen(args, cwd=td, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=errf, **kw)
        except OSError as e:
            errf.close()
            return f"could not start python: {e}"
        try:
            deadline = time.time() + timeout
            while time.time() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as r:
                        if json.loads(r.read()).get("ok"):
                            return ""
                except Exception:
                    pass
                time.sleep(0.3)
            code = proc.poll()
            why = (f"exited with code {code}" if code is not None
                   else f"did not answer /health within {int(timeout)}s")
        finally:
            if proc.poll() is None:
                _kill_tree(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            errf.flush()
            errf.seek(0)
            tail = errf.read()[-1500:].strip()
            errf.close()
        return why + (f"\n{tail}" if tail else "")


# -- unattended resume -------------------------------------------------------
# One file per chat: main keeps the original resume.json, side chats get
# resume-<cid>.json, so parallel autopilots never clobber each other's budget.
def resume_path(root, cid: str = "main") -> Path:
    name = "resume.json" if cid == "main" else f"resume-{cid}.json"
    return Path(root) / ".godgpt" / name


def save_resume(root, data: dict, cid: str = "main") -> None:
    p = resume_path(root, cid)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def take_resume(root, max_age: float = 3600.0, cid: str = "main",
                keep: bool = False) -> dict | None:
    """Read (and normally delete) one chat's resume file. A stale one (older
    than max_age, e.g. the restart never came back that night) is dropped
    rather than replayed. keep=True leaves the file in place: the caller
    deletes it only when the resumed run FINISHES — a window reload that
    kills the process mid-turn then finds the budget again on next start
    instead of losing the autopilot silently."""
    p = resume_path(root, cid)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except OSError:
        return None                      # missing/unreadable: nothing to clean
    except ValueError:
        try:                             # corrupt file is worthless; keep only
            p.unlink()                   # protects VALID markers
        except OSError:
            pass
        return None
    if not isinstance(data, dict):
        try:
            p.unlink()   # corrupt data is worthless — keep only protects valid markers
        except OSError:
            pass
        return None
    if not keep:
        try:
            p.unlink()
        except OSError:
            pass
    try:
        stale = time.time() - float(data.get("at") or 0) > max_age
    except (TypeError, ValueError):   # corrupt "at" must not crash startup
        stale = True
    if stale:
        try:
            p.unlink()
        except OSError:
            pass
        return None
    return data


# -- a claimed run that cannot ride the text inbox -----------------------------
# An image-only message (empty text + media, legal per POST /api/run) that was
# already claimed but not yet dequeued dies with run_q at os._exit, and the
# chat inbox is text-only — parking it there would drop the attachment. One
# file per chat carries the whole run tuple to the respawned server, which
# replays it into run_q at startup (next to the inbox restore).
def pending_run_path(root, cid: str = "main") -> Path:
    name = "pending-run.json" if cid == "main" else f"pending-run-{cid}.json"
    return Path(root) / ".godgpt" / name


def save_pending_run(root, data: dict, cid: str = "main") -> None:
    p = pending_run_path(root, cid)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def take_pending_run(root, max_age: float = 3600.0, cid: str = "main") -> dict | None:
    """Read and delete one chat's pending media run. Missing/corrupt/stale is
    None (same contract as take_resume: a restart that never came back must
    not replay a days-old attachment forever)."""
    p = pending_run_path(root, cid)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except OSError:
        return None                      # missing/unreadable: nothing to clean
    except ValueError:
        try:
            p.unlink()                   # corrupt file is worthless
        except OSError:
            pass
        return None
    try:
        p.unlink()
    except OSError:
        pass
    if not isinstance(data, dict):
        return None
    try:
        stale = time.time() - float(data.get("at") or 0) > max_age
    except (TypeError, ValueError):      # corrupt "at" must not crash startup
        stale = True
    return None if stale else data


def clear_pending_run(root, cid: str = "main") -> None:
    try:
        pending_run_path(root, cid).unlink(missing_ok=True)
    except OSError:
        pass


def clear_resume(root, cid: str = "main") -> None:
    """The resumed run ended on its own — the budget is spent, drop the file."""
    try:
        resume_path(root, cid).unlink(missing_ok=True)
    except OSError:
        pass


def clear_if_same(root, kind: str, cid: str, at) -> None:
    """Delete the marker only when it is STILL the one the carried run started
    with: if a new restart was requested during the run, the file holds a
    newer budget/continuation that must survive."""
    p = resume_path(root, cid) if kind == "resume" else continue_path(root, cid)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("at") == at:
            p.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass    # gone or corrupt: nothing newer to protect


# -- continuation after a self-restart ---------------------------------------
# When the agent itself calls restart_server, its chat must continue on the
# new code even when the run was ATTENDED (attended runs never write resume
# files, so the restart used to just... stop, after the tool had promised it
# would continue). A tiny marker file says "wake this chat once the new
# server is up"; the startup code consumes it exactly once.
def continue_path(root, cid: str = "main") -> Path:
    name = "continue.json" if cid == "main" else f"continue-{cid}.json"
    return Path(root) / ".godgpt" / name


def save_continue(root, data: dict, cid: str = "main") -> None:
    p = continue_path(root, cid)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def take_continue(root, max_age: float = 3600.0, cid: str = "main",
                  keep: bool = False) -> dict | None:
    """Read (and normally delete) one chat's continue marker (stale ones are
    dropped). keep=True: the caller deletes it only when the continued run
    FINISHES, so a process killed mid-turn replays the continuation instead
    of losing it silently."""
    p = continue_path(root, cid)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except OSError:
        return None                      # missing/unreadable: nothing to clean
    except ValueError:
        try:                             # corrupt file is worthless; keep only
            p.unlink()                   # protects VALID markers
        except OSError:
            pass
        return None
    if not isinstance(data, dict):
        try:
            p.unlink()   # corrupt data is worthless — keep only protects valid markers
        except OSError:
            pass
        return None
    if not keep:
        try:
            p.unlink()
        except OSError:
            pass
    try:
        stale = time.time() - float(data.get("at") or 0) > max_age
    except (TypeError, ValueError):   # corrupt "at" must not crash startup
        stale = True
    if stale:
        try:
            p.unlink()
        except OSError:
            pass
        return None
    return data


def clear_continue(root, cid: str = "main") -> None:
    try:
        continue_path(root, cid).unlink(missing_ok=True)
    except OSError:
        pass
