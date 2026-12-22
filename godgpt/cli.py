"""GodGPT2 command line: interactive REPL, one-shot (-p), --serve, and the
small utility commands (--init, --tools, --list-models, --self-test).
The agent loop itself lives in agent.py; this file only talks to a human."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from . import __version__, llm, media, prompt
from .config import load as load_config
from .tools import default_registry

EXAMPLE_CONFIG = """{
  "provider": "ollama",
  "base_url": "http://localhost:11434",
  "model": "qwen3:8b",
  "tool_mode": "auto",
  "vision": false,
  "context": 8192,
  "num_ctx": 8192,
  "safety": "ask",
  "roles": {
    "worker": { "model": "qwen3:4b" },
    "summarizer": { "model": "qwen3:4b" }
  },
  "allowed_tools": ["run:git status", "run:git log"],
  "max_workers": 4,
  "max_delegate_depth": 1,
  "max_total_workers": 0,
  "worker_roles": {
    "scribe": { "persona": "ROLE: scribe — you write and polish docs, never code.",
                "tools": ["write_file", "edit_file"] }
  },
  "_image_gen_example (rename this key to image_gen to enable generate_image)": {
    "base_url": "http://localhost:8188", "api_key": "", "model": "flux-schnell"
  }
}
"""

HELP_TEXT = ("""/help · /tools · /model [name] · /vision on|off · /yes (toggle approvals) · /allow <tool|run:prefix> ·
/plan (toggle read-only research mode) · /compact (summarize the history now) · /undo (rewind the last turn's file edits) · /note <rule> (append to CLAUDE.md) ·

/rewind (list turns) · /rewind <n> (restore the workspace to the start of turn n) ·
/capture [id] (turn this session into a replayable bench task) ·
/context · /agents [id] (worker graph / one worker's transcript) · /rag status|add <path> [glob]|remove <path>|rebuild|search <q>|embed [model|download <model>|off] ·
/memory [list|show|add [kind] <text>|forget <id>|search <q>] (what the agent remembers) ·
/jobs · /job <id> [read|kill|wait [s]] (background jobs) · /swarm [on|off] (fan out by default) ·
/init (draft a CLAUDE.md for this repo; a line starting with '# ' quick-adds a bullet to it) ·
/commands (list custom commands from .godgpt/commands/) · /plugins (tool plugins) · /profile (save settings under a name, use them in other projects) · /trust [off] (let this folder's plugins, hooks and MCP servers run) · /img <path> · /files <p1> <p2>
(stage media for the next message) · /clear · /exit.
End a line with \\ to continue it on the next line; Ctrl+D quits.""")

# /init: the prompt sent through the normal agent turn to draft CLAUDE.md.
INIT_PROMPT = (
    "Survey this repository (README, build/test/config files, directory "
    "structure, a few key source files) and WRITE a concise CLAUDE.md at the "
    "project root with the write_file tool. It must cover: how to build, run "
    "and test the project; code style conventions you observed; gotchas a new "
    "contributor would hit. Keep it under 60 lines. Then reply with one line "
    "saying you created it."
)


def _custom_cmd(root, cmd: str, rest: str) -> str | None:
    """Return the expanded prompt from .godgpt/commands/<cmd>.md, or None."""
    from pathlib import Path as _P
    p = _P(root) / ".godgpt" / "commands" / (cmd + ".md")
    if not p.is_file():
        return None
    try:
        body = p.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    # strip optional YAML frontmatter (--- ... ---)
    if body.startswith("---"):
        end = body.find("\n---", 3)
        if end != -1:
            nl = body.find("\n", end + 1)
            body = body[nl + 1:].strip() if nl != -1 else ""
    body = body.replace("$ARGUMENTS", rest).replace("$1", rest.split(" ")[0] if rest else "")
    return body or None


def _list_custom_cmds(root) -> list:
    from pathlib import Path as _P
    d = _P(root) / ".godgpt" / "commands"
    if not d.is_dir():
        return []
    return sorted(p.stem for p in d.glob("*.md"))


class C:
    """ANSI colour helper. Enabled in main() from tty/NO_COLOR/--no-color."""
    enabled = False

    @classmethod
    def _w(cls, code: str, s) -> str:
        s = str(s)
        return f"\x1b[{code}m{s}\x1b[0m" if cls.enabled else s

    @classmethod
    def dim(cls, s): return cls._w("2", s)

    @classmethod
    def bold(cls, s): return cls._w("1", s)

    @classmethod
    def red(cls, s): return cls._w("31", s)

    @classmethod
    def green(cls, s): return cls._w("32", s)

    @classmethod
    def yellow(cls, s): return cls._w("33", s)

    @classmethod
    def cyan(cls, s): return cls._w("36", s)


def _compact(args, limit: int = 160) -> str:
    """'k=v, k2=v2' with short, one-line values."""
    parts = []
    try:
        items = list((args or {}).items())
    except AttributeError:
        items = []
    for k, v in items:
        s = json.dumps(v, ensure_ascii=False) if isinstance(v, str) else repr(v)
        s = " ".join(s.split())
        if len(s) > 60:
            s = s[:57] + "…"
        parts.append(f"{k}={s}")
    out = ", ".join(parts)
    return out if len(out) <= limit else out[:limit - 1] + "…"


def _stdout_is_tty() -> bool:
    """True only when stdout is a real terminal. sys.stdout is None when the
    process is detached (Start-Process -RedirectStandardOutput -WindowStyle
    Hidden, pythonw, some CI runners) and PowerShell then warns 'Making stdout
    inheritable failed' - calling .isatty() on it raised AttributeError at
    startup and killed the whole run before it began.
    """
    isatty = getattr(sys.stdout, "isatty", None)
    return bool(isatty and isatty())


def _stdin_is_tty() -> bool:
    """stdin twin of _stdout_is_tty: sys.stdin is None under pythonw or a
    detached launch, and .isatty() on it raised AttributeError."""
    isatty = getattr(sys.stdin, "isatty", None)
    return bool(isatty and isatty())


def _stdin_piped() -> bool:
    """True when there is a real, non-terminal stdin to read a prompt from
    (None stdin is neither a tty nor readable)."""
    return sys.stdin is not None and not _stdin_is_tty()


class ConsoleUI:
    """Implements the UI protocol the Agent calls (see agent.py)."""

    def __init__(self):
        self._streamed = False
        self._noninteractive_warned = False
        self._agent_seen = set()   # (id, status) pairs already printed
        self._agent_known = set()  # ids we have announced
        self._job_seen = set()     # (job id, status) pairs already printed
        self._batch_seen = set()   # (batch id, counts...) already printed
        self.run_tools = 0         # per-turn counters for the reflector
        self.run_fails = 0

    def reset_run_stats(self):
        self.run_tools = 0
        self.run_fails = 0

    def run_stats(self) -> dict:
        return {"tools": self.run_tools, "fails": self.run_fails}

    # -- streaming -----------------------------------------------------------
    def reasoning(self, text):
        pass          # the terminal shows the answer, not the model's inner monologue

    def delta(self, text):
        if not text:
            return
        sys.stdout.write(text)
        sys.stdout.flush()
        self._streamed = True

    def tool_start(self, call):
        self.run_tools += 1
        print(C.cyan("⚙") + C.dim(f" {call.name}({_compact(getattr(call, 'args', {}) or {})})"))

    def tool_end(self, call, result, ok):
        if not ok:
            self.run_fails += 1
        first = next((ln for ln in (result or "").splitlines() if ln.strip()), "")
        line = " ".join(first.split())
        if len(line) > 200:
            line = line[:200] + "…"
        mark = C.green("✔") if ok else C.red("✖")
        print(f"{mark}{C.dim('  ↳ ' + line)}")

    # -- approval ------------------------------------------------------------
    def approve(self, tool, args):
        if not _stdin_is_tty():
            if not self._noninteractive_warned:
                self._noninteractive_warned = True
                self.info("non-interactive run: write/shell calls are denied (add --yes to allow)")
            return False
        name = getattr(tool, "name", str(tool))
        print(C.yellow(f"┌ {name} needs approval"))
        print(C.dim(f"│ {_compact(args)}"))
        try:  # review-first: show the diff this edit would make
            from .tools.files import preview_diff
            d = preview_diff(getattr(self, "root", None), name, args or {})
            for ln in (d or "").splitlines()[:40]:
                c = C.green if ln.startswith("+") and not ln.startswith("+++") else \
                    C.red if ln.startswith("-") and not ln.startswith("---") else C.dim
                print(c(f"│ {ln}"))
        except Exception:
            pass
        prompt = str(C.yellow("└ allow once [y], always this session [a], deny [N]? "))
        tries = 0
        while True:
            try:
                ans = input(prompt).strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                return False
            if ans in ("", "n", "no"):
                return False
            if ans in ("y", "yes"):
                return True
            if ans in ("a", "all"):
                return "all"
            tries += 1
            if tries >= 2:
                self.info("denied (no valid answer)")
                return False
            print(C.dim("answer y, a or n"))

    # -- ask_user --------------------------------------------------------------
    def ask_user(self, question: str, options=None) -> str:
        """The agent asks the human a question in the terminal. Non-tty (a
        piped/bench run) returns '' immediately — the tool turns that into
        'proceed with your best judgement', so nothing deadlocks."""
        if not _stdin_is_tty():
            return ""
        opts = [str(o) for o in (options or []) if str(o).strip()]
        print(C.yellow(f"┌ the agent asks: {question}"))
        if opts:
            print(C.dim("│ options: " + " | ".join(opts)))
        try:
            ans = input(str(C.yellow("└ your answer (empty = you decide): "))).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return ""
        return ans

    # -- chatter -------------------------------------------------------------
    def info(self, text):
        print(C.dim(f"· {text}"))

    def note(self, text):
        print(C.dim(f"· {text}"))

    def error(self, text):
        print(C.red(f"! {text}"))

    def final(self, text, streamed=False):
        if not streamed and text:
            sys.stdout.write(text + "\n")
        elif streamed and text and not text.endswith("\n"):
            sys.stdout.write("\n")
        sys.stdout.flush()
        self._streamed = False

    # -- agent graph -----------------------------------------------------------
    def agent_event(self, rec):
        """One dim line per (agent, status) change: register ▸, transition ◂."""
        try:
            rid = str(rec.get("id", "?"))
            status = str(rec.get("status", ""))
            key = (rid, status)
            if key in self._agent_seen:
                return
            self._agent_seen.add(key)
            label = " ".join(str(rec.get("label") or "").split())
            if rid not in self._agent_known:
                self._agent_known.add(rid)
                role = rec.get("role") or rec.get("worker") or "agent"
                job = str(rec.get("job") or "").strip()
                if job:
                    role = f"{role}/{job}"
                tail = f" · {label}" if label else ""
                print(C.cyan("  ▸") + C.dim(f" agent {rid} ({role}) [{status}]{tail}"))
            else:
                try:
                    tail = f" · {int(rec.get('steps') or 0)} steps · {int(rec.get('tool_calls') or 0)} tools"
                except (TypeError, ValueError):
                    tail = ""
                print(C.cyan("  ◂") + C.dim(f" {rid} {status}{tail}"))
        except Exception:
            pass

    # -- background jobs -------------------------------------------------------
    def job_event(self, job):
        """One dim line per (job, status) change — deduped like agent_event."""
        try:
            jid = str(job.get("id", "?"))
            status = str(job.get("status", ""))
            key = (jid, status)
            if key in self._job_seen:
                return
            self._job_seen.add(key)
            label = " ".join(str(job.get("label") or "").split())
            print(C.dim(f"  ⧉ job {jid} {status} · {label}"))
        except Exception:
            pass

    def job_output(self, job_id, stream, text):
        pass          # too noisy for the terminal; jobs(action='read') has it

    # -- swarm fan-out ---------------------------------------------------------
    def batch_progress(self, payload):
        """One compact line per CHANGE of the counts (tools/task.py emits the
        same payload the webview gets as the SSE event "batch"). Quiet between
        changes: a 24-worker fan-out would otherwise print on every start."""
        try:
            done = int(payload.get("done") or 0)
            total = int(payload.get("total") or 0)
            failed = int(payload.get("failed") or 0)
            running = int(payload.get("running") or 0)
            queued = int(payload.get("queued") or 0)
            final = bool(payload.get("final"))
            key = (str(payload.get("batch")), done, failed, running, queued, final)
            if key in self._batch_seen:
                return
            self._batch_seen.add(key)
            try:
                secs = int(float(payload.get("elapsed") or 0))
            except (TypeError, ValueError):
                secs = 0
            tail = f"{secs // 60}:{secs % 60:02d}"
            print(C.cyan("  ⛓") + C.dim(
                f" swarm {done}/{total} done"
                + (f", {failed} failed" if failed else "")
                + (f", {running} running" if running and not final else "")
                + (f", {queued} queued" if queued and not final else "")
                + f", {tail}" + (" · done" if final else "")))
        except Exception:
            pass


# ---------------------------------------------------------------------------
# history
# ---------------------------------------------------------------------------

def _history_path(cfg) -> Path:
    return Path(cfg.root) / ".godgpt" / "history.jsonl"


def _hist_append(cfg, role: str, text: str):
    text = (text or "").strip()
    if not text:
        return
    try:
        p = _history_path(cfg)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"t": datetime.now().isoformat(timespec="seconds"),
                                "role": role, "text": text}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _continue_block(cfg) -> str:
    """Replay the tail of the last session's history as one injected message."""
    try:
        raw = [ln for ln in _history_path(cfg).read_text(encoding="utf-8").splitlines() if ln.strip()]
    except OSError:
        return ""
    entries = []
    for ln in raw[-60:]:
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("text"):
            entries.append(d)
    if not entries:
        return ""
    lines = ["[Context from the previous session]"]
    for d in entries:
        t = " ".join(str(d.get("text")).split())[:400]
        lines.append(f"{d.get('role', 'user')}: {t}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# agent graph (hub records exposed by agent.py: Ctx.hub / Ctx.agent_index)
# ---------------------------------------------------------------------------

_STATUS_ICON = {"running": ("●", "cyan"), "done": ("○", "dim"),
                "limit": ("⚠", "yellow"), "stopped": ("⚠", "yellow"), "error": ("✖", "red")}


def _fmt_tokens(n) -> str:
    try:
        n = int(n or 0)
    except (TypeError, ValueError):
        return "?"
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def _hub_records(ctx) -> list:
    hub = getattr(ctx, "hub", None)
    if hub is None:
        return []
    try:
        return list(hub.tree() or [])
    except Exception:
        return []


def _print_agents(ui, ctx, arg: str):
    recs = _hub_records(ctx)
    if not recs:
        ui.note("no agent graph yet (worker agents appear when the model uses the task tool)")
        return
    by_id = {str(r.get("id")): r for r in recs}

    if arg:
        rec = by_id.get(arg)
        tr = None
        idx = getattr(ctx, "agent_index", None) or {}
        live = idx.get(arg) if arg in idx else idx.get(str(arg))
        if live is not None and hasattr(live, "transcript"):
            try:
                tr = live.transcript()
            except Exception:
                tr = None
        if tr is None:
            if rec is None:
                ui.error(f"unknown agent: {arg}")
                return
            tr = rec.get("transcript")
        if rec:
            ui.note(f"transcript of {arg} [{rec.get('status', '?')}] — {rec.get('label') or ''}")
        for e in tr or []:
            if not isinstance(e, dict):
                print(C.dim("  " + " ".join(str(e).split())[:200]))
                continue
            if e.get("role") in (None, "", "tool", "tool_call", "tool_result") and (e.get("name") or e.get("tool")):
                nm = e.get("name") or e.get("tool")
                res = " ".join(str(e.get("result") or "").split())[:120]
                print(C.dim(f"  ⚙ {nm}({_compact(e.get('args') or e.get('arguments') or {})}) → {res}"))
            else:
                role = e.get("role") or "text"
                t = " ".join(str(e.get("text") or "").split())[:400]
                print(f"{role}: {t}")
        return

    kids: dict = {}
    for r in recs:
        kids.setdefault(str(r.get("parent") or ""), []).append(r)

    def show(r, depth: int):
        rid = str(r.get("id", "?"))
        st = str(r.get("status", ""))
        icon, colour = _STATUS_ICON.get(st, ("○", "dim"))
        job = str(r.get("job") or "").strip()
        parts = [f"{rid}{'/' + job if job else ''} {icon} {st}", f"{r.get('steps') or 0} steps",
                 f"{_fmt_tokens(r.get('tokens'))} tok"]
        line = ("  " * depth) + ("├─ " if depth else "") + " ".join(parts)
        label = " ".join(str(r.get("label") or "").split())
        if label:
            line += f" — {label}"
        print(getattr(C, colour)(line))
        for c in kids.get(rid, []):
            show(c, depth + 1)

    shown = set()
    for r in recs:
        if r.get("id") == "main":
            show(r, 0)
            shown.add(str(r.get("id")))
    for r in recs:  # parents not among our records count as roots
        rid = str(r.get("id"))
        if rid in shown:
            continue
        par = str(r.get("parent") or "")
        if not par or par not in by_id:
            show(r, 0)
            shown.add(rid)
    for r in recs:  # anything left (defensive cycle-breaker)
        if str(r.get("id")) not in shown:
            show(r, 0)


# ---------------------------------------------------------------------------
# /rag — the user's retrieval editor (sources live in rag.db, never in config)
# ---------------------------------------------------------------------------

def _embed_download(ui, ctx, model: str, base: str) -> None:
    """/rag embed download: in the foreground, a line every 10%."""
    from . import embeddings
    if not model:
        ui.note("usage: /rag embed download <model> [server url]")
        return
    base, last = embeddings._base_for(ctx.cfg, model, base), [0]

    def progress(done, total):
        if total and done * 10 // total > last[0]:
            last[0] = done * 10 // total
            ui.note(f"  {last[0] * 10}% of {total / 1e6:.0f} MB")
    ui.note(f"downloading {model}" + ("" if base == "builtin" else f" to {base}"))
    embeddings.pull(ctx.cfg, model, base, progress=progress)
    ui.note(embeddings.choose(ctx, model, base))


def _do_rag(ui, ctx, rest: str) -> None:
    try:
        from .rag import get_rag
        rag = get_rag(ctx)
    except Exception as e:
        ui.error(f"rag unavailable: {e}")
        return
    sub, _, arg = rest.partition(" ")
    sub, arg = sub.lower().strip(), arg.strip()
    try:
        if sub in ("", "status"):
            st = rag.status()
            rank = "BM25+embeddings" if st["embed"] else ("BM25 (FTS5)" if st["fts5"] else "LIKE")
            ui.note(f"rag: {st['chunks']} chunks · {st['files']} files · rank {rank} · "
                    f"auto-inject {'on' if st['auto'] else 'off'}")
            if st["embed"]:
                where = "built in" if st["embed_base_url"] == "builtin" else f"at {st['embed_base_url']}"
                ui.note(f"  embeddings: {st['embed_model']} {where} — "
                        f"{st['vectors']}/{st['chunks']} chunks"
                        + (f", {st['cells']} cells" if st["cells"] else "")
                        + (" (working)" if st["embedding"] else ""))
            if st["embed_error"]:
                ui.note(f"  {st['embed_error']}")
            for s in st["sources"]:
                ui.note(f"  {s['path']}" + (f" ({s['glob']})" if s["glob"] else "")
                        + f" — {s['files']} files, {s['chunks']} chunks"
                        + ("" if s["exists"] else "  MISSING"))
            if not st["sources"]:
                ui.note("  no sources — /rag add <path> [glob], e.g. /rag add docs *.md")
        elif sub == "add":
            path, _, glob = arg.partition(" ")
            ui.note(str(rag.add_source(path.strip(), glob.strip())))
        elif sub == "remove":
            ui.note(str(rag.remove_source(arg)))
        elif sub == "rebuild":
            ui.note(rag.rebuild())
        elif sub == "search":
            if not arg:
                ui.note("usage: /rag search <words>")
                return
            hits = rag.search(arg, k=6)
            if not hits:
                ui.note("no hits")
            for h in hits:
                ui.note(f"  {h['path']}:{h['start']}-{h['end']} [{h['how']} {h['score']}] "
                        + (h["snippet"] or "").replace("\n", " ")[:120])
        elif sub == "embed":
            from . import embeddings
            model, _, base = arg.partition(" ")
            if model.lower() == "download":
                model, _, base = base.strip().partition(" ")
                _embed_download(ui, ctx, model, base.strip())
                return
            if model and not model.startswith(("http://", "https://")):
                ui.note(embeddings.choose(ctx, "" if model.lower() == "off" else model, base))
                return
            got = embeddings.models(ctx.cfg, model)     # no model named: what is there?
            if not got["ok"]:
                ui.error(f"no model list from {got['base_url'] or 'any server'}: {got['error']}")
            for m in got.get("models", [])[:40]:
                ui.note(f"  {m}" + ("  (embedding model)" if m in got["likely"] else ""))
            for m in embeddings.builtin():
                ui.note(f"  {m['name']}  (built in, no server: {m['about']}"
                        + (")" if m["ready"] else f"; {m['mb']} MB to download)"))
            for m in got.get("missing", []):
                ui.note(f"  {m['name']}  (Ollama can download it, {m['mb']} MB)")
            ui.note("usage: /rag embed <model> [server url] | /rag embed download <model> [server url] | "
                    "/rag embed <server url> (list) | /rag embed off")
        else:
            ui.note("usage: /rag [status|add <path> [glob]|remove <path>|rebuild|search <q>|embed [model|download <model>|off]]")
    except Exception as e:
        ui.error(f"rag: {type(e).__name__}: {e}")


def _do_jobs(ui, ctx, rest):
    """/jobs · /job <id> [read|kill|wait [s]] — the human's view of the
    background-jobs registry (same data the jobs tool shows the model)."""
    from . import jobs as jobs_mod
    parts = rest.split()
    action = parts[0].lower() if parts else "list"
    if action == "list":
        rows = jobs_mod.list_jobs(ctx)
        if not rows:
            ui.note("no background jobs (the agent starts one with "
                    "run_command(background=true) or task(background=true))")
            return
        for j in rows:
            ex = "" if j.get("exit") is None else f" exit={j['exit']}"
            ui.note(f"#{j['id']} {j['kind']} {j['status']}{ex} — {j['label'][:70]}")
        return
    try:
        jid = int(action.lstrip("#"))
    except ValueError:
        ui.note("usage: /jobs · /job <id> [read|kill|wait [seconds]]")
        return
    sub = parts[1].lower() if len(parts) > 1 else "read"
    if sub == "read":
        for ln in jobs_mod.read_job(ctx, jid, max_chars=4000).splitlines():
            ui.note(ln)
    elif sub == "kill":
        ui.note(f"job {jid}: stop requested" if jobs_mod.kill_job(ctx, jid)
                else f"job {jid} is not running")
    elif sub == "wait":
        try:
            secs = int(parts[2]) if len(parts) > 2 else 60
        except ValueError:
            secs = 60
        status = jobs_mod.wait_job(ctx, jid, max(1, min(secs, 600)))
        ui.note(f"job {jid}: {status}")
    else:
        ui.note("usage: /job <id> [read|kill|wait [seconds]]")


def _do_memory(ui, ctx, rest):
    """REPL view/editor for the project memory the agent learns from."""
    try:
        from .memory import get_memory
        mem = get_memory(ctx)
    except Exception as e:
        ui.error(f"memory unavailable: {e}")
        return
    sub, _, arg = rest.partition(" ")
    sub, arg = sub.lower().strip(), rest[len(sub):].strip()
    try:
        if sub in ("", "list"):
            ents = mem.all()
            if not ents:
                ui.note("memory is empty — the agent writes lessons with the remember "
                        "tool, and the self-review reflector mines finished runs")
                return
            order = {"lesson": 0, "skill": 1, "pref": 2, "fact": 3}
            ents.sort(key=lambda e: (order.get(e["kind"], 4), -e["hits"], -e["created"]))
            for e in ents:
                tags = f"  ({', '.join(e['tags'])})" if e["tags"] else ""
                ui.note(f"  #{e['id']} [{e['kind']}] {e['text']}{tags} "
                        f"{C.dim('· used ' + str(e['hits']) + '×')}")
        elif sub == "show":
            blk = mem.inject_block()
            ui.note(blk or "nothing is injected (memory empty or over budget)")
        elif sub == "add":
            if not arg:
                ui.note("usage: /memory add [kind] <text>   (kind: lesson|skill|fact|pref)")
                return
            kind = "lesson"
            for k in ("lesson", "skill", "fact", "pref"):
                if arg.lower().startswith(k + " "):
                    kind, arg = k, arg[len(k):].strip()
                    break
            ent = mem.add(arg, kind)
            ui.note(f"remembered #{ent['id']} [{ent['kind']}]: {ent['text']}")
        elif sub == "forget":
            if mem.remove(arg):
                ui.note(f"forgot #{arg}")
            else:
                ui.note(f"no memory #{arg}")
        elif sub == "search":
            hits = mem.search(arg, k=10)
            if not hits:
                ui.note(f"no memories match {arg!r}")
            for e in hits:
                ui.note(f"  #{e['id']} [{e['kind']}] {e['text']}")
        else:
            ui.note("usage: /memory [list|show|add [kind] <text>|forget <id>|search <q>]")
    except Exception as e:
        ui.error(f"memory: {type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# unattended driver ("unstoppable" overnight mode)
# ---------------------------------------------------------------------------

# The unattended contract (prompt.UNATTENDED_RESUME): "if everything is
# genuinely finished, write a final summary starting with DONE". A line that
# opens with DONE ends the run — "**DONE** —", "DONE:", "✓ DONE" included.
_DONE_LINE = re.compile(r"^[\W_]*DONE\b", re.M)


def _said_done(answer: str) -> bool:
    return bool(_DONE_LINE.search(answer or ""))


def _norm_answer(a: str) -> str:
    # numbers and hashes change every heartbeat ("41/41", "HEAD 6df7014");
    # they must not make a repeated answer look new
    a = re.sub(r"[0-9a-f]{7,40}|\d+", "#", (a or "").lower())
    return " ".join(a.split())


def _repeats(answer: str, prev: str) -> bool:
    """Near-identical to the previous turn's answer: the model is looping."""
    a, b = _norm_answer(answer), _norm_answer(prev)
    if not a or not b:
        return False
    if a == b:
        return True
    import difflib
    return difflib.SequenceMatcher(None, a[:4000], b[:4000]).ratio() >= 0.85


REPEAT_NUDGE = ("(system) Your last answer repeats the previous one almost word for word — "
                "the loop is not making progress. Either do concrete NEW work toward the goal "
                "now (a change you have not made yet), or, if the goal is met, reply with a "
                "single summary that starts with DONE and stop. Do not re-run the same checks.")


def run_unattended(agent, ui, first_text: str, max_turns: int = 0,
                   max_minutes: int = 480, show_final: bool = True,
                   reflect: bool = True, should_pause=None, pause_info=None,
                   get_inbox=None) -> str:
    """Drive the agent turn after turn without a human: re-inject the resume
    message, treat 'the model asked a question' as a nudge not an exit, retry
    provider crashes, and journal every turn to history as it goes.
    Returns the last answer. reflect=False skips the end-of-session
    self-review (the HTTP server does its own, without blocking the run).
    should_pause() is checked between turns (the server sets it before a
    self-restart); pause_info gets {"turn", "paused"} so the caller can carry
    the remaining budget over. get_inbox() is drained between turns;
    returned messages become the next turn text."""
    ctx = getattr(agent, "ctx", None)
    # only used to find history.jsonl: the Ctx carries the real root, while
    # cfg.root can still be the default "." (= cwd) — selftests and bench runs
    # in temp roots would otherwise write into the live project's history
    cfg = ctx if getattr(ctx, "root", None) is not None else getattr(ctx, "cfg", None)
    resume = getattr(prompt, "UNATTENDED_RESUME",
                     "Keep working. Do not stop to ask questions; pick the sensible default.")
    signs = tuple(getattr(prompt, "QUESTION_SIGNS", ()) or ())
    ui.info("unattended: Ctrl+C once = finish this turn, twice = stop now")
    turn = stalls = question_retries = crashes = 0
    last = ""
    text = first_text
    t0 = time.time()
    while True:
        turn += 1
        if cfg is not None:
            _hist_append(cfg, "user", text)  # journal the prompt BEFORE the run: crash-safe
        try:
            answer = agent.run(text) or ""
            crashes = 0
        except KeyboardInterrupt:
            if ctx is not None and ctx.interrupt.is_set():
                raise SystemExit(130)  # second Ctrl+C: hard stop
            if ctx is not None:
                ctx.interrupt.set()
            ui.info("unattended: stopping gracefully")
            break
        except llm.Interrupted:
            if pause_info is not None:
                pause_info["interrupted"] = True   # cut mid-turn (restart watchdog)
            ui.info("unattended: stopping gracefully")
            break
        except Exception as e:
            crashes += 1
            ui.error(f"[unattended] turn {turn} crashed: {e}")
            if cfg is not None:
                _hist_append(cfg, "assistant", f"[crashed: {e}]")
            if crashes >= 5:
                ui.error("unattended: 5 crashes in a row — giving up")
                break
            time.sleep(min(300, 15 * crashes))
            continue  # retry the same text — provider hiccups must not end the night
        prev, last = last, answer
        if cfg is not None:
            _hist_append(cfg, "assistant", answer)
        if answer.strip() == "[stopped by user]":
            if pause_info is not None:
                pause_info["interrupted"] = True   # cut mid-turn (restart watchdog)
            ui.info("unattended: stopping gracefully")
            break
        if _said_done(answer):
            ui.info(f"unattended turn {turn}: the model reported DONE — stopping")
            break
        # Tool calls alone are not progress: a model that re-runs the same
        # check and repeats the same answer every turn would loop forever.
        looping = _repeats(answer, prev)
        progress = (getattr(agent, "tools_this_turn", 0) or 0) > 0 and not looping
        looks_like_question = answer.strip().endswith("?") or any(s in answer.lower() for s in signs)
        if progress:
            stalls = question_retries = 0
            ui.info(f"unattended turn {turn}: still working — continuing")
        elif looks_like_question and not looping and question_retries < 3:
            question_retries += 1
            ui.info(f"unattended turn {turn}: the model tried to hand back a question — "
                    f"nudged instead ({question_retries}/3)")
        else:
            stalls += 1
            why = "repeated its previous answer" if looping else "idle"
            if stalls >= 2:
                ui.info(f"unattended turn {turn}: {why} — no progress in 2 turns, stopping")
                break
            ui.info(f"unattended turn {turn}: {why} ({stalls}/2)")
        text = REPEAT_NUDGE if looping else resume
        if get_inbox is not None:
            inbox = [m for m in (get_inbox() or []) if str(m).strip()]
            if inbox:
                text = "\n\n".join(str(m) for m in inbox)
                stalls = question_retries = 0
                ui.info(f"unattended: {len(inbox)} queued message(s) arrive between turns")
        if pause_info is not None:
            pause_info["turn"] = turn
        if should_pause is not None and should_pause():
            if pause_info is not None:
                pause_info["paused"] = True
            ui.info("unattended: pausing for a server restart — the run continues on the new code")
            break
        if (max_turns and turn > max_turns) or (time.time() - t0) > max_minutes * 60:
            ui.info("unattended: limit reached (turns/time) — write your summary now")
            try:
                answer = agent.run("Stop now. Summarize state, assumptions (ASSUMED: lines), "
                                   "and the exact next step in ≤10 lines.") or last
                last = answer
                if cfg is not None:
                    _hist_append(cfg, "assistant", answer)
            except Exception as e:
                ui.error(f"unattended: summary run failed: {e}")
            break
    ui.info(f"unattended ended after {turn} turns")
    # one reflection for the whole unattended session, not one per turn
    if ctx is not None and reflect:
        _reflect_after(ctx, ui, last, wait=True)
    # the final answer is already on screen: every turn (and the summary run)
    # goes through ui.final, so nothing is reprinted here (show_final is kept
    # in the signature for callers; serve passes False).
    return last


# ---------------------------------------------------------------------------
# helpers for the REPL
# ---------------------------------------------------------------------------

def _print_tools(reg):
    names = reg.names()
    w = max((len(n) for n in names), default=10)
    for n in names:
        t = reg.get(n)
        desc = " ".join((t.description or "").split())
        print(f"{C.cyan(n.ljust(w))}  {C.dim(desc)}")


def _stage(ui, ctx, tokens):
    """Turn /img / /files paths into message parts (images inline, other media as notes)."""
    out = []
    for tok in tokens:
        p = Path(os.path.expanduser(tok))
        if not p.is_absolute():
            p = ctx.root / p
        if not p.exists():
            ui.error(f"no such file: {tok}")
            continue
        k = media.kind_of(p)
        if k == "image":
            try:
                out.append(media.image_part(p))  # default max edge 1568
            except (OSError, ValueError) as e:   # ValueError: too large to attach
                ui.error(f"cannot read {tok}: {e}")
                continue
        elif k == "audio":
            txt = media.transcribe_audio(p.read_bytes(), p.name, ctx.cfg)
            if txt:
                out.append({"type": "text",
                            "text": f"[transcription of attached audio {p.name}]\n{txt}"})
                ui.note(f"audio {p.name} transcribed ({len(txt)} chars)")
            elif txt is not None:     # "" = transcribed, but nobody speaks in it
                out.append({"type": "text",
                            "text": f"(attached audio {p.name}: no speech detected)"})
                ui.note(f"audio {p.name}: no speech detected")
            else:
                out.append({"type": "text", "text": media.media_note(p, shown=ctx.vision)})
                ui.note(f"audio {p.name} staged as note — set audio_transcription in "
                        "godgpt.json to transcribe it")
        else:
            out.append({"type": "text", "text": media.media_note(p, shown=ctx.vision)})
            ui.note(f"{k} media {p.name} staged — most chat models ignore non-image media")
    return out


def _stage_count(ui, staged):
    if staged:
        n = sum(1 for s in staged if s.get("type") == "image")
        ui.note(f"staged: {n} image(s) + {len(staged) - n} note(s) → sent with your next message")


def _reflect_after(ctx, ui, text, wait=False):
    """Auto-improvement: mine the finished run for memories (never blocks,
    never raises — the reflector runs in its own daemon thread). wait=True
    joins it: one-shot/unattended processes exit right after."""
    try:
        from .memory import maybe_reflect, wait_for_reflection
        stats = ui.run_stats() if hasattr(ui, "run_stats") else None
        if maybe_reflect(ctx, ui, text or "", stats) and wait:
            wait_for_reflection()
    except Exception:
        pass


def _run_once(agent, ctx, ui, text, media_parts=None, reflect_wait=False):
    """agent.run with Ctrl+C handling. Returns (text, want_exit)."""
    ctx.interrupt.clear()
    if hasattr(ui, "reset_run_stats"):
        ui.reset_run_stats()
    try:
        out = agent.run(text, media=media_parts)
        _reflect_after(ctx, ui, out, wait=reflect_wait)
        return out, False
    except KeyboardInterrupt:
        if ctx.interrupt.is_set():
            ui.info("forced exit")
            return "", True
        ctx.interrupt.set()
        ui.note("stopping…")
        return "[stopped by user]", False
    except llm.ProviderError as e:
        ui.error(f"provider: {e}")
        return f"[provider error] {e}", False
    except llm.Interrupted:
        return "[stopped by user]", False


def _repl(ctx, agent, ui) -> int:
    from .agent import Agent
    cfg = ctx.cfg
    ep = cfg.endpoint
    if _stdout_is_tty():
        print(C.dim(f"GodGPT2 {__version__} · {ep.provider} {ep.model} @ {ep.base_url} "
                    f"(tools: {ep.tool_mode}) · root {ctx.root} · safety {ctx.safety} · /help"))
    staged: list[dict] = []
    buf: list[str] = []
    last_stop = 0.0
    while True:
        try:
            line = input(str(C.bold(C.cyan("gpt> "))) if not buf else str(C.dim("... ")))
        except EOFError:
            print("bye")
            return 0
        except KeyboardInterrupt:
            if time.monotonic() - last_stop < 2.0:
                print("forced exit")
                return 0
            print("^C (type /exit to quit)")
            buf = []
            continue
        if line.endswith("\\"):
            buf.append(line[:-1])
            continue
        text = ("\n".join(buf + [line]) if buf else line).strip()
        buf = []
        if not text:
            continue

        # quick-add: "# some rule" appends a bullet to the project CLAUDE.md
        if not text.startswith("/") and text.startswith("# "):
            try:
                f = Path(ctx.root) / "CLAUDE.md"
                if not f.exists():
                    f.write_text("# Project instructions\n", encoding="utf-8")
                with f.open("a", encoding="utf-8") as fh:
                    fh.write(f"\n- {text[2:].strip()}")
                ui.note("saved to CLAUDE.md")
            except Exception as e:
                ui.error(f"could not write CLAUDE.md: {e}")
            continue

        run_turn = False       # /init sets it: fall through to the agent turn
        if text.startswith("/"):
            cmd, _, rest = text[1:].partition(" ")
            cmd, rest = cmd.lower().strip(), rest.strip()
            if cmd in ("exit", "quit"):
                print("bye")
                return 0
            elif cmd == "help":
                print(C.dim(HELP_TEXT))
            elif cmd == "init":
                p = Path(ctx.root) / "CLAUDE.md"
                if p.exists():
                    ui.note(f"CLAUDE.md already exists at {p} — edit it "
                            "directly (or quick-add with a '# ' line)")
                    continue
                ui.note("drafting CLAUDE.md …")
                text = INIT_PROMPT
                run_turn = True
            elif cmd == "tools":
                _print_tools(ctx.registry)
            elif cmd == "model":
                if rest:
                    cfg.endpoint.model = rest.split()[0]
                    ctx.clear_provider_cache()
                    ui.note(f"default model = {cfg.endpoint.model}")
                else:
                    d = cfg.endpoint_for("default")
                    ui.note(f"default: {d.provider} {d.model} @ {d.base_url} "
                            f"(tools {d.tool_mode}, vision {'on' if d.vision else 'off'})")
                    for r in sorted(cfg.roles):
                        ui.note(f"  {r}: {cfg.endpoint_for(r).model}")
            elif cmd == "vision":
                if rest.lower() in ("on", "off"):
                    cfg.endpoint.vision = rest.lower() == "on"
                    ctx.clear_provider_cache()
                    ui.note(f"vision = {rest.lower()}")
                else:
                    ui.note(f"vision is {'on' if cfg.endpoint.vision else 'off'} (usage: /vision on|off)")
            elif cmd in ("profile", "profiles"):
                try:
                    from . import profiles
                    ui.note(profiles.command(ctx, rest))
                except (OSError, ValueError) as e:
                    ui.error(f"profile: {e}")
            elif cmd == "trust":
                try:
                    from .serve import trust_folder
                    ui.note(trust_folder(ctx, rest.strip().lower() != "off")
                            if rest.strip().lower() in ("", "on", "off")
                            else "usage: /trust · /trust off")
                except (OSError, ValueError) as e:
                    ui.error(f"trust: {e}")
            elif cmd == "plugins":
                try:
                    from . import plugins as _pl
                    _pl.load_into(ctx.registry, ctx.root)   # pick up new files
                    stt = _pl.status(ctx.root)
                    ui.note(f"plugin files: {', '.join(stt['files']) or '(none)'}")
                    for e in _pl.last_errors():
                        ui.error(f"plugin {e}")
                except Exception as e:
                    ui.error(f"plugins: {e}")
            elif cmd == "swarm":
                arg = rest.strip().lower()
                if arg in ("on", "off"):
                    agent.set_swarm(arg == "on")
                elif arg:
                    ui.note("usage: /swarm [on|off]")
                else:
                    agent.set_swarm(not getattr(agent, "swarm", False))
                ui.note("swarm mode ON — fanning out with the task tool is the "
                        "default; workers report as 'swarm n/m done' lines"
                        if getattr(agent, "swarm", False)
                        else "swarm mode OFF — solo work unless you ask for a fan-out")
            elif cmd == "plan":
                ctx.plan_mode = not ctx.plan_mode
                ui.note("plan mode ON — read-only; I will research and present a plan"
                        if ctx.plan_mode else "plan mode OFF — write tools allowed again")
            elif cmd == "yes":
                ctx.safety = "ask" if ctx.safety == "yolo" else "yolo"
                ui.note(f"safety = {ctx.safety}")
            elif cmd == "allow":
                if rest:
                    rules = rest.split()
                    ctx.session_allow.update(rules)
                    cur = list(getattr(cfg, "allowed_tools", []) or [])
                    added = [r for r in rules if r not in cur]
                    cfg.allowed_tools = cur + added
                    where = ""
                    if added:
                        try:
                            # merge ONLY allowed_tools: _persist_config would
                            # rewrite the whole managed key set (model,
                            # safety, api_key...) from THIS process's cfg into
                            # the shared ~/.godgpt/config.json, clobbering a
                            # live serve's settings
                            from .serve import _merge_allowed_tools
                            p = _merge_allowed_tools(cfg, added)
                            where = f" (saved to {p})" if p else " (this session only)"
                        except Exception:
                            where = " (this session only)"
                    ui.note("session allows: " + (", ".join(sorted(ctx.session_allow)) or "(none)") + where)
                else:
                    ui.note("usage: /allow <tool> or /allow run:<command prefix> (persisted to godgpt.json)")
            elif cmd == "agents":
                _print_agents(ui, ctx, rest.split()[0] if rest else "")
            elif cmd == "rag":
                _do_rag(ui, ctx, rest)
            elif cmd == "memory":
                _do_memory(ui, ctx, rest)
            elif cmd == "context":
                try:
                    est = agent.est_tokens()
                except Exception:
                    est = -1
                msgs = getattr(agent, "messages", None) or getattr(agent, "msgs", None)
                nmsg = f" · {len(msgs)} messages" if isinstance(msgs, (list, tuple)) else ""
                ui.note(f"~{est} est tokens (budget {cfg.num_ctx}){nmsg}")
                try:
                    for label, n in agent.context_breakdown():
                        ui.note(f"   {label:14s} ~{n}")
                except Exception:
                    pass
            elif cmd == "note":
                if not rest:
                    ui.note("usage: /note <a rule to remember for this repo>")
                else:
                    try:
                        f = Path(ctx.root) / "CLAUDE.md"
                        if not f.exists():
                            f.write_text("# Project instructions\n", encoding="utf-8")
                        with f.open("a", encoding="utf-8") as fh:
                            fh.write(f"\n- {rest}")
                        ui.note("saved to CLAUDE.md")
                    except Exception as e:
                        ui.error(f"could not write CLAUDE.md: {e}")
            elif cmd == "compact":
                before = len(getattr(agent, "msgs", []) or [])
                try:
                    did = agent._compact()
                except Exception as e:
                    did = False
                    ui.error(f"compact failed: {e}")
                after = len(getattr(agent, "msgs", []) or [])
                if did:
                    ui.note(f"compacted: {before} → {after} messages")
                else:
                    ui.note("nothing to compact yet (history too short)")
            elif cmd == "undo":
                try:
                    from .checkpoint import get_book
                    ui.note(get_book(ctx).undo(ctx.root))
                except Exception as e:
                    ui.error(f"undo failed: {e}")
            elif cmd == "rewind":
                try:
                    from .checkpoint import get_book
                    book = get_book(ctx)
                    if not rest:
                        ui.note(book.turns_summary())
                    else:
                        ui.note(book.rewind(ctx.root, rest.split()[0]))
                except Exception as e:
                    ui.error(f"rewind failed: {e}")
            elif cmd == "capture":
                try:
                    from .bench_capture import capture
                    t = capture(ctx, ui, task_id=rest.split()[0] if rest else "")
                    if t:
                        ui.note(f"captured as bench task {t['id']!r} — runs with "
                                "--bench / --bench-versus / --bench-sweep")
                except Exception as e:
                    ui.error(f"capture failed: {e}")
            elif cmd in ("jobs", "job"):
                _do_jobs(ui, ctx, cmd + (" " + rest if rest else ""))
            elif cmd == "clear":
                # archive before reset: the fresh agent's first persist would
                # otherwise overwrite session.jsonl and lose the old chat
                try:
                    from .agent import archive_session
                    archived = archive_session(ctx)
                except OSError:
                    archived = ""
                ctx.todo = []
                agent = Agent(ctx, swarm=bool(getattr(agent, "swarm", False)))
                staged = []
                ui.note("new conversation" +
                        (f" — previous archived to {archived}" if archived else ""))
            elif cmd in ("img", "image", "files"):
                staged += _stage(ui, ctx, rest.split())
                _stage_count(ui, staged)
            elif cmd == "commands":
                names = _list_custom_cmds(ctx.root)
                ui.note("custom commands: " + (", ".join("/" + n for n in names)
                          if names else "(none — add .godgpt/commands/<name>.md)"))
            else:
                expanded = _custom_cmd(ctx.root, cmd, rest)
                if expanded is None:
                    ui.error(f"unknown command /{cmd} (/help)")
                else:
                    text = expanded
                    run_turn = True
            if not run_turn:
                continue

        _hist_append(cfg, "user", text)
        media_parts, staged = (staged or None), []
        out, dead = _run_once(agent, ctx, ui, text, media_parts)
        if dead:
            return 0
        last_stop = time.monotonic()
        _hist_append(cfg, "assistant", out)


def _one_shot(ctx, ui, agent, text, cfg) -> int:
    from .agent import Agent  # noqa: F401  (parity with REPL; keeps imports symmetric)
    _hist_append(cfg, "user", text)
    out, dead = _run_once(agent, ctx, ui, text, reflect_wait=True)
    if dead:
        return 0
    if out.startswith("[provider error]"):
        return 1
    _hist_append(cfg, "assistant", out)
    return 0


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(prog="godgpt",
                                 description="GodGPT2 — a local Claude-Code-style agent for your own models")
    ap.add_argument("prompt", nargs="*", help="one-shot prompt (empty → interactive REPL)")
    ap.add_argument("-p", "--print", action="store_true", help="run one prompt and print the answer")
    ap.add_argument("-y", "--yes", action="store_true", help="this session: no write/shell approvals (safety=yolo)")
    ap.add_argument("--safety", choices=["ask", "auto", "yolo"], help="approval policy")
    ap.add_argument("--config", metavar="PATH", help="config file (default ./godgpt.json)")
    ap.add_argument("--root", metavar="DIR", help="project root the tools work in")
    ap.add_argument("--provider", choices=["ollama", "openai", "claude-cli", "free"])
    ap.add_argument("--claude-command", metavar="CMD",
                    help="claude-cli provider: path to the Claude Code CLI (drives your "
                         "subscription at your own risk: consumer-plan ToS restricts third-party use)")
    ap.add_argument("--base-url", metavar="URL")
    ap.add_argument("--api-key", metavar="K")
    ap.add_argument("--model", metavar="M")
    ap.add_argument("--worker-model", metavar="M")
    ap.add_argument("--tool-mode", choices=["auto", "native", "prompt"])
    ap.add_argument("--max-steps", type=int)
    ap.add_argument("--num-ctx", type=int)
    ap.add_argument("--vision", choices=["on", "off"])
    ap.add_argument("--list-models", action="store_true", help="list models the endpoint offers and exit")
    ap.add_argument("--list-presets", action="store_true",
                    help="list the free LLM provider presets and exit")
    ap.add_argument("--preset", metavar="ID",
                    help="use a free LLM provider preset (see --list-presets); key from its env var")
    ap.add_argument("--account-id", metavar="X", default="",
                    help="--preset: the account id the preset's URL needs (cloudflare)")
    ap.add_argument("--tools", action="store_true", help="list the tool registry and exit")
    ap.add_argument("--init", action="store_true", help="write a godgpt.json template and exit")
    ap.add_argument("-c", "--continue", dest="continue_", action="store_true",
                    help="replay the tail of the last session before starting")
    ap.add_argument("-u", "--unattended", action="store_true",
                    help="autopilot: re-prompt the agent every turn until the plan is done (overnight mode)")
    ap.add_argument("--swarm", action="store_true",
                    help="swarm mode: parallel fan-out via the task tool is the default "
                         "(off unless the config key \"swarm\" says otherwise)")
    ap.add_argument("--no-swarm", action="store_true",
                    help="start without swarm mode even if config sets \"swarm\": true")
    ap.add_argument("--max-turns", type=int, default=0, help="unattended: turn cap (0 = unlimited)")
    ap.add_argument("--max-minutes", type=int, default=480, help="unattended: time cap in minutes")
    ap.add_argument("--serve", action="store_true", help="serve the agent over HTTP + SSE (see /api/events)")
    # default=None so 'flag given?' is unambiguous: an explicit --port 8712
    # must beat a "port" in godgpt.json (resolved at the --serve site)
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--phone", action="store_true",
                    help="serve the phone chat (/m) over Tailscale: localhost only, port 8720 "
                         "unless --port, prints the link to open on the phone")
    ap.add_argument("--phone-password", action="store_true",
                    help="set the user name and password the phone page asks for "
                         "(prompts in this terminal), then exit")
    ap.add_argument("--phone-link", action="store_true",
                    help="print the link to open on the phone (and the one-time Tailscale "
                         "setup if missing), then exit")
    ap.add_argument("--phone-https", action="store_true",
                    help="serve the phone page over HTTPS with a self-signed certificate: "
                         "browsers only give a page the microphone over https (or localhost), "
                         "so dictation on the phone needs this (or --phone via Tailscale)")
    ap.add_argument("--pairing", action="store_true",
                    help="let phones on this network find this PC (UDP 8721) and pair with a "
                         "6-digit code (docs/PHONE_PAIRING.md) over a separate https listener "
                         "on 0.0.0.0:--pair-port; works with any --host")
    ap.add_argument("--pair-port", type=int, default=None,
                    help="TCP port of the phone pairing https listener (default: config "
                         "phone_pair_port, 8723)")
    ap.add_argument("--self-test", action="store_true", help="run the offline self-test and exit")
    ap.add_argument("--bench", action="store_true",
                    help="run the benchmark suite against the configured model and exit "
                         "(repeatable --task to pick tasks)")
    ap.add_argument("--task", action="append", metavar="ID", dest="bench_tasks",
                    help="bench: run only this task id (repeatable; --bench-list shows ids)")
    ap.add_argument("--bench-list", action="store_true", help="list benchmark tasks and exit")
    ap.add_argument("--bench-capture", nargs="?", const="", default=None, metavar="ID",
                    help="turn THIS session into a replayable bench task "
                         "(optional id; --capture-session NAME for a side chat)")
    ap.add_argument("--capture-session", default="", metavar="NAME",
                    help="with --bench-capture: capture a side chat instead of the main session")
    ap.add_argument("--bench-out", metavar="PATH", help="bench: where to write the JSON summary")
    ap.add_argument("--bench-compare", action="store_true",
                    help="bench: after the run, diff against the previous saved summary")
    ap.add_argument("--bench-history", action="store_true",
                    help="bench: show the per-run history log and exit")
    ap.add_argument("--bench-claude", action="store_true",
                    help="bench: run the same suite headless through the Claude Code CLI "
                         "(same tasks/checks; reports $ cost and subagents)")
    ap.add_argument("--bench-versus", action="store_true",
                    help="bench: print the godgpt-vs-claude table (with --bench-claude: "
                         "run both fresh; alone: from the two saved latest.json files)")
    ap.add_argument("--claude-model", metavar="M", default="",
                    help="bench-claude: model for the Claude CLI (default: its own)")
    ap.add_argument("--claude-base-url", metavar="URL", default="",
                    help="bench-claude: ANTHROPIC_BASE_URL for the Claude CLI — point it at "
                         "any Anthropic-compatible /v1/messages (e.g. a local vLLM serving "
                         "Qwen) to score Claude Code's harness on a non-Anthropic model")
    ap.add_argument("--claude-token", metavar="T", default="",
                    help="bench-claude: ANTHROPIC_AUTH_TOKEN to go with --claude-base-url")
    ap.add_argument("--bench-hermes", action="store_true",
                    help="bench: run the same suite headless through the Hermes agent "
                         "CLI (hermes -z; same tasks/checks)")
    ap.add_argument("--hermes-model", metavar="M", default="",
                    help="bench-hermes: model id for the hermes CLI (HERMES_INFERENCE_MODEL)")
    ap.add_argument("--hermes-cmd", metavar="PATH", default="",
                    help="bench-hermes: path to the hermes executable (default: bootstrap venv)")
    ap.add_argument("--bench-sweep", action="store_true",
                    help="bench: run the suite across a ladder of harness:model entries "
                         "and print the pass-rate curve (repeatable --sweep)")
    ap.add_argument("--sweep", action="append", metavar="HARNESS:MODEL", default=[],
                    help="bench-sweep: one entry, e.g. godgpt:qwen3.8:latest, "
                         "hermes:gemma4:12b, claude-code:opus (repeatable)")
    ap.add_argument("--sweep-show", action="store_true",
                    help="bench-sweep: re-print the saved sweep table, run nothing")
    ap.add_argument("--sweep-full", action="store_true",
                    help="bench-sweep: include the moat tasks too (default: only the "
                         "shared task set, so every entry is scored on identical tasks)")
    ap.add_argument("--sweep-base-url", metavar="URL", default="",
                    help="bench-sweep: OpenAI-compatible endpoint for godgpt: entries "
                         "(e.g. http://127.0.0.1:11435/v1 for Ollama)")
    ap.add_argument("--bench-swe", action="store_true",
                    help="bench: score GodGPT2 on SWE-bench Verified with the "
                         "community harness (predictions here, run_evaluation scores)")
    ap.add_argument("--swe-limit", type=int, default=3, metavar="N",
                    help="bench-swe: number of dataset instances to attempt")
    ap.add_argument("--swe-dataset", metavar="NAME", default="",
                    help="bench-swe: Verified (default) | Lite | full HF dataset name")
    ap.add_argument("--swe-dry", action="store_true",
                    help="bench-swe: load instances and print the docker command "
                         "lines without running anything")
    ap.add_argument("--swe-model", metavar="M", default="",
                    help="bench-swe: model id on the host OpenAI-compatible server")
    ap.add_argument("--swe-port", type=int, default=8080, metavar="P",
                    help="bench-swe: host port the container reaches as "
                         "host.docker.internal (default 8080)")
    ap.add_argument("--swe-base-url", metavar="URL", default="",
                    help="bench-swe: OpenAI-compatible URL to give the container "
                         "(default: http://host.docker.internal:<swe-port>/v1)")
    ap.add_argument("--swe-workers", type=int, default=1, metavar="N",
                    help="bench-swe: run N instances in parallel containers "
                         "(each peaks ~1-2 GB RAM; default 1 = serial)")
    ap.add_argument("--bench-matrix", action="store_true",
                    help="bench: score the suite on the harness x model grid (godgpt/claude-code "
                         "crossed with the local model and the Claude model) and print the table")
    ap.add_argument("--matrix-show", action="store_true",
                    help="bench: re-print the saved matrix table without re-running")
    ap.add_argument("--matrix-per-task", action="store_true",
                    help="bench-matrix: also print per-task pass/fail for every cell")
    ap.add_argument("--qwen-base-url", metavar="URL", default="",
                    help="bench-matrix: OpenAI-compatible endpoint for the local-model column")
    ap.add_argument("--qwen-model", metavar="M", default="",
                    help="bench-matrix: model id on --qwen-base-url")
    ap.add_argument("--qwen-key", metavar="K", default="",
                    help="bench-matrix: api key for --qwen-base-url")
    ap.add_argument("--godgpt-claude-model", metavar="M", default="",
                    help="bench-matrix: model name for the godgpt x claude-cli cell")

    ap.add_argument("--review", action="store_true",
                    help="run the self-review reflector on the last session now and exit")
    ap.add_argument("--no-color", action="store_true")
    args = ap.parse_args(argv)

    C.enabled = _stdout_is_tty() and not args.no_color and not os.environ.get("NO_COLOR")

    if args.init:
        # honor --config, and run BEFORE load_config: the template's whole
        # point is writing a file that doesn't exist yet, which load_config
        # would refuse with 'config file not found'
        p = (Path(args.config) if args.config
             else Path(args.root) / "godgpt.json" if args.root else Path("godgpt.json"))
        if p.exists():
            ui0 = ConsoleUI()
            ui0.error(f"{p} already exists — not overwriting")
            return 1
        p.write_text(EXAMPLE_CONFIG, encoding="utf-8")
        ConsoleUI().info(f"wrote {p} — set model/base_url, then run: godgpt")
        return 0

    if args.list_presets:
        from .providers import catalog, env_key
        rows = [("id", "label", "model", "key env set", "notes")]
        for p in catalog():
            keyed = "keyless" if p["keyless"] else (
                ("yes" if env_key(p) else "no") + (f" ({p['key_env']})" if p["key_env"] else ""))
            rows.append((p["id"], p["label"], p["model"] or "(server default)", keyed,
                         ("" if p["curated"] else "[more] ") + ("[user] " if p.get("user") else "")
                         + p["notes"]))
        w = [max(len(r[i]) for r in rows) for i in range(4)]
        for r in rows:
            print("  ".join(r[i].ljust(w[i]) for i in range(4)) + "  " + r[4])
        try:
            from .free_router import ready_ids
            ids = ready_ids(load_config(args.config, {}, root=args.root))
        except (Exception, SystemExit):
            ids = []
        print(f"free pool (--provider free / --preset free): {', '.join(ids) or 'none ready'}")
        return 0

    if str(args.preset or "").strip().lower() == "free":
        # the free pool is a provider, not one preset: --preset free = --provider free --model auto
        args.preset, args.provider = None, "free"
        args.model = args.model or "auto"
    overrides = {"provider": args.provider, "base_url": args.base_url, "api_key": args.api_key,
                 "model": args.model, "worker_model": args.worker_model, "tool_mode": args.tool_mode,
                 "max_steps": args.max_steps, "num_ctx": args.num_ctx, "safety": args.safety,
                 "claude_command": args.claude_command}
    if args.vision:
        overrides["vision"] = args.vision == "on"
    cfg = load_config(args.config, overrides, root=args.root)  # user < <root>/godgpt.json < --config
    if args.preset:
        # preset fields beat the files (layer 'cli'); explicit flags beat the preset
        from .providers import apply_preset
        keep = {k for k in ("base_url", "model", "tool_mode", "num_ctx") if overrides.get(k) is not None}
        if args.vision:
            keep.add("vision")
        try:
            apply_preset(cfg, args.preset, args.account_id, keep=keep)
        except ValueError as e:
            ConsoleUI().error(str(e))
            return 2
    if cfg.endpoint.provider == "free":
        # the free hosted pool: its own models and window (free_router)
        from .free_router import parse_model, pool_window
        if args.model is None and not parse_model(cfg.endpoint.model)[0]:
            cfg.endpoint.model = "auto"
        cfg.endpoint.vision = False
        if not args.num_ctx:
            cfg.endpoint.context = cfg.num_ctx = pool_window(cfg)
    if args.root:
        cfg.root = args.root
    if args.yes and not args.safety:
        cfg.safety = "yolo"
    if args.unattended and not args.safety:
        cfg.safety = "auto"

    ui = ConsoleUI()
    if args.unattended and not args.safety:
        ui.info("(unattended: safety=auto — writes/shells auto-approved, still jailed to root; "
                "add --safety ask to refuse)")

    if args.list_models:
        try:
            for m in llm.list_models(cfg.endpoint):
                print(m)
        except llm.ProviderError as e:
            ui.error(f"cannot list: {e}")
            return 1
        return 0

    if args.tools:
        _print_tools(default_registry())
        return 0

    if args.self_test:
        from .selftest import run_selftest  # written by its own author; may not exist yet
        return run_selftest()

    from .agent import Ctx, Agent
    ctx = Ctx(cfg, Path(cfg.root).expanduser().resolve(), ui)
    ui.root = ctx.root  # approval cards preview file diffs against this root

    if args.bench_capture is not None:
        from .bench_capture import capture
        t = capture(cfg, ui, session=args.capture_session,
                    task_id=(args.bench_capture or "").strip())
        return 0 if t else 1
    if args.bench_list or args.bench or args.bench_history:
        from .bench import bench_main
        return bench_main(cfg, ui, only=args.bench_tasks, out=args.bench_out,
                          list_only=args.bench_list, compare=args.bench_compare,
                          history=args.bench_history)
    if args.bench_compare:
        # alone it has nothing to diff: without this it fell through into the
        # REPL and the flag was silently ignored
        ui.error("--bench-compare needs --bench (it diffs the run's results "
                 "against the previous saved summary)")
        return 2

    if args.bench_matrix or args.matrix_show:
        from .bench_matrix import matrix_main, matrix_show
        if args.matrix_show:
            try:
                print(matrix_show(Path(cfg.root), args.bench_out))
                return 0
            except (OSError, ValueError) as e:
                ui.error(f"matrix-show: no saved matrix yet ({e}) — run --bench-matrix first")
                return 1
        return matrix_main(cfg, ui, only=args.bench_tasks, out=args.bench_out,
                           qwen_base=args.qwen_base_url, qwen_model=args.qwen_model,
                           qwen_key=args.qwen_key, claude_base=args.claude_base_url,
                           claude_token=args.claude_token, claude_model=args.claude_model,
                           godgpt_claude_model=args.godgpt_claude_model,
                           per_task=args.matrix_per_task)

    if args.bench_hermes:
        from .bench_hermes import hermes_main
        return hermes_main(cfg, ui, only=args.bench_tasks, out=args.bench_out,
                           model=args.hermes_model, hermes_cmd=args.hermes_cmd)

    if args.bench_sweep or args.sweep_show:
        from .bench_sweep import shared_task_ids, sweep_main
        only = args.bench_tasks or (None if args.sweep_full
                                    else shared_task_ids(cfg.root))
        return sweep_main(cfg, ui, args.sweep, only=only,
                          base_url=args.sweep_base_url,
                          hermes_cmd=args.hermes_cmd, out=args.bench_out,
                          show=args.sweep_show)

    if args.bench_swe:
        from .bench_swe import run as swe_run
        return swe_run(cfg, ui, limit=args.swe_limit, dry=args.swe_dry,
                       model=args.swe_model, port=args.swe_port,
                       out=args.bench_out,
                       base_url=args.swe_base_url, workers=args.swe_workers,
                       dataset=args.swe_dataset)

    if args.bench_claude or (args.bench_versus and not args.bench):
        from .bench_claude import claude_main
        return claude_main(cfg, ui, only=args.bench_tasks, out=args.bench_out,
                           versus=args.bench_versus, model=args.claude_model,
                           base_url=args.claude_base_url, token=args.claude_token)

    if args.review:
        from .agent import load_msgs
        from . import memory
        agent = Agent(ctx)
        msgs = load_msgs(cfg)
        if msgs:
            agent.hydrate(msgs)
            ctx.last_main_agent = agent
        if not memory.force_reflect(ctx, ui):
            ui.error("nothing to review (no session transcript) or a reflection is already running")
            return 1
        return 0

    if args.phone_password:
        import getpass
        from .serve_cmds import set_phone_login, phone_login_configured
        try:
            if phone_login_configured():
                print("a phone login is already set: the new one replaces it")
            user = input("phone user name: ").strip()
            pw = getpass.getpass("password (min 8 characters, not shown): ")
            if pw != getpass.getpass("same password again: "):
                print("the two passwords differ: nothing changed")
                return 1
            where = set_phone_login(user, pw)
        except (EOFError, KeyboardInterrupt):
            print("\ncancelled: nothing changed")
            return 1
        except ValueError as e:
            print(f"{e}: nothing changed")
            return 1
        print(f"saved (only a salted hash) to {where}")
        print("the phone page now asks for this user and password; phones already "
              "signed in stay signed in")
        return 0

    if args.phone_link:
        from .serve_cmds import tailscale_phone, remote_token
        pport = int(args.port or getattr(cfg, "phone_port", 0) or 8720)
        url, hint = tailscale_phone(pport)
        tok = remote_token(create=True)
        if hint:
            print(hint)
        if url and tok:
            print("open this on the phone once (it holds the access token, keep it private):")
            print(f"  {url}/m?t={tok}")
        return 0 if url and tok else 1

    if args.serve or args.phone:
        from .serve import run_server  # builds its own agent on the first run
        public_url = ""
        phone_hub = False
        if args.phone:
            # Tailscale serve forwards the tailnet name to this loopback port:
            # no firewall rule, nothing listening on the Wi-Fi. 8720 keeps
            # clear of the extension's 8712-8719 scan window.
            from .serve_cmds import tailscale_phone
            port = int(args.port or 8720)
            host = str(args.host or "127.0.0.1")
            public_url, hint = tailscale_phone(port)
            if hint:
                ui.info(hint)
        else:
            # a "port"/"host" in godgpt.json is honored unless --port/--host
            # was given on the command line (the flag default must not mask the file)
            port = int(args.port or getattr(cfg, "port", 0) or 8712)
            host = str(args.host or getattr(cfg, "host", "") or "127.0.0.1")
            # every VS Code window's server may host the phone page (8720)
            phone_hub = host in ("127.0.0.1", "localhost", "::1")
        use_tls = bool(args.phone_https) or bool(getattr(cfg, "phone_https", False))
        pair_on = bool(getattr(args, "pairing", False)) or bool(getattr(cfg, "phone_pairing", False))
        ui.info(f"serving on {host}:{port} (Ctrl+C to stop)")
        while True:
            try:
                res = run_server(ctx, host, port, public_url=public_url, phone_hub=phone_hub,
                                 use_tls=use_tls, pairing=pair_on,
                                 pair_port=getattr(args, "pair_port", None))
            except KeyboardInterrupt:
                print()
                return 0
            nxt = (res or {}).get("switch_root")
            if not nxt:
                return 0
            # the phone switched folders: the next server gets that folder's
            # layered config (user < <folder>/godgpt.json < --config), same flags
            cfg = load_config(args.config, overrides, root=nxt)
            cfg.root = nxt
            if args.yes and not args.safety:
                cfg.safety = "yolo"
            if args.unattended and not args.safety:
                cfg.safety = "auto"
            ctx = Ctx(cfg, Path(cfg.root).expanduser().resolve(), ui)
            ui.root = ctx.root
            ui.info(f"switched to {ctx.root}")

    if args.unattended:
        try:
            agent = Agent(ctx, unattended=True)
        except TypeError:  # agent.py predates the unattended kwarg
            agent = Agent(ctx)
        if args.continue_:
            block = _continue_block(cfg)
            if block:
                agent.inject(block)
                ui.note(f"previous session reloaded ({block.count(chr(10))} lines)")
        text = " ".join(args.prompt).strip()
        if not text and _stdin_piped():
            try:
                text = sys.stdin.read().strip()
            except OSError:
                text = ""
        if not text:  # REPL-ish start: one message from the human, then the driver takes over
            try:
                text = input(str(C.bold(C.cyan("gpt> ")))).strip()
            except (EOFError, KeyboardInterrupt, RuntimeError):  # RuntimeError: lost sys.stdin
                print()
                text = ""
        if not text:
            ui.error("unattended mode needs a first task (argument, piped stdin, or type one)")
            return 2
        try:
            run_unattended(agent, ui, text, max_turns=args.max_turns, max_minutes=args.max_minutes)
        except KeyboardInterrupt:
            print("unattended: forced exit")
        return 0

    # swarm: the flag wins, else the config default (the REPL's /swarm and the
    # per-chat server switch can still change it mid-session)
    _sw = bool(args.swarm or (getattr(cfg, "swarm", False) and not args.no_swarm))
    agent = Agent(ctx, swarm=_sw)
    if args.continue_:
        block = _continue_block(cfg)
        if block:
            agent.inject(block)
            ui.note(f"previous session reloaded ({block.count(chr(10))} lines)")
        else:
            ui.note("no previous session to continue")

    text = " ".join(args.prompt).strip()
    piped = _stdin_piped()
    if not text and piped:
        try:
            text = sys.stdin.read().strip()
        except OSError:
            text = ""
    if args.print and not text:
        ui.error("no prompt: pass it as an argument or pipe it on stdin")
        return 2
    if args.print or text or piped:
        return _one_shot(ctx, ui, agent, text, cfg)
    return _repl(ctx, agent, ui)
