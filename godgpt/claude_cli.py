"""provider: "claude-cli" — use a Claude Code *subscription* as the model.

GodGPT keeps the agent loop, its own tools and its own history; the `claude`
CLI is used only as a text oracle: we serialize our conversation to its
stdin with `claude -p --output-format stream-json` and parse the reply back.
When the CLI supports `--input-format stream-json` (probed once, cached) the
prompt goes in as ONE stream-json user message, so image parts (read_image,
pasted screenshots) travel as real base64 image blocks next to the text;
older CLIs fall back to plain-text stdin with '[image attached]' placeholders.
Claude Code's own tools, skills, MCP servers and system prompt are left out
(_lean_flags): GodGPT's tools do the acting, and carrying them cost ~16k
tokens on every call. CLIs too old for those flags get --disallowedTools only.

Session continuity comes from the CLI's own memory: first call opens a
session (--session-id <uuid>), later calls send only the messages appended
since the last one (--resume <uuid>). If compaction rewrites history the
fingerprint won't match and we silently open a fresh session with the whole
conversation — never a corrupt resume.

godgpt.json:  {"provider": "claude-cli", "model": "sonnet", ...}
`claude` must be installed and logged in (or GODGPT_CLAUDE_CMD points at it).
Costs count against the subscription, and each call is a subprocess: fine for
the main agent, wasteful for many parallel workers (keep those on Ollama).
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from .llm import Interrupted, ProviderError, Reply, note_claude_window

# Everything Claude Code can do by itself — we want words only. A name list goes
# stale with every CLI release, so it is only the fallback for `--tools ""`.
_DISALLOWED = ("Bash,Edit,Write,MultiEdit,NotebookEditRead,NotebookEdit,Read,Grep,Glob,LS,"
               "WebFetch,WebSearch,Task,TodoWrite,SlashCommand,BashOutput,KillShell,"
               "ExitPlanMode,Agent,PowerShell,Skill,ToolSearch,ListAgents,SendMessage,"
               "Monitor,Workflow,EnterPlanMode,EnterWorktree,ExitWorktree,TaskStop,"
               "TaskOutput,CronCreate,CronDelete,CronList,AskUserQuestion,RemoteTrigger,"
               "ScheduleWakeup,PushNotification")

# Replaces Claude Code's own system prompt. Plain words only: an npm install
# runs through cmd.exe, which would interpret quotes, %, <, > and &.
_SYSTEM = ("You are the language model inside the GodGPT agent. The user message holds "
           "the instructions and the conversation. You have no tools of your own: "
           "write every action as text in the format those instructions define.")

# Sent into the same session after Claude called a tool natively.
_NATIVE_NUDGE = (
    "That tool call was not run: native tool calls do not work here. Write the "
    "next ASSISTANT turn again as plain text, with any action in the text format "
    "the system instructions define.")

# "You've hit your 5-hour limit · resets 4:20am". Not a plain 429, which clears.
_QUOTA_RE = re.compile(r"hit your [\w\- ]*limit|usage limit|out of (?:extra )?(?:usage|credits)"
                       r"|credit balance is too low", re.I)

# Failures that say nothing against the session itself: resume it afterwards.
_KEEP_RE = re.compile(r"API Error: (?:5\d\d|429)|overloaded|rate.?limit|ECONN|ETIMEDOUT"
                      r"|connection (?:refused|reset|error)|timed out|no output within"
                      r"|empty result", re.I)

# Opens a prompt sent after such a failure.
_REPEAT = ("The previous message got no complete reply. The messages below may repeat "
           "it: treat repeated ones as sent once.")

_PREAMBLE = (
    "You are the language model inside the GodGPT agent. GodGPT shows you a "
    "conversation (system instructions, USER turns, your past ASSISTANT turns "
    "and <tool_result> blocks) and you write the next ASSISTANT turn and "
    "nothing else. Claude Code's own tools are disabled and unnecessary: all "
    "actions are written in the text format the system instructions define. "
    "Do not greet, summarise the instructions, or write more than one turn."
)

_IMG_MAX = 8                        # most recent images attached per call
_IMG_MAX_B64 = 5 * 1024 * 1024      # per-image base64 cap; bigger ones stay placeholders
_IMG_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
_HELP: dict = {}                    # claude command -> its --help text ('' = probe failed)


class _NativeCall(ProviderError):
    """Claude called a tool natively, which ends a --max-turns 1 run as an error.
    The session itself is fine and already holds the messages we sent."""


def _exe_argv(cmd: str) -> list:
    exe = shutil.which(cmd) or cmd
    if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
        # "call": cmd /c strips the outer quotes of a line that STARTS with one,
        # which breaks an exe path with spaces once any argument is quoted too
        return [os.environ.get("COMSPEC", "cmd.exe"), "/c", "call", exe]
    return [exe]


def _kill(proc):
    """Kill the CLI and its children. On Windows an npm `claude` is claude.cmd
    run through cmd.exe /c: proc.kill() ends only cmd.exe and leaves node
    running (still billing, pipes held open); taskkill /T takes the tree."""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()                       # fallback / non-Windows
    except OSError:
        pass


def _help_text(cmd) -> str:
    """The CLI's --help, probed once per command and cached; '' if that fails."""
    cmd = str(cmd or "claude")
    if cmd not in _HELP:
        try:
            out = subprocess.run(_exe_argv(cmd) + ["--help"], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
            _HELP[cmd] = (out.stdout or b"").decode("utf-8", "replace")
        except (OSError, subprocess.SubprocessError, ValueError):
            _HELP[cmd] = ""
    return _HELP[cmd]


def stream_input_ok(cmd) -> bool:
    """Does this CLI take `-p --input-format stream-json`? (needed for images).
    Anything odd -> False and the caller keeps the plain-text stdin path."""
    txt = _help_text(cmd)
    return "--input-format" in txt and "stream-json" in txt


def _lean_flags(cmd) -> list:
    """Flags that strip Claude Code down to the bare model, as far as this CLI
    knows them (an unknown flag would fail every call). --safe-mode drops
    CLAUDE.md, hooks and plugins but keeps the user's login and model settings."""
    txt, out = _help_text(cmd), []
    for flag, val in (("--tools", [""]), ("--strict-mcp-config", []),
                      ("--disable-slash-commands", []), ("--safe-mode", []),
                      ("--system-prompt", [_SYSTEM])):
        if re.search(r"^\s*" + flag + r"(?![\w-])", txt, re.M):
            out += [flag] + val
    return out


# System texts by content hash. Per user, not in the project: they hold memory.
_SYS_DIR = Path.home() / ".godgpt" / "claude-system"
_SYS_KEEP_DAYS = 14
_LOG_MAX = 5 * 1024 * 1024          # usage log: one older file is kept beside it


def _system_file_ok(cmd) -> bool:
    """Does this CLI take --system-prompt-file? (--help writes it [-file])."""
    return bool(re.search(r"(?<![\w-])--system-prompt(?:\[-file\]|-file(?![\w-]))",
                          _help_text(cmd)))


def _system_file(content: str) -> str:
    """Path of a file with the preamble and these system instructions, '' if it
    cannot be written. The API caches the system prompt as a prefix of its own,
    so sessions with the same text (workers of one role) share it; inside the
    first user message every session paid for it again."""
    raw = (_PREAMBLE + "\n\nSystem instructions:\n" + content).encode("utf-8", "replace")
    f = _SYS_DIR / (hashlib.sha1(raw).hexdigest() + ".txt")
    try:
        if f.is_file():
            os.utime(f)
            return str(f)
        _SYS_DIR.mkdir(parents=True, exist_ok=True)
        old = time.time() - _SYS_KEEP_DAYS * 86400
        for x in _SYS_DIR.glob("*.txt"):
            try:
                if x.stat().st_mtime < old:
                    x.unlink()
            except OSError:
                pass
        tmp = f.with_name(f"{f.stem}.{uuid.uuid4().hex}.tmp")   # workers start in parallel
        tmp.write_bytes(raw)
        tmp.replace(f)
        return str(f)
    except OSError:
        return str(f) if f.is_file() else ""


# chat thinking level -> `--effort` value (Claude Code has no 'off': lowest effort
# plus MAX_THINKING_TOKENS=0); 'auto' = no flag
_EFFORT = {"off": "low", "low": "low", "medium": "medium", "high": "high", "max": "max"}


def _effort_ok(cmd) -> bool:
    """Does this CLI take `--effort`? (it overrides MAX_THINKING_TOKENS there)."""
    return bool(re.search(r"(?:^|[\s,])--effort(?![\w-])", _help_text(cmd), re.M))


def _image_of(part):
    """(media_type, base64) for an image part the CLI can take, else None
    (disk-copy stubs, non-base64 urls, unsupported types)."""
    from .agent import unstub_part
    part = unstub_part(part)
    if not isinstance(part, dict) or part.get("type") != "image":
        return None
    head, sep, data = str(part.get("data_url") or "").partition(",")
    data = data.strip()
    if not sep or not head.startswith("data:") or ";base64" not in head or not data:
        return None
    mt = head[5:].split(";", 1)[0].strip().lower()
    mt = "image/jpeg" if mt == "image/jpg" else mt
    return (mt, data) if mt in _IMG_TYPES else None


def _error_text(result: dict, err_txt: str = "") -> str:
    """Why an is_error result failed. subtype "success" (or none) says nothing,
    so then: the result text ("Prompt is too long", what overflow recovery looks
    for), else stderr, else 'unknown'. Other subtypes get the result text appended."""
    sub = str(result.get("subtype") or "").strip()
    res = " ".join(str(result.get("result") or "").split())[:500]
    if not sub or sub == "success":
        return res or err_txt or "unknown"
    return f"{sub}: {res}" if res else sub


class ClaudeCliProvider:
    """Same surface as llm.Provider.chat(); no HTTP, native=False (text blocks)."""

    style = "claude"
    native = False
    sees_images = True   # image parts ride as base64 blocks even in text mode (_IMG_MAX)
    auto = False
    downgraded = False

    def __init__(self, ep, cfg):
        self.ep, self.cfg = ep, cfg
        self._sid: str | None = None
        self._sent = 0
        self._fp = ""
        self._last = ""                   # the reply the CLI session already holds
        self._stream_in = False           # this call feeds stream-json (set in chat)
        self._lean: list = []             # _lean_flags of this CLI (set in chat)
        self._sysf = ""                   # this session's system file ('' = in the prompt)
        self._repeat = False              # the last call failed: its messages go again
        self._fails = 0                   # failed calls in a row
        self._store = None                # sidecar file keeping the session (attach_store)
        self._cwd = None                  # the CLI files its sessions per working directory
        self._why = ""                    # why the next session is a fresh one (usage log)
        self._at = 0.0                    # when the last reply landed
        self.usage_log = None             # Ctx.provider_for: file for _log_usage
        self.usage_who: dict = {}         # and whose calls these are

    # -- session bookkeeping ---------------------------------------------------
    @staticmethod
    def _fp_of(body) -> str:
        h = hashlib.sha1()
        for m in body:
            h.update(f"{m['role']}|{m['content']}\x00".encode("utf-8", "replace"))
        return h.hexdigest()

    def reset_session(self, why: str = "history rewritten or cleared"):
        """Forget the resumed CLI session: the next chat() opens a fresh one and
        sends the full message list (the agent calls this after compaction)."""
        self._sid, self._sent, self._fp = None, 0, ""
        self._repeat, self._fails, self._why = False, 0, why
        self._save(False)

    def _log_usage(self, u: dict, fresh: str) -> None:
        """One line per call: what the prompt cache gave and cost, and why a new
        session was opened. Numbers only, no message text. Never raises."""
        now, last, self._at = time.time(), self._at, time.time()
        if self.usage_log is None:
            return
        row = {"ts": round(now), **self.usage_who, "model": str(self.ep.model or ""),
               "read": int(u.get("cache_read_input_tokens") or 0),
               "write": int(u.get("cache_creation_input_tokens") or 0),
               "uncached": int(u.get("input_tokens") or 0),
               "out": int(u.get("output_tokens") or 0)}
        if last:
            row["idle_min"] = round((now - last) / 60, 1)
        if fresh:
            row["fresh"] = fresh
        f = Path(self.usage_log)
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            if f.exists() and f.stat().st_size > _LOG_MAX:
                f.replace(f.with_name(f.name + ".old"))
            with f.open("a", encoding="utf-8") as h:
                h.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def attach_store(self, session_file, root) -> None:
        """Keep this chat's CLI session across a server restart, in
        <session stem>.claude.json. Without it every restart sent the whole
        history into a new session, all of it a cache write."""
        self._store = session_file.with_name(session_file.stem + ".claude.json")
        self._cwd = os.path.abspath(str(root or "."))

    def _load_store(self) -> dict:
        try:
            data = json.loads(self._store.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, keep: bool, busy: bool = False) -> None:
        """Store this model's session (keep) or forget it. busy = a call is
        running: if we die now, the CLI session may already hold messages that
        got no reply, and the next call says so (_REPEAT)."""
        if self._store is None:
            return
        data, key = self._load_store(), str(self.ep.model or "")
        if data.pop(key, None) is None and not keep:
            return
        if keep:
            data[key] = {"sid": self._sid, "sent": self._sent, "fp": self._fp,
                         "last": self._last, "cwd": self._cwd, "busy": busy,
                         "sys": self._sysf}
        tmp = self._store.with_name(self._store.name + ".tmp")
        try:
            self._store.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._store)
        except OSError:
            try:
                self._store.unlink()      # no entry is safe, a stale one is not
            except OSError:
                pass

    def _restore(self, body) -> bool:
        """Adopt the stored session if it holds exactly the start of `body` and
        the reply to it follows."""
        if self._store is None:
            return False
        st = self._load_store().get(str(self.ep.model or ""))
        if not isinstance(st, dict) or st.get("cwd") != self._cwd:
            return False
        sid, n = st.get("sid"), st.get("sent")
        if not (isinstance(sid, str) and sid and isinstance(n, int) and 0 < n < len(body)):
            return False
        if body[n]["role"] != "assistant" or self._fp_of(body[:n]) != st.get("fp"):
            return False
        sysf = str(st.get("sys") or "")
        if sysf and not os.path.isfile(sysf):
            return False
        self._sid, self._sent, self._fp, self._sysf = sid, n, st["fp"], sysf
        self._last = str(st.get("last") or "")
        self._repeat = bool(st.get("busy"))
        return True

    def _plan(self, wired):
        """(system_or_None, messages_to_send); None system = resume incrementally."""
        body = [m for m in wired if m["role"] != "system"]
        if self._sid and len(body) >= self._sent and \
                self._fp_of(body[:self._sent]) == self._fp:
            return None, body[self._sent:]
        if not self._sid and self._restore(body):
            return None, body[self._sent:]
        if self._sid and self._sent:
            self._why = "a message already sent has changed"
        elif not self._why:
            self._why = ("new conversation" if not any(m["role"] == "assistant" for m in body)
                         else "no stored session matches")
        sysm = next((m for m in wired if m["role"] == "system"), None)
        self._sid, self._sent, self._fp = str(uuid.uuid4()), 0, ""
        self._repeat, self._sysf = False, ""
        return sysm, body

    def _prompt_text(self, sysm, body) -> str:
        resume = self._sent > 0           # the session already holds the preamble
        if resume:
            chunks = [_REPEAT] if self._repeat else []
        else:
            chunks = [] if self._sysf else [_PREAMBLE]
        if sysm is not None:
            chunks.append("System instructions:\n" + str(sysm["content"]))
        if body:
            chunks.append("New messages (you write the next ASSISTANT turn):" if resume else
                          "Conversation so far (you write the next ASSISTANT turn):")
            for m in body:
                role = {"user": "USER", "assistant": "ASSISTANT", "tool": "TOOL_RESULT"}.get(m["role"], m["role"].upper())
                chunks.append(f"{role}:\n{m['content']}")
        return "\n\n".join(chunks)

    def _stream_line(self, sysm, body, src, prompt=None) -> tuple[str, int]:
        """One stream-json user message: the same prompt text as the text path
        plus base64 image blocks for images in the messages sent THIS call.
        src[i] is the original message behind body[i] (wire_prompt is 1:1).
        `prompt` replaces the prompt text."""
        found = []                        # (body idx, part idx, media_type, b64)
        for i, m in enumerate(src):
            c = m.get("content")
            if not isinstance(c, list):
                continue
            for j, p in enumerate(c):
                if isinstance(p, dict) and p.get("type") == "image":
                    img = _image_of(p)
                    if img and len(img[1]) <= _IMG_MAX_B64:
                        found.append((i, j) + img)
        found = found[-_IMG_MAX:]
        if found:
            labels = {(f[0], f[1]): n for n, f in enumerate(found, 1)}
            body = list(body)
            for i in sorted({f[0] for f in found}):
                m, parts = src[i], []
                for j, p in enumerate(m["content"]):   # mirrors llm._text_of
                    if not isinstance(p, dict):
                        continue
                    if p.get("type") == "text":
                        parts.append(p.get("text", ""))
                    elif p.get("type") == "image":
                        n = labels.get((i, j))
                        parts.append(f"[image attached: see image {n} below]" if n
                                     else "[image attached]")
                text = "\n".join(parts)
                if m["role"] == "tool":           # mirrors llm.wire_prompt
                    text = f'<tool_result name="{m.get("name", "tool")}">\n{text}\n</tool_result>'
                body[i] = dict(body[i], content=text)
        content = [{"type": "text", "text": prompt or self._prompt_text(sysm, body)}]
        for _, _, mt, data in found:
            content.append({"type": "image",
                            "source": {"type": "base64", "media_type": mt, "data": data}})
        line = json.dumps({"type": "user", "message": {"role": "user", "content": content}},
                          ensure_ascii=False)
        return line + "\n", len(found)

    # -- process ---------------------------------------------------------------
    def _argv(self, resume: bool):
        if resume and not self._sid:
            raise ProviderError(
                "claude CLI: no session id to resume — the CLI never confirmed a "
                "session for this conversation; start a new one")
        argv = _exe_argv(str(self.cfg.claude_command or "claude"))
        argv += ["-p", "--output-format", "stream-json", "--verbose",
                 "--max-turns", "1", "--disallowedTools", _DISALLOWED]
        lean = list(self._lean)
        if self._sysf:
            # the same file on every resume: another system prompt would throw
            # away the cache of the whole conversation
            if "--system-prompt" in lean:
                i = lean.index("--system-prompt")
                del lean[i:i + 2]
            lean += ["--system-prompt-file", self._sysf]
        argv += lean
        if resume:
            argv += ["--resume", self._sid]
        else:
            argv += ["--session-id", self._sid]
        model = str(self.ep.model or "").strip()
        if model and model not in ("default", "claude"):
            argv += ["--model", model]
        if self._stream_in:
            argv += ["--input-format", "stream-json"]
        eff = self._effort()
        if eff:
            argv += ["--effort", eff]
        return argv

    def _effort(self):
        """The `--effort` value for this chat's level, None for 'auto' or a CLI
        without the flag (the level is checked first: auto never probes --help)."""
        from .llm import think_for
        eff = _EFFORT.get(think_for(self))
        return eff if eff and _effort_ok(self.cfg.claude_command) else None

    def _env(self):
        """The CLI's environment for this chat's thinking level; 'auto' = None, the
        inherited environment as before. off: MAX_THINKING_TOKENS=0. Other levels:
        the --effort flag carries them, so an inherited MAX_THINKING_TOKENS is
        dropped; a CLI without --effort gets the token table (low=4000..max=63999).
        An inherited CLAUDE_CODE_EFFORT_LEVEL would beat both, so it is dropped."""
        from .llm import CLAUDE_THINK_TOKENS, think_for
        lv = think_for(self)
        n = CLAUDE_THINK_TOKENS.get(lv)
        if n is None:
            return None
        env = {k: v for k, v in os.environ.items() if k.upper() != "CLAUDE_CODE_EFFORT_LEVEL"}
        if lv != "off" and self._effort():
            env = {k: v for k, v in env.items() if k.upper() != "MAX_THINKING_TOKENS"}
        else:
            env["MAX_THINKING_TOKENS"] = str(n)
        return env


    def _run_proc(self, prompt: str, on_delta, interrupt, on_reasoning=None) -> tuple[str, dict, int, int]:
        try:
            proc = subprocess.Popen(self._argv(resume=self._sent > 0), stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    cwd=self._cwd, env=self._env())
        except OSError as e:
            raise ProviderError(
                f"cannot start Claude CLI ({self.cfg.claude_command!r}): {e} — "
                "install Claude Code or set claude_command / GODGPT_CLAUDE_CMD")
        errs: list[str] = []

        def drain():
            try:
                errs.append(proc.stderr.read().decode("utf-8", "replace"))
            except Exception:
                pass

        err_t = threading.Thread(target=drain, daemon=True)
        err_t.start()

        # stdin on its own thread: a full-resend prompt can be hundreds of KB,
        # and a CLI that writes --verbose output BEFORE draining stdin fills
        # both pipes — a main-thread write() then deadlocks forever.
        def feed():
            try:
                proc.stdin.write(prompt.encode("utf-8"))
            except OSError:
                pass                      # CLI died early: the reader reports it
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

        threading.Thread(target=feed, daemon=True).start()

        # stdout on its own thread into a queue: `for raw in proc.stdout`
        # blocks in readline, so the deadline/interrupt checks below could
        # never fire while the CLI was silent (expired auth, network stall).
        lines: queue.Queue = queue.Queue()

        def rd():
            try:
                for raw in proc.stdout:
                    lines.put(raw)
            except Exception:
                pass
            finally:
                lines.put(None)           # EOF sentinel

        threading.Thread(target=rd, daemon=True).start()

        text_parts, result, native = [], None, ""
        deadline = time.monotonic() + self.cfg.request_timeout
        while True:
            try:
                raw = lines.get(timeout=min(0.5, max(0.05, deadline - time.monotonic())))
            except queue.Empty:
                if interrupt is not None and interrupt.is_set():
                    _kill(proc)
                    raise Interrupted()
                if time.monotonic() > deadline:
                    _kill(proc)
                    raise ProviderError(
                        f"claude CLI: no output within {self.cfg.request_timeout:.0f}s")
                continue
            if raw is None:
                break                     # stdout closed
            # inter-arrival budget: a long streaming answer is fine, silence is not
            deadline = time.monotonic() + self.cfg.request_timeout
            if interrupt is not None and interrupt.is_set():
                _kill(proc)
                raise Interrupted()
            line = raw.decode("utf-8", "replace").strip()
            if not line or not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            t = ev.get("type")
            if t == "assistant":
                for blk in (ev.get("message") or {}).get("content") or []:
                    if not isinstance(blk, dict):
                        continue            # unexpected envelope shape: skip, never crash
                    if blk.get("type") == "thinking" and blk.get("thinking"):
                        if on_reasoning:
                            on_reasoning(blk["thinking"])
                    elif blk.get("type") == "text" and blk.get("text"):
                        text_parts.append(blk["text"])
                        if on_delta:
                            on_delta(blk["text"])
                    elif blk.get("type") == "tool_use":
                        native = str(blk.get("name") or "?")
            elif t == "result":
                result = ev
        try:
            rc = proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            _kill(proc)
            rc = -1
        err_t.join(timeout=1.0)           # the drain thread usually lags stdout
        err_txt = " ".join("".join(errs).split())[-500:]
        if result is None:
            why = err_txt or f"exit code {rc}"
            if rc != 0 and "invalid uuid" in why.lower():
                # session got lost (fresh machine / cleared state): full resend
                self._sent = 0
            raise ProviderError(f"claude CLI produced no result ({why})")
        if result.get("is_error"):
            # was subtype-first: is_error + subtype "success" hid the real reason
            why = "claude CLI error: " + _error_text(result, err_txt)
            if native and result.get("subtype") == "error_max_turns":
                raise _NativeCall(f"{why} (Claude called the tool {native} natively)")
            err = ProviderError(why)
            err.quota = bool(_QUOTA_RE.search(why))
            raise err
        sid_out = str(result.get("session_id") or "")
        if sid_out and sid_out != self._sid:
            # the CLI renamed/replaced the session (e.g. resume silently opened
            # a new one): follow it, or the next --resume dies on a stale id
            self._sid = sid_out
        note_claude_window(self.ep.model, result.get("modelUsage"))
        u = result.get("usage") or {}
        pt, ct = self._usage_totals(u)
        final = str(result.get("result") or "")
        if not final:
            final = "\n".join(text_parts)
        return final, u, pt, ct

    # -- public --------------------------------------------------------------------
    @staticmethod
    def _usage_totals(u: dict) -> tuple[int, int]:
        """(prompt, completion) from a CLI usage block. With prompt caching the
        bulk of the prompt lands in the cache_* fields and input_tokens is only
        the uncached sliver — sum all three or prompt counts read as ~6."""
        prompt = (int(u.get("input_tokens") or 0)
                  + int(u.get("cache_read_input_tokens") or 0)
                  + int(u.get("cache_creation_input_tokens") or 0))
        return prompt, int(u.get("output_tokens") or 0)

    def chat(self, msgs, tools=(), *, model=None, temperature=None, on_delta=None,
             interrupt=None, use_tools=None, on_reasoning=None) -> Reply:
        from .llm import wire_prompt
        if interrupt is not None and interrupt.is_set():
            raise Interrupted()
        wired = wire_prompt(msgs)
        sysm, body = self._plan(wired)
        if not body:
            raise ProviderError("claude-cli: empty conversation to send")
        if (sysm is None and len(body) > 1 and body[0]["role"] == "assistant"
                and body[0]["content"].strip() == self._last):
            body = body[1:]               # its own last reply: the session has it
        self._stream_in = stream_input_ok(self.cfg.claude_command)
        self._lean = _lean_flags(self.cfg.claude_command)
        if sysm is not None and _system_file_ok(self.cfg.claude_command):
            self._sysf = _system_file(str(sysm["content"]))
            if self._sysf:
                sysm = None               # not in the prompt as well
        elif self._sysf:
            try:
                os.utime(self._sysf)      # in use: _system_file must not expire it
            except OSError:
                pass
        if self._stream_in:
            src = [m for m in msgs if m["role"] != "system"]   # 1:1 with wired non-system
            payload, _ = self._stream_line(sysm, body, src[len(src) - len(body):])
        else:
            payload = self._prompt_text(sysm, body)
        resume = self._sent > 0
        before = (self._sid, self._sent, self._fp) if resume else None
        fresh = "" if resume else self._why
        self._save(resume, busy=True)
        think: list[str] = []             # display only: never sent back, not in _fp/_last

        def on_think(t):
            think.append(str(t))
            if on_reasoning:
                on_reasoning(t)

        try:
            try:
                text, usage, pt, ct = self._run_proc(payload, on_delta, interrupt, on_think)
            except _NativeCall:
                # ask again inside the same session (all of it cached) instead of
                # resending the whole conversation in a new one; once per call
                resume, self._sent = True, max(1, self._sent)     # _sent > 0 = --resume
                nudge = (self._stream_line(None, [], [], _NATIVE_NUDGE)[0]
                         if self._stream_in else _NATIVE_NUDGE)
                text, usage, pt, ct = self._run_proc(nudge, on_delta, interrupt, on_think)
            if not text.strip():
                # The CLI exited 0 with an empty result — a transient glitch (rate
                # blip, truncated stream). Raise so the agent loop's built-in retry
                # fires; accepting it would end the turn with "(no response)".
                raise ProviderError("claude CLI returned an empty result (retrying)")
        except BaseException as e:
            self._fails += 1
            if before and self._fails < 4 and (
                    isinstance(e, Interrupted) or getattr(e, "quota", False)
                    or (isinstance(e, ProviderError) and _KEEP_RE.search(str(e)))):
                # The CLI may already have appended these messages, so the next
                # call can send them twice and says so (_REPEAT). That costs one
                # step; a fresh session costs the whole history again.
                self._sid, self._sent, self._fp = before
                self._repeat = True
            elif resume:
                # the session itself may be the problem
                self.reset_session("error: " + " ".join(str(e).split())[:160])
            raise
        # only remember what was sent once the reply landed
        base = [m for m in wired if m["role"] != "system"]
        self._sent, self._fp = len(base), self._fp_of(base)
        self._last = text.strip()
        self._repeat, self._fails = False, 0
        self._save(True)
        self._why = ""
        self._log_usage(usage, fresh)
        rep = Reply(text=text.strip(), reasoning="\n\n".join(think))
        rep.prompt_tokens, rep.completion_tokens = pt, ct
        return rep


def cli_models(ep, cfg):
    """list_models() answer for this provider: the CLI accepts aliases.
    Never spawns the CLI; when a cfg is supplied and the provider is still
    opt-in-off, say so instead of pretending the aliases are usable."""
    if cfg is not None and not getattr(cfg, "claude_enabled", False):
        raise ProviderError(
            "claude-cli is disabled — enable 'claude-cli enabled' in Settings to "
            "launch the Claude Code CLI (it uses your subscription quota)")
    return ["sonnet", "opus", "haiku", "best"]
