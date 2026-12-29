"""The agent loop: build messages, call the model, run its tool calls.

self.msgs is the CANONICAL history from llm.py (user / assistant / tool),
never holding the system message: the system prompt is rebuilt on every
provider call, because its format half depends on whether the provider is
still on native function-calling or has been downgraded to text blocks.

A run() is one user turn: model call -> tool calls -> results, repeated
until the model answers in plain text, or we hit the step limit, an
interrupt, or a provider error. Small-model resilience lives here: one
retry per call, up to 3 "your JSON didn't parse" corrections per turn,
auto-downgrade when a native server starts answering with text blocks,
and context compaction from the summarizer role when we near the window.
"""
from __future__ import annotations

import itertools
import json
import os
import random
import re
import threading
import time
from pathlib import Path

from . import hooks, llm, prompt, redact
from .tools import CALL_ID, CORE_TOOLS as _CORE_TOOLS, Tool, default_registry

# Text-mode tool-call ids must be unique across turns, agents and restarts
# (the shared /api/tool/bg set and sanitize_pairs key on them): a per-process
# random tag plus a process-wide counter, e.g. 'p3fa9_17'.
_PCALL_TAG = os.urandom(2).hex()
_PCALL_SEQ = itertools.count(1)
_PCALL_ID = re.compile(r"p[0-9a-f]{4}_\d+")     # an id made that way, by any process

# Exact texts the model and the user see — kept in one place.
PLAN_MSG = ("PLAN MODE is on: this session is read-only, write/shell/media "
              "tools are refused. Do not retry them. Research the problem, use "
              "todo to lay out a plan, and present the full plan as your final "
              "answer — the user toggles /plan off to let you implement it.")
DENIED_MSG = ("PERMISSION DENIED by the user. Do not retry it; "
              "ask the user why or take a read-only path.")
NUDGE_MSG = ("(system note) several steps in without a todo plan — for multi-step "
             "jobs post the plan with the todo tool now; ignore if single-step.")
WARN_MSG = ("(system note) one tool block in your last message could not be parsed "
            "and was skipped; if it mattered, send it again as strict JSON.")
# Appended to the history when plan mode changes, never put in the system prompt:
# that would make the server read everything again, and a resumed Claude session
# keeps the system prompt it started with (it never heard that plan mode ended).
PLAN_NOTE = "(system note) PLAN MODE is "
PLAN_ON = (PLAN_NOTE + "ON: only read-only tools work; gather facts and finish with a "
           "concrete step-by-step plan (files, changes, risks) for the user to approve.")
PLAN_OFF = PLAN_NOTE + "OFF: all tools work again; you may make changes."
MEM_NOTE = "(system note) Project memory changed:"
COMPACT_SYSTEM = ("Compress an agent transcript to terse bullets: decisions, files "
                  "touched (paths), facts learned, unfinished tasks. Under 220 words. "
                  "No preamble.")
LOOP_NOTE = ("(system note) your last several tool calls all failed — you are looping. "
             "Do NOT repeat them. Re-read the error, inspect the actual state with one "
             "read call, then either change approach or tell the user what is blocking you.")
LOOP_NOTE_WORKER = ("(system note) repeated failures with a hard step limit left: stop "
                    "now and report what you found plus exactly what failed and why.")
REPEAT_NOTE = ("(system note) you repeated the exact same tool call(s) with the exact "
               "same result several steps in a row — you are looping. Do NOT repeat "
               "them: change approach, or if the state genuinely never changes, tell "
               "the user what you are waiting for instead of polling again.")
REPEAT_NOTE_WORKER = ("(system note) same tool call, same result, three steps in a "
                      "row: do NOT poll again — finish with what you have or report "
                      "exactly what you are waiting for.")


def _args_key(args) -> str:
    """Stable short fingerprint of a call's args, for repeat detection."""
    try:
        return json.dumps(args or {}, sort_keys=True, ensure_ascii=False)[:200]
    except (TypeError, ValueError):
        return str(args)[:200]



def _result_limit(cfg, name: str) -> int:
    """Per-tool result budget: tool_result_chars[name] overrides max_result_chars."""
    over = getattr(cfg, "tool_result_chars", None) or {}
    try:
        return int(over.get(name, cfg.max_result_chars))
    except (TypeError, ValueError):
        return int(cfg.max_result_chars)


# Statuses where the server is merely busy/restarting: backing off and
# trying again beats failing the run (and beats hammering a 429).
RETRY_STATUSES = (429, 502, 503, 504)


def _retry_delay(err, attempt: int):
    """Seconds to wait before retry #attempt (1-based) of a ProviderError,
    or None if this error must not be retried. Pure so the selftest can pin
    the policy; honors the server's Retry-After, else grows 2s per attempt,
    capped at 30s so a bogus header can't stall the run."""
    status = getattr(err, "status", None)
    if status is None and not getattr(err, "transient", False):
        return None        # not a retryable error
    if status is not None and status not in RETRY_STATUSES:
        return None
    if attempt > 2:
        return None
    ra = getattr(err, "retry_after", None)
    if ra is not None:
        try:
            return min(30.0, max(0.0, float(ra)))
        except (TypeError, ValueError):
            pass
    return min(30.0, 2.0 * attempt)


def _trunc(s: str, limit: int) -> str:
    """Clamp a tool result to `limit` chars: 70% head + 20% tail around a marker
    that teaches the model to narrow the request instead of re-asking bigger."""
    if limit <= 0 or len(s) <= limit:
        return s
    head, tail = int(limit * 0.7), int(limit * 0.2)
    if tail <= 0:
        tail = 0                       # s[-0:] would return the WHOLE string
    dropped = len(s) - head - tail
    marker = ("\n...[" + f"{dropped} chars truncated — narrow the request, "
              "e.g. read_file offset=... or a smaller limit]...\n")
    return s[:head] + marker + (s[-tail:] if tail else "")


# -- session persistence -------------------------------------------------------
# <root>/.godgpt/session.jsonl is a snapshot of the main agent's canonical
# history, rewritten every step. A server restart then loses nothing: serve
# hydrates the fresh Agent from this file (cfg.resume_session).
_CHAT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{0,31}$")


def session_path(cfg) -> Path:
    # cfg may be a Config or a Ctx: the agent passes its Ctx so the file
    # follows ctx.root even when cfg.root is still the default "." (selftests
    # and bench tasks run in temp roots and must never touch the cwd's file).
    root = Path(getattr(cfg, "root", ".") or ".")
    # Parallel server chats: Ctx.session_name routes one conversation per chat
    # to .godgpt/session-<name>.jsonl. Empty keeps the classic session.jsonl
    # that the CLI and the server's main chat share. The name becomes part of a
    # path, so it is validated instead of trusted.
    name = str(getattr(cfg, "session_name", "") or "")
    if not name:
        return root / ".godgpt" / "session.jsonl"
    if not _CHAT_NAME_RE.match(name):
        raise ValueError(f"bad session name: {name!r}")
    return root / ".godgpt" / f"session-{name}.jsonl"


IMAGE_STUB = "[image bytes omitted from the disk copy]"


_IMG_FILE_RE = re.compile(r"[0-9a-f]{40}\.(?:png|jpg|gif|webp)")
_IMG_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/jpg": "jpg",
            "image/gif": "gif", "image/webp": "webp"}
_IMG_FILE_MAX = 20 * 1024 * 1024


def _save_image(data_url: str, img_dir) -> tuple:
    """(file name, mime) of the image's bytes in img_dir (content-addressed,
    written once), or ('', '') when it is not a base64 image we can keep."""
    import base64
    import hashlib
    head, sep, data = data_url.partition(",")
    mime = head[5:].split(";", 1)[0].strip().lower()
    ext = _IMG_EXT.get(mime)
    if not sep or ";base64" not in head or not ext or IMAGE_STUB in data:
        return "", ""
    try:
        raw = base64.b64decode(data.strip(), validate=False)
    except ValueError:
        return "", ""
    if not raw or len(raw) > _IMG_FILE_MAX:
        return "", ""
    name = f"{hashlib.sha1(raw).hexdigest()}.{ext}"
    try:
        d = Path(img_dir)
        f = d / name
        if not f.exists():
            d.mkdir(parents=True, exist_ok=True)
            tmp = d / (name + ".tmp")
            tmp.write_bytes(raw)
            tmp.replace(f)
    except OSError:
        return "", ""
    return name, ("image/jpeg" if mime == "image/jpg" else mime)


def image_url(name) -> str:
    """Where a chat page loads a kept image from (serve.py); '' for a name
    that is not one of ours."""
    name = str(name or "")
    return f"/api/image/{name}" if _IMG_FILE_RE.fullmatch(name) else ""


def kept_image(cfg, name) -> tuple:
    """(bytes, mime) of an image kept beside this chat's session, or (None, '')."""
    name = str(name or "")
    if not _IMG_FILE_RE.fullmatch(name):     # a content hash: never a path
        return None, ""
    try:
        f = session_path(cfg).parent / "images" / name
        if f.stat().st_size > _IMG_FILE_MAX:
            return None, ""
        raw = f.read_bytes()
    except OSError:
        return None, ""
    ext = name.rsplit(".", 1)[1]
    return raw, "image/jpeg" if ext == "jpg" else f"image/{ext}"


def _restore_part(part, img_dir):
    """A stub whose bytes were kept in img_dir becomes the real image again."""
    if not is_image_stub(part) or img_dir is None:
        return part
    name, mime = str(part.get("file") or ""), str(part.get("mime") or "")
    if not _IMG_FILE_RE.fullmatch(name) or mime not in ("image/png", "image/jpeg", "image/gif", "image/webp"):
        return part
    import base64
    try:
        f = Path(img_dir) / name
        if f.stat().st_size > _IMG_FILE_MAX:
            return part
        raw = f.read_bytes()
    except OSError:
        return part
    p = dict(part)
    p["data_url"] = f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")
    return p


def _scrub_part(part, img_dir=None):
    """Image payloads would bloat the on-disk session by MBs per photo: the
    line keeps a stub. With img_dir the bytes are kept beside it
    (.godgpt/images/<sha1>.<ext>) so a reload or a restart sees the image
    again instead of a '[... was attached here]' note."""
    if (isinstance(part, dict) and isinstance(part.get("data_url"), str)
            and part["data_url"].startswith("data:")):
        p = dict(part)
        if img_dir is not None and part.get("type") == "image":
            name, mime = _save_image(part["data_url"], img_dir)
            if name:
                p["file"], p["mime"] = name, mime
        p["data_url"] = "data:image/png;base64," + IMAGE_STUB
        return p
    return part


def is_image_stub(part) -> bool:
    return (isinstance(part, dict) and part.get("type") == "image"
            and IMAGE_STUB in str(part.get("data_url") or ""))


def unstub_part(part):
    """A stubbed image read back from disk must never reach a provider as an
    image: the stub is not base64 and the server rejects the whole request
    ("Non-base64 digit found"), so every turn after a restart would fail."""
    if is_image_stub(part):
        name = part.get("name") or "image"
        return {"type": "text", "text": f"[{name} was attached here; its bytes were not kept "
                                        "across the restart — ask for it again if you need to see it]"}
    return part


def _msg_line(m, img_dir=None) -> str:
    m = dict(m)
    c = m.get("content")
    if isinstance(c, list):
        m["content"] = [_scrub_part(x, img_dir) for x in c]
    return json.dumps(m, ensure_ascii=False) + "\n"


def persist_msgs(cfg, msgs: list, prev_n: int = 0) -> int:
    """Write the session snapshot; returns how many messages are now on disk
    (0 on failure — the caller then rewrites in full next time).

    Fast path: histories only grow between compactions, so when the caller
    says the file already holds the first prev_n messages we just append the
    tail instead of rewriting the whole file every step (that was O(n²)).
    Each line is a complete JSON record and load_msgs skips a torn tail, so
    a crash mid-append loses at most the last partial line."""
    try:
        p = session_path(cfg)
        p.parent.mkdir(parents=True, exist_ok=True)
        imgs = p.parent / "images"
        if 0 < prev_n <= len(msgs) and p.exists():
            with p.open("ab+") as f:  # binary: text-mode forbids relative seeks
                f.seek(0, 2)
                if f.tell() > 0:  # a crash can leave a torn last line — don't glue onto it
                    f.seek(-1, 1)
                    if f.read(1) != b"\n":
                        f.write(b"\n")
                for m in msgs[prev_n:]:
                    f.write(_msg_line(m, imgs).encode("utf-8"))
            return len(msgs)
        tmp = p.with_name(p.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            for m in msgs:
                f.write(_msg_line(m, imgs))
        tmp.replace(p)  # atomic: a crash never leaves half a history behind
        return len(msgs)
    except (OSError, TypeError, ValueError):
        return 0  # persistence is a convenience — a run must never die over it


def load_msgs(cfg, restore: bool = True) -> list:
    return _load_file(session_path(cfg), restore)


def _load_file(path: Path, restore: bool = True) -> list:
    """Session messages from a jsonl file. restore=True (the agent hydrating
    its own history) brings kept image bytes back as real images; a view
    (history replay rows, last-reply text) passes False and keeps the disk
    stub, so it never base64-inflates every kept image just to draw a chip."""
    out = []
    try:
        # errors='replace': a crash can cut a line mid-multibyte-UTF8 and a
        # strict decode would raise UnicodeDecodeError (not OSError), bricking
        # every load — the torn line fails json.loads and is skipped anyway.
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    # sessions saved before redact.py may hold keys: <root>/.godgpt/<file>
    root = path.parent.parent
    for anc in path.parents:          # nearest .godgpt ancestor wins, so a
        if anc.name == ".godgpt":     # deeper layout still finds the real root
            root = anc.parent
            break
    raw = redact.mask(raw, root).splitlines()
    for ln in raw:
        ln = ln.strip()
        if not ln:
            continue
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("role"):
            if restore and isinstance(d.get("content"), list):
                # kept bytes come back as the real image; a stub without them
                # (older sessions) stays the text note
                d["content"] = [unstub_part(_restore_part(x, path.parent / "images"))
                                for x in d["content"]]
            out.append(d)
    return out


def sanitize_pairs(msgs: list) -> list:
    """Crash-safe tool_call/tool_result pairing for restored histories.

    A crash can persist an assistant message with tool_calls but none of
    the tool results (they are pushed after each call finishes). Strict
    OpenAI-compatible servers then 400 EVERY later request — the chat is
    bricked until someone deletes the session file by hand. Give each
    orphaned call a synthetic result so the history stays wire-valid."""
    have = {m.get("tool_call_id") for m in msgs if m.get("role") == "tool"}
    out: list = []
    # also drop orphaned tool RESULTS whose assistant turn is gone (a compaction
    # or a hand-edited session file can split a pair the other way — strict
    # servers 400 on a tool message with no preceding tool_calls)
    call_ids = {t.get("id") for m in msgs if m.get("role") == "assistant"
                and m.get("tool_calls") for t in m["tool_calls"] if isinstance(t, dict)}
    for m in msgs:
        if m.get("role") == "tool" and m.get("tool_call_id") not in call_ids:
            continue
        out.append(m)
        if m.get("role") == "assistant" and m.get("tool_calls"):
            for t in m["tool_calls"]:
                tid = t.get("id") if isinstance(t, dict) else None
                if tid and tid not in have:
                    out.append({"role": "tool", "tool_call_id": tid,
                                "name": str(t.get("name") or ""),
                                "content": "[no result recorded — the run was "
                                          "interrupted before this tool finished]"})
    return out


# -- past sessions ---------------------------------------------------------------
# "New session" archives session.jsonl as session-YYYYmmdd-HHMMSS.jsonl next
# to it; these helpers list those archives and swap one back in.
_ARCHIVE_RE = re.compile(r"^session-\d{8}-\d{6}(?:-\d+)?\.jsonl$")


def _title_of(text: str) -> str:
    """A human title from the first user message: drop injected preambles
    (RAG knowledge, rescued-context digests) and keep the user's own words."""
    t = str(text or "").strip()
    if t.startswith("[") and "\n\n" in t:
        t = t.split("\n\n", 1)[1].strip()
    if t.startswith("USER:"):
        t = t[5:].split("\n", 1)[0]
    t = " ".join(t.split())
    return (t[:90] + "…") if len(t) > 90 else t


def _session_info(p: Path, current: bool) -> dict:
    n, title, last = 0, "", ""
    try:
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                if not ln.strip():
                    continue
                n += 1
                if '"role": "user"' not in ln[:40]:
                    continue
                try:
                    m = json.loads(ln)
                except ValueError:
                    continue
                txt = llm._text_of(m.get("content"))
                if not txt.strip() or txt.startswith(("[Summary of steps", "[stopped")):
                    continue
                if not title:
                    title = _title_of(txt)
                last = txt
        st = p.stat()
    except OSError:
        return {}
    return {"name": p.name, "current": current, "messages": n,
            "title": title or "(no messages)", "last": _title_of(last) if last else "",
            "mtime": int(st.st_mtime), "bytes": st.st_size}


def list_sessions(cfg) -> list:
    """The live session first, then archives newest first."""
    cur = session_path(cfg)
    out = []
    if cur.exists():
        info = _session_info(cur, True)
        if info and info["messages"]:
            out.append(info)
    try:
        archives = [p for p in cur.parent.iterdir() if _ARCHIVE_RE.match(p.name)]
    except OSError:
        archives = []
    for p in sorted(archives, key=lambda q: q.stat().st_mtime, reverse=True):
        info = _session_info(p, False)
        if info:
            out.append(info)
    return out


def _retry_fs(op) -> None:
    """Run an unlink/replace with a brief retry: Windows AV/indexer can hold a
    session file for a moment (rag.py's rotation idiom) — a transient lock
    must not 500 /clear or a session switch."""
    for _try in range(3):
        try:
            return op()
        except OSError:
            time.sleep(0.05)
    return op()  # still locked: raise so the caller reports the real failure


def archive_session(cfg) -> str:
    """Move session.jsonl aside under a unique timestamped name; returns the
    new path ('' when there was nothing worth keeping)."""
    p = session_path(cfg)
    if not p.exists():
        return ""
    if p.stat().st_size == 0:
        _retry_fs(p.unlink)
        return ""
    base = time.strftime("session-%Y%m%d-%H%M%S")
    # Reserve the name with O_EXCL, then move onto the reservation: two godgpt
    # processes archiving in the same second can never pick the same file.
    # (os.rename alone is no collision check: POSIX silently overwrites.)
    for i in range(101):
        dest = p.with_name((base if i == 0 else f"{base}-{i}") + ".jsonl")
        try:
            os.close(os.open(str(dest), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except FileExistsError:
            continue
        try:
            _retry_fs(lambda: os.replace(str(p), str(dest)))
        except OSError:
            try:
                dest.unlink()        # our empty reservation, nothing was moved
            except OSError:
                pass
            raise
        return str(dest)
    raise FileExistsError(f"no free archive name for {base}")


def open_session(cfg, name: str) -> tuple[list, str]:
    """Make archive `name` the live session: the current one is archived
    first (nothing is ever lost), then the chosen file takes its place.
    Returns (messages, archived_path). Raises ValueError on a bad name."""
    name = str(name or "")
    if not _ARCHIVE_RE.match(name):
        raise ValueError(f"not a session archive: {name!r}")
    src = session_path(cfg).with_name(name)
    if not src.exists():
        raise ValueError(f"no such session: {name}")
    archived = archive_session(cfg)
    try:
        _retry_fs(lambda: os.replace(str(src), str(session_path(cfg))))
    except OSError:
        # the live session is already archived; if the swap still fails,
        # best-effort move it back so the user is not left with no session.
        # Only when the live path is still ABSENT: if a parallel process
        # recreated it (a resumed run), replacing would clobber that history.
        if archived:
            try:
                if not session_path(cfg).exists():
                    os.rename(archived, str(session_path(cfg)))
            except OSError:
                pass
        raise
    return load_msgs(cfg), archived


def tool_call_full(msgs, cid, mi=None, cap: int = 2_000_000):
    """{name, args, result} of tool call `cid` in msgs, uncut (GET
    /api/toolcall: the UIs show a 160/400-char preview, this is the rest).
    mi: the tool message's index from history_view — providers that number
    calls per step (c0, c1, ...) reuse ids, so the index pins the right one;
    without it the NEWEST match wins (a live row is the latest call). None
    when the call is not in msgs."""
    cid = str(cid or "")
    if not cid:
        return None
    msgs = list(msgs or [])
    at = None
    try:
        i = int(mi)
        if 0 <= i < len(msgs) and msgs[i].get("role") == "tool" \
                and str(msgs[i].get("tool_call_id") or "") == cid:
            at = i
    except (TypeError, ValueError):
        pass
    if at is None:
        for i in range(len(msgs) - 1, -1, -1):
            if msgs[i].get("role") == "tool" and str(msgs[i].get("tool_call_id") or "") == cid:
                at = i
                break
    name, args = "", None
    # the call itself: the nearest assistant message before the result
    for j in range((at if at is not None else len(msgs)) - 1, -1, -1):
        m = msgs[j]
        if m.get("role") == "assistant" and m.get("tool_calls"):
            hit = [t for t in m["tool_calls"] if str(t.get("id") or "") == cid]
            if hit:
                name, args = hit[0].get("name") or "", hit[0].get("args")
                break
    if at is None and args is None:
        return None
    res = llm._text_of(msgs[at].get("content")) if at is not None else ""
    if at is not None and not name:
        name = msgs[at].get("name") or ""
    return {"name": name, "args": args if args is not None else {},
            "result": res[:cap], "len": len(res), "done": at is not None}


def _prose(text: str, known) -> str:
    """A text-mode reply as the user should read it: without its tool blocks,
    the ones that did not parse included."""
    s = llm.extract_tool_calls(text, known=known)[2]
    bad = [whole for _, whole, _ in llm._tool_fences(s)]
    bad += [m.group(0) for m in llm._CALL_TAG.finditer(s)]
    for whole in bad:
        s = s.replace(whole, "", 1)
    return s.strip()


def shown_text(m: dict, nxt: dict | None = None) -> str:
    """A message's text for display. The saved content stays raw (the model gets
    it back byte for byte); an assistant step loses its tool blocks here if its
    calls were read out of the text (_PCALL_ID), or if none parsed: then `nxt`,
    the message after it, is CORRECTION_MSG. serve_cmds._row_marks counts rows
    with this too."""
    txt = llm._text_of(m.get("content"))
    if m.get("role") != "assistant":
        return txt
    calls = [t for t in m.get("tool_calls") or [] if isinstance(t, dict)]
    if any(_PCALL_ID.fullmatch(str(t.get("id") or "")) for t in calls):
        return _prose(txt, {str(t.get("name") or "") for t in calls})
    if (not calls and nxt and nxt.get("role") == "user"
            and nxt.get("content") == prompt.CORRECTION_MSG):
        return _prose(txt, ())
    return txt


def last_reply(agent):
    """The agent's newest assistant message, or None. Until its step ends it is
    in no session file yet."""
    for m in reversed(list(getattr(agent, "msgs", None) or [])):
        if m.get("role") == "assistant":
            return m
    return None


def history_view(cfg, limit: int = 240, name: str = ""):
    """(rows, total_messages): the saved history as chat rows for the webview,
    in the same shape Agent.transcript() gives the graph UI. `name` previews
    an archived session instead of the live one."""
    if name:
        if not _ARCHIVE_RE.match(name):
            raise ValueError(f"not a session archive: {name!r}")
        p = session_path(cfg).with_name(name)
        if not p.exists():
            raise ValueError(f"no such session: {name}")
        msgs = _load_file(p, restore=False)
    else:
        # a view: kept images stay the disk stub (rendered as a chip), not
        # MBs of base64 per row on every /api/history
        msgs = load_msgs(cfg, restore=False)
    rows, pending = [], {}
    mi = -1   # message index: GET /api/toolcall finds the full call from it
    # thinking of a message that has no text row of its own (tool calls only)
    # rides on the next row; rows stay 1:1 so worker groups keep their place
    carry = [""]

    def add(row, think=""):
        t = "\n\n".join(x for x in (carry[0], think) if x)
        carry[0] = ""
        if t:
            row["reasoning"] = t
        rows.append(row)
    for m in msgs:
        mi += 1
        role, content = m.get("role"), m.get("content")
        ts = m.get("ts")
        think = str(m.get("reasoning") or "") if role == "assistant" else ""
        if role == "tool":
            name = m.get("name") or ""
            pa = pending.pop(m.get("tool_call_id"), (name, {}, None))
            res = llm._text_of(content)
            add({"role": "tool", "name": pa[0] or name, "args": pa[1],
                         "ts": ts or pa[2], "ok": _replay_ok(res),
                         "result": res[:160], "id": m.get("tool_call_id") or "",
                         "mi": mi, "len": len(res)})
        elif role == "assistant" and m.get("tool_calls"):
            txt = shown_text(m)
            if txt.strip():
                _row = {"role": "assistant", "text": txt, "ts": ts}
                if m.get("model"):
                    _row["model"] = m["model"]
                add(_row, think)
            elif think:
                carry[0] = "\n\n".join(x for x in (carry[0], think) if x)
            for t in m["tool_calls"]:
                # a plan stays whole: the replayed row shows 'plan 2/4 → step'
                # from it (a 120-char cut left half a JSON list to parse)
                a = t.get("args") if t.get("name") == "todo" else None
                pending[t.get("id")] = (t.get("name") or "",
                                        a if isinstance(a, dict) and len(json.dumps(a, default=str)) <= 6000
                                        else _small_args(t.get("args")), ts)
        else:
            txt = shown_text(m, msgs[mi + 1] if mi + 1 < len(msgs) else None)
            if txt.strip():
                row = {"role": role, "text": txt, "ts": ts}
                if role == "assistant" and m.get("model"):
                    row["model"] = m["model"]
                # images ride along so the webview/phone can render thumbnails:
                # `url` when the bytes were kept (GET /api/image), otherwise
                # only the disk stub (rendered as a chip)
                if role == "user" and isinstance(content, list):
                    imgs = [{"name": p.get("name") or "image",
                             "data_url": p.get("data_url") or "",
                             "url": image_url(p.get("file"))}
                            for p in content
                            if isinstance(p, dict) and p.get("type") == "image"]
                    if imgs:
                        row["images"] = imgs
                add(row, think)
            elif think:
                carry[0] = "\n\n".join(x for x in (carry[0], think) if x)
    for name, args, ts in pending.values():   # run died mid-call
        add({"role": "tool", "name": name, "args": args, "ts": ts,
                     "result": "(stopped here)"})
    return rows[-limit:], len(msgs)


def _replay_ok(result: str) -> bool:
    """A saved tool result read back as the live run marked it: _run_one calls
    an ERROR, a denial, a plan-mode refusal and a hook block failures."""
    r = str(result or "")
    return not (r.startswith("ERROR") or r.startswith(DENIED_MSG[:17])
                or r.startswith(PLAN_MSG[:14]) or r.startswith("BLOCKED by PreToolUse"))


# A command that chains, pipes, substitutes or redirects can do more than its
# first word says ('git status; Remove-Item -Recurse src'), so it gets no
# session-approval unit and is asked every time. '(' and '{' too: PowerShell
# runs a parenthesised argument as a command ('git log (Remove-Item x)').
_UNSAFE_CMD = (";", "|", "&", "\n", "\r", "$(", "`", ">", "<", "(", "{")


def _cmd_prefix(name: str, args: dict) -> str:
    """'git' for run_command {'command': 'git status ...'} — the 'run:<prefix>'
    session-approval unit; '' for every other tool, and for a run_command that
    chains/pipes/substitutes/redirects (_UNSAFE_CMD): asked every time."""
    if name != "run_command":
        return ""
    cmd = str(args.get("command", "") or "")
    if any(c in cmd for c in _UNSAFE_CMD):
        return ""
    parts = cmd.split()
    # 'NAME=value cmd' (sh) or '$x=1' (PowerShell): the first word is not the
    # program, and run:NAME=value would approve whatever follows it
    if not parts or "=" in parts[0]:
        return ""
    return parts[0]


class AgentHub:
    """Registry of every agent instance in this session: the main agent plus
    each worker the task tool spawns. The CLI (/agents), the HTTP server
    (/api/agents) and the VS Code Agents tab all read the same records to
    draw the graph, and open one instance's transcript from here.

    Thread-safe: workers run on their own threads while main waits on them,
    and every register/update pings ui.agent_event so SSE/CLI stay live."""

    def __init__(self, ui=None, ctx=None):
        self.ui = ui
        # when built by Ctx we resolve the UI live off it: serve swaps ctx.ui
        # after construction, and events must reach the CURRENT ui.
        self.ctx = ctx
        self._lock = threading.Lock()
        self._recs: dict = {}      # id -> record, insertion-ordered
        self._next = 1
        self.live: dict = {}       # id -> Agent instance (Ctx.agent_index aliases this)
        # session token totals: every reply's real usage, tree-wide (workers included)
        self._totals = {"prompt": 0, "completion": 0, "reqs": 0,
                        # event counters the bench reports per task; workers
                        # share the hub, so they are tree-wide
                        "json_repairs": 0, "correction_turns": 0,
                        "provider_retries": 0, "fallback_switches": 0}

    def register(self, *, role: str, label: str = "", parent=None, rid=None, agent=None,
                 job: str = "") -> dict:
        with self._lock:
            if rid is not None and rid in self._recs:
                # /clear and session new/open rebuild the main Agent with the
                # SAME rid: without re-pointing live, hub.live["main"] keeps
                # the discarded object and /api/agent/say delivers into a dead
                # agent's inbox (200 OK, message never drains).
                if agent is not None:
                    self.live[rid] = agent
                return self._recs[rid]
            if rid is None:
                rid = self._next
            if isinstance(rid, int):
                self._next = max(self._next, rid + 1)
            rec = {"id": rid, "parent": parent, "role": role,
                   "job": str(job or ""),
                   "label": " ".join(str(label or "").split())[:120],
                   "status": "idle", "steps": 0, "tool_calls": 0,
                   "tokens": 0, "ctx_tokens": 0, "transcript": None}
            self._recs[rid] = rec
            if agent is not None:
                self.live[rid] = agent
            # a long-lived server spawns hundreds of workers per day; each
            # finished record keeps a transcript snapshot (~100 KB). Keep the
            # graph useful, not unbounded: past the cap, drop the OLDEST
            # finished workers (main and live workers always stay).
            if len(self._recs) > 120:
                done_ids = [k for k, r in self._recs.items()
                            if r["role"] == "worker" and r["status"]
                            in ("done", "limit", "error", "stopped")]
                for k in done_ids[:max(0, len(self._recs) - 120)]:
                    self._recs.pop(k, None)
                    self.live.pop(k, None)
        self._emit(rec)
        return rec

    def update(self, rid, **fields):
        with self._lock:
            rec = self._recs.get(rid)
            if rec is None:
                return None
            rec.update(fields)
            snap = dict(rec)
        self._emit(snap)
        return snap

    def forget(self, keep_main: bool = False) -> None:
        """The chat moves to another conversation: drop the old one's records.
        Workers that still run stay listed (hiding live work would be worse);
        keep_main is for a main Agent that lives on (session open)."""
        with self._lock:
            for k, r in list(self._recs.items()):
                if (r["status"] in ("running", "idle") if r["role"] == "worker"
                        else keep_main):
                    continue
                self._recs.pop(k, None)
                self.live.pop(k, None)

    def note_usage(self, prompt_tokens, completion_tokens) -> dict:
        """One provider reply's real token counts, summed for the whole tree."""
        with self._lock:
            try:
                self._totals["prompt"] += int(prompt_tokens or 0)
                self._totals["completion"] += int(completion_tokens or 0)
            except (TypeError, ValueError):
                pass
            self._totals["reqs"] += 1
            return dict(self._totals)

    def note_event(self, key: str, n: int = 1) -> None:
        """One tree-wide event count (json_repairs, correction_turns,
        provider_retries, fallback_switches) — what the bench reports."""
        with self._lock:
            try:
                self._totals[key] = int(self._totals.get(key, 0)) + int(n)
            except (TypeError, ValueError):
                pass

    def totals(self) -> dict:
        with self._lock:
            return dict(self._totals)

    def tree(self) -> list:
        """Every record; live agents contribute a fresh transcript, finished
        ones the snapshot stored when their run ended."""
        with self._lock:
            out, live = [], dict(self.live)
            for rec in self._recs.values():
                out.append(dict(rec))
        # transcripts are built OUTSIDE the lock: a live agent's transcript()
        # walks hundreds of messages and would block every worker register()
        for d in out:
            agent = live.get(d["id"])
            if agent is not None:
                try:
                    tr = agent.transcript()
                    if tr:
                        d["transcript"] = tr
                except Exception:
                    pass
        return out

    def _emit(self, rec: dict):
        ui = self.ctx.ui if self.ctx is not None else self.ui
        cb = getattr(ui, "agent_event", None)
        if cb is None:
            return
        try:
            cb({k: v for k, v in rec.items() if k != "transcript"})
        except Exception:
            pass


def _small_args(args) -> dict:
    out = {}
    try:
        for k, v in (args or {}).items():
            s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
            out[k] = s if len(s) <= 120 else s[:117] + "..."
    except (TypeError, ValueError, AttributeError):
        return {}
    return out


class _AnySet:
    """is_set() over several events. The main agent watches stop OR steer, so
    a steer interrupts its model call without touching the workers — those
    watch the stop event only (Ctx.steer_event is deliberately not forked).
    A worker's interrupt is (tree Stop OR its own worker_stop), so the Agents
    tab can cancel ONE stuck worker; set/clear/wait fan out so the composite
    is a drop-in wherever a threading.Event was expected."""

    def __init__(self, *events):
        self._events = [e for e in events if e is not None]

    def is_set(self) -> bool:
        return any(e.is_set() for e in self._events)

    def set(self) -> None:
        for e in self._events:
            e.set()

    def clear(self) -> None:
        for e in self._events:
            e.clear()

    def wait(self, timeout=None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if self.is_set():
                return True
            if deadline is not None and time.monotonic() >= deadline:
                return False
            time.sleep(0.05)


class Ctx:
    """Everything the tools and the loop share: config, project root, UI,
    approval state, media queue, provider cache."""

    def __init__(self, cfg, root, ui, safety=None):
        self.cfg = cfg
        self.root = Path(root).resolve()
        self.ui = ui
        self.safety = safety or cfg.safety            # "ask" | "auto" | "yolo"
        self.plan_mode = False       # read-only research mode (see /plan)
        self.registry = default_registry(cfg)   # cfg -> MCP server tools ride along
        # Benchmark compliance: GODGPT_DISABLE_TOOLS="web_fetch,web_search,..."
        # drops those tools from this session entirely (they never reach the
        # model's tool list). SWE-bench-Live's protocol forbids the agent from
        # reaching the oracle patch / test patch over the network, so a
        # leaderboard run must not offer the network tools at all.
        _off = [t.strip() for t in os.environ.get("GODGPT_DISABLE_TOOLS", "").split(",") if t.strip()]
        for _t in _off:
            self.registry.tools.pop(_t, None)
        if getattr(cfg, "plugins", True):
            try:
                from . import plugins as _plugins
                _plugins.load_into(self.registry, self.root)
            except Exception:
                pass        # a broken plugin must never break the session
        self.hub = AgentHub(ui, ctx=self)             # agent instance graph
        self.agent_index = self.hub.live              # id -> live Agent (contract)
        self.current_agent_id = None                  # whose ctx this is
        # config's allowed_tools are pre-approved ("edit_file", "run:git", ...)
        self.session_allow = set(getattr(cfg, "allowed_tools", None) or [])
        self.interrupt = threading.Event()   # the STOP event (tree-wide)
        self.stop_event = self.interrupt
        # A steer interrupts ONLY the main agent: workers keep running and
        # their reports still reach the steered turn (they never see this
        # event — fork_worker does not copy it). The main Agent watches
        # main_interrupt (stop OR steer); everything else watches interrupt.
        self.steer_event = threading.Event()
        self.main_interrupt = _AnySet(self.stop_event, self.steer_event)
        # '' = the shared session.jsonl; the HTTP server sets a chat id per
        # parallel chat so each one persists to its own session-<id>.jsonl.
        self.session_name = ''
        # set by serve.run_server: schedule a restart onto the code on disk
        self.request_restart = None
        self.say_lock = threading.Lock()              # guards every agent's _inbox (shared by forks)
        self._delegate_depth = 0                      # main agent = 0, workers +1 per level
        # live-worker budget, shared tree-wide via fork_worker (managers spend
        # the same pool as the main agent)
        self._worker_slots = {"n": 0, "lock": threading.Lock()}
        self._jobs = None                                 # background-job registry (jobs.py, lazy)
        self.job_wake = None                              # serve.py: start a wake-up run when idle
        self.todo = []                                # {"content","status"}
        self.pending_attachments = []                 # image parts queued by tools
        self.provider_override = {}                   # role -> provider (tests)
        # this chat's own endpoint: None = follow the project, else {profile},
        # {profile, model, context?, vision?} (that profile's server and key) or
        # {provider, base_url, model, context?, vision?}. Never holds a key.
        self.endpoint_override = None
        # this chat's thinking level ('auto' = the project's cfg.think); stamped
        # onto the provider by provider_for, so a change applies to the next call
        self.think = "auto"
        self._provs = {}
        # guards _provs insert/clear: parallel worker threads share this cache
        # (fork_worker copies the reference) and a check-then-set race could
        # build duplicate providers or hand out a half-initialised one
        self._provs_lock = threading.Lock()

    @property
    def vision(self) -> bool:
        ep = self.base_endpoint("default")
        # the server already refused an image: read_image must say so
        # claude-cli always sends images as real base64 blocks (claude_cli.py
        # _IMG_MAX), whatever the endpoint's vision flag says
        if ep.provider in llm.CLAUDE_CLI_PROVIDERS:
            return True
        return bool(ep.vision) and ep.base_url not in llm.NO_VISION

    def active_override(self, role: str = "default"):
        """The chat's endpoint override if it decides `role`, else None. It
        covers 'default' and every role without a cfg.roles entry; a profile
        that no longer exists decides nothing (the chat follows the project)."""
        ov = getattr(self, "endpoint_override", None)
        if not isinstance(ov, dict) or not ov:
            return None
        if role != "default" and (getattr(self.cfg, "roles", None) or {}).get(role):
            return None
        return ov if override_endpoint(self.cfg, ov) is not None else None

    def base_endpoint(self, role: str = "default"):
        """A role's Endpoint with this chat's override layered in: the one place
        that does it. endpoint_of adds the per-job model pick and rerouting."""
        ov = self.active_override(role)
        ep = override_endpoint(self.cfg, ov) if ov is not None else None
        return ep if ep is not None else self.cfg.endpoint_for(role)

    def fallback_ok(self, role: str, model: str) -> bool:
        """May this fallback_models entry run in this chat? A raw id names a
        model on the PROJECT's server: once the override moved the chat to
        another one it would only 404 there. Named profiles, the free pool and
        Claude aliases bring their own server."""
        if (self.active_override(role) is None
                or model in (getattr(self.cfg, "roles", None) or {})):
            return True
        from . import free_router
        if free_router.is_free_model(model) or (
                getattr(self.cfg, "claude_enabled", False) and llm.is_claude_alias(model)):
            return True
        return _server_of(self.base_endpoint(role)) == _server_of(self.cfg.endpoint_for(role))

    def think_effective(self) -> str:
        """The thinking level calls of this chat use (chat's own, else project)."""
        from .config import effective_think
        return effective_think(getattr(self, "think", "auto"), self.cfg)

    def _stamp(self, prov):
        """Give a provider this chat's level before a call (llm.think_for reads it).
        Assign under _provs_lock so concurrent stampers (fork_worker shares this
        Ctx's provider cache by reference) cannot interleave. Residual race: the
        same-Ctx share means another chat can restamp this provider between the
        stamp and the actual call — last-writer-wins."""
        try:
            level = self.think_effective()
            with getattr(self, "_provs_lock", threading.Lock()):
                prov.think_level = level
        except Exception:
            pass
        return prov

    def provider_for(self, role: str, owner=None, model=None):
        """Override wins (tests inject fakes); else build per endpoint and cache.

        `model` re-picks the model for one job — this is how the orchestrator
        sends a mechanical task to a small model and a hard one to the big
        model. A name that is a key of cfg.roles uses that named profile whole
        (it may change provider/url too); anything else is a raw model id on
        the role's server. The cache key covers every field that changes the
        provider. claude-cli is stateful (one CLI session per conversation),
        so it is cached per model on the owning Agent, not shared."""
        if role in self.provider_override:
            return self.provider_override[role]
        ep = self.endpoint_of(role, model)
        if ep.provider in ("claude", "claude-cli", "claude-code"):
            if owner is not None:
                cache = getattr(owner, "_cli_prov", None)
                if not isinstance(cache, dict):
                    cache = {}
                    owner._cli_prov = cache                 # {model,provider} -> session
                key = (ep.model, ep.provider)
                if key not in cache:
                    cache[key] = llm.build_provider(ep, self.cfg)
                    self._log_claude(cache[key], role)
                    keep = getattr(cache[key], "attach_store", None)
                    if callable(keep) and not getattr(owner, "worker", True):
                        keep(session_path(self), self.root)     # survives a restart
                return self._stamp(cache[key])
            prov = llm.build_provider(ep, self.cfg)
            self._log_claude(prov, role)
            return self._stamp(prov)
        # api_key: a profile's key is resolved at use time, so a changed one
        # must not keep answering from a provider built with the old key
        # (the free pool's window moves with its presets: not a new provider)
        key = (role, str(model or ""), ep.model, ep.base_url, ep.provider, ep.tool_mode, ep.api_key,
               0 if ep.provider == "free" else ep.context, bool(ep.vision))
        prov = self._provs.get(key)
        if prov is None:
            with getattr(self, "_provs_lock", threading.Lock()):
                prov = self._provs.get(key)
                if prov is None:
                    prov = llm.build_provider(ep, self.cfg)
                    self._provs[key] = prov
        return self._stamp(prov)

    def _log_claude(self, prov, role: str) -> None:
        """claude-cli calls of this project are logged to .godgpt/claude-usage.jsonl."""
        if hasattr(prov, "usage_log"):
            prov.usage_log = Path(self.root) / ".godgpt" / "claude-usage.jsonl"
            prov.usage_who = {"chat": getattr(self, "session_name", "") or "main", "role": role}

    def endpoint_of(self, role: str, model=None):
        """The Endpoint a role + per-job model pick resolves to (provider_for
        talks to it; compaction needs the same one for its context window)."""
        roles = getattr(self.cfg, "roles", None) or {}
        cli = llm.CLAUDE_CLI_PROVIDERS
        name, rerouted = role, False
        picked = model is not None and bool(str(model)) and str(model) not in roles
        if model is not None and str(model) and str(model) in roles:
            name = str(model)
            ep = base_endpoint(self, name)                  # named profile wins whole
        else:
            ep = base_endpoint(self, role)
            if model is not None and str(model):
                ep.model = str(model)                       # raw model id on this server
        # A Claude alias ("opus", "sonnet", "claude-...") means the subscription
        # CLI whatever server the role points at, whether picked per task or
        # written as the role's own model: sent to Ollama/vLLM it only 404s,
        # and llama-server silently answers with whatever model it has loaded
        # (a worker role set to "opus" on 127.0.0.1:8080 ran the local model).
        # A role's own model reroutes only on a bare alias: a "claude-..." id
        # there may be served by an OpenAI-compatible proxy (LiteLLM, OpenRouter).
        alias = (llm.is_claude_alias(ep.model) if picked
                 else str(ep.model or "").strip().lower() in llm.CLAUDE_ALIASES)
        if (alias and getattr(self.cfg, "claude_enabled", False)
                and ep.provider not in cli):
            ep.provider = "claude-cli"
            rerouted = True
        # And the other way round: a role that only names a model inherits the
        # main provider. With the main model on Claude, a "Qwen/..." worker was
        # handed to the CLI, which refused it. An id Claude cannot run goes to
        # the server in base_url. A role that says claude-cli itself is obeyed.
        over = roles.get(name)
        over = over if isinstance(over, dict) else {}
        if (ep.provider in cli and not llm.is_claude_model(ep.model)
                and (picked or (over.get("model") and not over.get("provider")))):
            own_ctx = ep.context if over.get("context") else 0
            llm.leave_claude_cli(ep, self.cfg.endpoint)
            ep.context = own_ctx or ep.context
        # "free" / "free:<id>[/<model>]" = the free hosted pool whatever server
        # the role points at, picked per task or written as the role's model
        # (free_router fails over across presets). Its window is the pool's.
        from . import free_router
        if free_router.is_free_model(ep.model) and ep.provider != "free":
            ep.provider, ep.base_url, ep.api_key = "free", "", ""
        if ep.provider == "free":
            ep.vision = False
            ep.context = free_router.pool_window(self.cfg)
        # The context set for a local server says nothing about Claude: a worker
        # sent there must compact at Claude's window, not at the main model's.
        # A context written for a Claude endpoint itself still counts.
        if ep.provider in cli:
            over = roles.get(name)
            own = isinstance(over, dict) and over.get("context")
            ov = Ctx.active_override(self, name)
            if ov is not None:          # the project's context is not this chat's
                own = ov.get("context") or ov.get("profile")
            if rerouted or not (own or (ov is None and self.cfg.endpoint.provider in cli)):
                ep.context = llm.claude_window(ep.model)
        return ep

    def clear_provider_cache(self, learned: bool = True) -> None:
        """learned=False: only this chat's providers. The learned windows are
        process-wide, and one chat switching its model does not move them."""
        with getattr(self, "_provs_lock", threading.Lock()):
            self._provs.clear()
        if not learned:
            return
        llm._CTX_LIMITS.clear()      # endpoints may have moved: learn windows again
        getattr(llm, "_CLAUDE_WINDOWS", {}).clear()   # Claude windows the CLI reported

    def drain_attachments(self) -> list:
        """Pop everything media tools queued since the last drain."""
        out, self.pending_attachments = self.pending_attachments, []
        return out

    def fork_worker(self) -> "Ctx":
        """A worker's view of the world: same endpoint, root, UI and approvals
        (answer once, the whole tree benefits), same stop button and provider
        cache (connections + downgrade state are per-server, not per-agent),
        but a fresh todo list, attachment queue and overrides."""
        w = Ctx(self.cfg, self.root, self.ui, safety=self.safety)
        w.session_allow = self.session_allow
        w.plan_mode = self.plan_mode     # plan mode is a property of the session
        w._ckpt = getattr(self, "_ckpt", None)   # one checkpoint book for the tree
        # A worker watches tree-wide STOP plus its OWN cancel event, so the
        # Agents tab can interrupt ONE stuck worker (POST /api/agent/stop)
        # without touching the orchestrator or its siblings. A steer must
        # still not kill it (steer_event is deliberately not forked).
        w.worker_stop = threading.Event()
        w.interrupt = _AnySet(self.stop_event, w.worker_stop)
        w.stop_event = w.interrupt      # workers see STOP only — a steer must
                                        # not kill them (their reports still
                                        # reach the steered turn)
        w.say_lock = self.say_lock
        w._delegate_depth = getattr(self, "_delegate_depth", 0) + 1
        w._worker_slots = self._worker_slots
        # one background-job registry per chat: materialise it now — copying the
        # lazy None would give the worker a separate registry with colliding ids
        from .jobs import get_jobs
        w._jobs = get_jobs(self)
        w.job_wake = self.job_wake
        # the main agent (jobs.notify_done says() its inbox when a job ends);
        # set by Agent._run before any tool can fork, so the snapshot is live
        w.last_main_agent = getattr(self, "last_main_agent", None)
        w._provs = self._provs
        w._provs_lock = self._provs_lock               # one lock for the shared cache
        w.provider_override = self.provider_override   # per-role fakes apply tree-wide
        ov = getattr(self, "endpoint_override", None)
        w.endpoint_override = dict(ov) if ov else None   # workers follow their chat
        w.think = getattr(self, "think", "auto")        # ... and its thinking level
        w.hub = self.hub                  # one graph for the whole tree
        w.agent_index = self.agent_index
        w.current_agent_id = self.current_agent_id   # run_task reads this as parent
        w.peers = getattr(self, "peers", None)     # the server's chats (presence.py)
        return w


def _server_of(ep) -> str:
    """What a raw model id is relative to: the server origin, or the hosted
    pool / Claude CLI, which have no base_url of their own."""
    from .config import origin_of
    if ep.provider in llm.CLAUDE_CLI_PROVIDERS:
        return "claude-cli"
    return "free" if ep.provider == "free" else origin_of(ep.base_url)


def override_endpoint(cfg, ov):
    """The Endpoint a chat override stands for (Ctx.endpoint_override), or None
    when its profile no longer exists. Keys are resolved here, at use time: a
    profile brings its own, also for another model on its server; a custom
    endpoint gets the project's key only on the project's own origin, and none
    anywhere else. The project's vision flag does not follow to another server."""
    from .config import origin_of
    if ov.get("profile"):
        from . import profiles
        ep = profiles.endpoint(ov["profile"], cfg)
        if ep is None:
            return None
        if ov.get("model"):
            ep.model = str(ov["model"])
            ep.context = int(ov.get("context") or ep.context or 0)
    else:
        ep = cfg.endpoint_for("default")
        project = _server_of(ep)
        base = str(ov.get("base_url") or "")
        if not (base and ep.base_url and origin_of(base) == origin_of(ep.base_url)):
            ep.api_key, ep.tool_mode = "", "auto"
        ep.provider, ep.base_url = str(ov.get("provider") or ""), base
        ep.model = str(ov.get("model") or "")
        ep.context = int(ov.get("context") or 0)
        if _server_of(ep) != project:
            ep.vision = False
    if ov.get("vision") is not None:
        ep.vision = bool(ov["vision"])
    if ep.provider == "free":
        from . import free_router
        ep.base_url, ep.api_key, ep.vision = "", "", False
        ep.context = free_router.pool_window(cfg)
    elif not ep.context:
        ep.context = (llm.claude_window(ep.model) if ep.provider in llm.CLAUDE_CLI_PROVIDERS
                      else cfg.endpoint.context)
    return ep


def base_endpoint(ctx, role: str = "default"):
    """Ctx.base_endpoint for callers that may hold a bare stand-in ctx."""
    fn = getattr(ctx, "base_endpoint", None)
    if callable(fn):
        return fn(role)
    get = getattr(ctx.cfg, "endpoint_for", None)     # a copy: endpoint_of edits what it gets
    return get(role) if callable(get) else ctx.cfg.endpoint


_INJECTED_PREFIXES = ("(system note)", "[message from the user mid-run]",
                      "[message from another chat mid-run]",
                      "[attached", "[transcription of attached", "[Summary of steps",
                      "[queued message", "(system)")


def _is_injected(m) -> bool:
    """A user-role message the AGENT injected (nudge, steer, attachment note,
    earlier summary) rather than the human typing. Compaction must not let one
    of these become the tail boundary — the human's real request would fall
    into the summarized middle."""
    if m.get("role") != "user":
        return False
    t = llm._text_of(m.get("content")).lstrip()
    return t.startswith(_INJECTED_PREFIXES)


def _args_text(tc) -> str:
    try:
        return json.dumps(tc.get("args") or {}, ensure_ascii=False)
    except (TypeError, ValueError, AttributeError):
        return str(tc)


# est_tokens weight of one image part (~1k tokens): _text_of sees only
# '[image attached]', so compaction never noticed a history full of photos
_IMG_CHARS = 3000


def _msg_chars(m) -> int:
    """Message size for est_tokens: text plus tool-call arguments (a
    write_file call carries the whole file in its args) plus a fixed
    weight per image part."""
    c = m.get("content")
    imgs = (sum(1 for p in c if isinstance(p, dict) and p.get("type") == "image")
            if isinstance(c, list) else 0)
    return (len(llm._text_of(c))
            + sum(len(_args_text(tc)) for tc in m.get("tool_calls") or [])
            + imgs * _IMG_CHARS)


# Cap on the transcript dump sent to the summarizer (~17k tokens): a long
# tool-only turn used to send 600+ messages x 300 chars, a prompt as big as
# the history being compacted.
_COMPACT_DUMP_CHARS = 60000


def _compact_dump(mid: list) -> str:
    """The summarizer's view of the dropped middle: text plus tool calls
    (name + args; an assistant turn that only calls tools has no text), each
    message clipped so the whole dump stays under _COMPACT_DUMP_CHARS."""
    per = max(80, min(300, _COMPACT_DUMP_CHARS // max(1, len(mid))))
    rows = []
    for m in mid:
        t = llm._text_of(m.get("content"))[:per]
        calls = " ".join(f"{tc.get('name', '?')}({_args_text(tc)[:per // 2]})"
                         for tc in m.get("tool_calls") or [] if isinstance(tc, dict))
        if calls:
            t = (t + " " if t else "") + "calls: " + calls
        rows.append(f"{m.get('role')}: {t}")
    dump = "\n---\n".join(rows)
    if len(dump) > _COMPACT_DUMP_CHARS:
        head, tail = _COMPACT_DUMP_CHARS // 3, _COMPACT_DUMP_CHARS * 2 // 3
        dump = dump[:head] + "\n---\n[... middle of the transcript omitted ...]\n---\n" + dump[-tail:]
    return dump


_CLAUDE = r"\b(?:claude(?!\.md|-cli)|opus|sonnet|haiku)\b"
_CLAUDE_WORD = re.compile(_CLAUDE, re.I)
_CLAUDE_NO = re.compile(r"\b(?:no|not|don['\u2019]?t|never|stop|without|avoid|non|senza|basta)\b"
                        r"[^.,;:!?\n]{0,40}" + _CLAUDE, re.I)


# A reply that only says "go on" carries the request before it forward.
_CONTINUE = re.compile(r"^\W*(?:retry|try again|again|continue|go(?: on| ahead)?|yes|yep|y|ok(?:ay)?|"
                       r"sure|both|do it|do both|proceed|resume|next|si|sì|vai|continua|riprova|"
                       r"procedi|ok vai)\W*$", re.I)


def user_wants_claude(ctx) -> bool:
    """Does the human's CURRENT request ask for Claude? Only their own words
    count: RAG prefaces, summaries, job reports and memories mention "opus" all
    the time. Mid-run messages belong to the current request, and a bare
    "retry"/"continue"/"both" carries the request before it forward; any
    other message without Claude ends the permission. (An "(opus workers)"
    from two turns back used to keep authorizing opus after the user said
    "finish the task with just the main chat".) "stop using opus" takes it back."""
    main = getattr(ctx, "last_main_agent", None)
    mid = "[message from the user mid-run]"
    for m in reversed(list(getattr(main, "msgs", None) or [])):
        if m.get("role") != "user":
            continue
        t = llm._text_of(m.get("content")).lstrip()
        if t.startswith("[Project knowledge"):
            # rag.preface: header + one "- path: snippet" line per hit
            # (snippets are whitespace-collapsed), a blank line, the user's text
            t = t.partition("\n\n")[2].lstrip()
        during = t.startswith(mid)
        if during:
            t = t[len(mid):].lstrip()
            if t.startswith("[background job"):
                continue
        elif t.startswith(_INJECTED_PREFIXES):
            continue
        if _CLAUDE_NO.search(t):
            return False
        if _CLAUDE_WORD.search(t):
            return True
        if not during and not _CONTINUE.match(t):
            return False         # the current request names no Claude
    return False


class Agent:
    def __init__(self, ctx, *, role="default", tool_names=None, worker=False,
                 extra_system="", max_steps=None, unattended=False,
                 swarm=False, label=None, parent=None, model=None, job=""):
        self.ctx = ctx
        # The interrupt this loop watches: main = stop OR steer; a worker =
        # the stop event only, so steering the orchestrator never kills it.
        self.interrupt = (ctx.interrupt if worker
                          else getattr(ctx, "main_interrupt", ctx.interrupt))
        self.role = role
        self.job = str(job or "")       # company job title (researcher/builder/...)
        self.model = str(model) if model else None   # per-task model pick by the orchestrator
        self.worker = worker
        self.unattended = bool(unattended)
        if self.unattended:
            extra_system = (extra_system + "\n\n" if extra_system else "") + prompt.UNATTENDED_EXTRA
        self.swarm = False              # set_swarm below, once the tool kit exists
        self.tools = ctx.registry.pick(tool_names)    # None = all main tools
        # Lazy tool discovery: the main agent ships only the core schemas on
        # every request; the rest is one search_tools call away (Agent._promote
        # / tools/toolsearch.py). Workers keep their bounded kit — a worker
        # that needs more was given the wrong task.
        self._lazy: dict = {}
        if (tool_names is None and not worker
                and getattr(ctx.cfg, "tool_search", True)):
            if ctx.registry.get("search_tools") is not None:
                # cfg.core_tools ADDS to the built-in core (never removes: a
                # typo there must not leave the agent without read_file)
                _core = set(_CORE_TOOLS) | set(getattr(ctx.cfg, "core_tools", None) or ())
                _core &= set(ctx.registry.tools)      # GODGPT_DISABLE_TOOLS / plugins
                if any(t.name not in _core for t in self.tools):
                    self._lazy = {t.name: t for t in self.tools if t.name not in _core}
                    self.tools = [ctx.registry.tools[n] for n in sorted(_core)]
        if worker:
            self.max_steps = ctx.cfg.worker_max_steps  # workers are bounded on purpose
        else:
            self.max_steps = max_steps if max_steps is not None else ctx.cfg.max_steps
        self._extra_system = extra_system
        self.system = prompt.build_system(ctx, self.tools, worker=worker,
                                          extra=extra_system, lazy=self._lazy)
        own = {t.name for t in self.tools}
        self.schemas = [s for s in ctx.registry.schemas() if s["function"]["name"] in own]
        if swarm:
            self.set_swarm(True)
        self.msgs: list = []                          # canonical history, no system msg
        self._inbox: list = []                        # human "say" messages, drained each step
        self.pre_step = None                          # serve: callable run at every step boundary (mid-run /compact)
        self._hist_chars = 0                          # running char total of msgs (est_tokens)
        self._mem_block = ""                          # project memory in the system prompt (_sync_memory)
        self._mem_known = None                        # memory rows that existed when it was read
        self._mem_shown: set = set()                  # rows the model has seen
        self._persisted_n = 0                         # messages already on disk (append fast path)
        self._persisted_size = -1                     # file size after our last write (-1 = unknown)
        self._corrections = 0                         # re-asks after parse errors this turn
        self._nudged = False                          # todo nudge fires once per agent
        self._used_todo = False                       # latched: a plan exists somewhere
        self._downgrade_noted = False
        self._last_prompt_tokens = 0                  # real count from the last reply
        self._served_by = ""                          # model that answered the last reply (free failover)
        self._served_for = None                       # base_endpoint (provider, base_url, model) _served_by was recorded under
        self._think = []                              # this step's thinking: _push saves it on the next assistant message
        self._quota_hit = False                       # run ended on a spent usage limit
        self._sys_overhead = 0                        # prompt_tokens minus history est (system prompt, tools)
        self._compact_ineffective = False             # last compaction shrank history <10%
        self._compact_est_at = 0                      # history est right after the last compaction
        self._hard_fail = 0                           # consecutive hard compactions that could not fit
        self._hard_fail_noted = False                 # the give-up note fired once per run
        self._overflows = 0                           # context-overflow refusals recovered this run
        self._stuck = False                           # halted by _repeat_guard (run_task reads it)
        self._ptok = 0                                # prompt tokens this agent has run through
        self._ctok = 0                                # completion tokens it has generated
        self._tool_calls_done = 0
        self.tools_this_turn = 0                      # cli unattended idle-detection
        self._hit_limit = False
        # ---- instance graph: one record per agent, live transcripts ----
        self.id = None
        self._inst = None
        hub = getattr(ctx, "hub", None)
        if hub is not None:
            if parent is None and worker:
                parent = getattr(ctx, "current_agent_id", None)
            self._inst = hub.register(rid=None if worker else "main",
                                      role="worker" if worker else "main",
                                      label=label or ("" if worker else "main agent"),
                                      parent=parent, agent=self, job=self.job)
            self.id = self._inst["id"]
            # ALWAYS record the effective model (explicit pick, role profile,
            # else the server default) so the Agents tab / board / CLI can show
            # which model each worker actually runs on
            try:
                self.ctx.hub.update(self.id, model=self.model_name())
            except Exception:
                pass
            ctx.current_agent_id = self.id

    def set_swarm(self, on) -> None:
        """Switch swarm mode on a live agent. The block must live in
        _extra_system: _run rebuilds self.system from it every turn, so text
        appended to self.system alone never reaches the model. Swarm also
        loads the task tool up front, so fanning out needs no search_tools."""
        self.swarm = bool(on)
        base = (self._extra_system or "").replace(prompt.SWARM_EXTRA, "").strip()
        parts = [base] if base else []
        if self.swarm:
            parts.append(prompt.SWARM_EXTRA)
            if "task" in self._lazy:
                self._promote([self._lazy["task"]])
        self._extra_system = "\n\n".join(parts)
        self.system = prompt.build_system(self.ctx, self.tools, worker=self.worker,
                                          extra=self._extra_system, lazy=self._lazy)

    def _promote(self, tools) -> list:
        """Load tools found by search_tools (or auto-promoted in _run_one):
        appended to this agent's kit, so the NEXT request sends their schemas
        and prompt-mode parse accepts them. Returns the names actually added."""
        own = {t.name for t in self.tools}
        added = []
        for t in tools:
            if t is None or t.name in own or t.name not in self.ctx.registry.tools:
                continue
            t = self.ctx.registry.tools[t.name]
            self.tools.append(t)
            self.schemas.append({"type": "function",
                                 "function": {"name": t.name,
                                              "description": t.description,
                                              "parameters": t.params}})
            own.add(t.name)
            added.append(t.name)
        if added:
            self._lazy = {n: t for n, t in self._lazy.items() if n not in own}
            if not self.worker:
                # the new schema changes the start of the next request anyway:
                # update the hidden-tools list now, or the next turn changes it again
                self.system = prompt.build_system(self.ctx, self.tools,
                                                  extra=self._extra_system, lazy=self._lazy)
        return added

    def model_name(self) -> str:
        """Effective model id (per-task pick, else the role's endpoint)."""
        cfg = self.ctx.cfg
        if self.model:
            if self.model in getattr(cfg, "roles", {}):
                return base_endpoint(self.ctx, self.model).model
            return self.model
        return base_endpoint(self.ctx, self.role).model

    # -- history helpers ------------------------------------------------------
    def _push(self, m: dict) -> None:
        """The ONLY way messages enter self.msgs: keeps the running char total
        (est_tokens used to re-walk the whole history every step — O(n²)).
        Stamps wall-clock arrival (epoch seconds) so the chat can show when a
        message happened; wire builders copy field-by-field, so ts never
        reaches a provider."""
        m.setdefault("ts", round(time.time(), 3))
        if m.get("role") == "assistant":
            # the step's thinking rides on the message it led to, so a reload,
            # a chat switch or a resync can show it again (wire builders copy
            # field-by-field: it never reaches a provider)
            _t = "".join(getattr(self, "_think", None) or []).strip()
            self._think = []
            if _t and not m.get("reasoning"):
                m["reasoning"] = _t if len(_t) <= 16000 else _t[:16000] + "\n…"
        self.msgs.append(m)
        self._hist_chars += _msg_chars(m)

    def inject(self, text: str) -> None:
        """Append a plain user message (used to replay --continue history)."""
        self._push({"role": "user", "content": str(text)})

    def say(self, text: str) -> None:
        """Steer this agent mid-run: the message lands in its history before
        its next provider call (thread-safe — the UI thread posts, the agent
        thread drains). Workers take this too: the user can talk to one."""
        text = str(text or "").strip()
        if not text:
            return
        with self.ctx.say_lock:
            self._inbox.append(text)

    def _drain_inbox(self) -> None:
        from . import presence
        # serve wires the CHAT's /api/queue inbox here (main agent only): a
        # message queued while the agent blocks in a task fan-out lands at
        # the next step boundary, not only when the whole turn ends. Two
        # phases (peek -> push -> commit) so a drain that races a restart
        # pause can hand the messages back instead of losing them.
        cb = getattr(self, "chat_inbox", None)
        if cb is not None:
            try:
                for t in (cb() or []):
                    # a peer chat's message (chat tool, action=send) is not
                    # the human speaking: label it as what it is
                    who = ("another chat" if str(t).startswith("[message from chat '")
                           else "the user")
                    self._push({"role": "user",
                                "content": f"[message from {who} mid-run] {t}"})
                    if getattr(self, "chat_inbox_commit", None):
                        self.chat_inbox_commit(t)
            except Exception:
                pass
        with self.ctx.say_lock:
            texts, self._inbox = self._inbox, []
        for t in texts:
            self._push({"role": "user", "content": f"[message from the user mid-run] {t}"})
        presence.on_step(self)     # another chat started or stopped meanwhile

    def _pre_step_hook(self) -> None:
        """Run the serve-installed step-boundary callback (a /compact asked for
        while this run holds the slot: the worker thread folds the history HERE,
        never the HTTP thread — two threads mutating self.msgs would corrupt it).
        Never raises: a failing hook must not kill the run."""
        cb = getattr(self, "pre_step", None)
        if cb is None:
            return
        try:
            cb()
        except Exception:
            pass

    def hydrate(self, msgs: list) -> None:
        """Adopt a saved history wholesale (server restart-resume) and keep
        the incremental bookkeeping consistent."""
        clean = sanitize_pairs(msgs)
        changed = len(clean) != len(msgs)
        self.msgs = clean
        self._recount()
        # if we inserted synthetic results the file no longer matches: 0
        # forces persist_msgs to rewrite the whole (now valid) history
        self._persisted_n = 0 if changed else len(self.msgs)
        self._persisted_size = self._session_size()
        # the last reply's prompt size described the OLD history: keeping it
        # would make an emptied agent look full and trigger a pointless compaction
        self._last_prompt_tokens = 0
        self._compact_ineffective = False
        self._compact_est_at = 0
        self._hard_fail = 0
        self._hard_fail_noted = False

    # -- instance graph ---------------------------------------------------------
    def transcript(self) -> list:
        """Readable view of msgs for the graph UI: chat lines plus one tool
        line per completed call (name, small args, short result)."""
        out, pending = [], {}
        # iterate a snapshot: the agent thread _pushes to self.msgs while the
        # hub's tree() calls this from the UI thread (RuntimeError otherwise)
        msgs = list(self.msgs)
        for i, m in enumerate(msgs):
            role, content = m.get("role"), m.get("content")
            if role == "tool":
                name = m.get("name") or ""
                pa = pending.pop(m.get("tool_call_id"), (name, {}))
                out.append({"role": "tool", "name": pa[0] or name, "args": pa[1],
                            "result": llm._text_of(content)[:300]})
            elif role == "assistant" and m.get("tool_calls"):
                txt = shown_text(m)
                if txt.strip():
                    out.append({"role": "assistant", "text": txt})
                for t in m["tool_calls"]:
                    pending[t.get("id")] = (t.get("name") or "", _small_args(t.get("args")))
            else:
                txt = shown_text(m, msgs[i + 1] if i + 1 < len(msgs) else None)
                if txt.strip():
                    out.append({"role": role, "text": txt})
        for tc_id, (name, args) in pending.items():     # calls still in flight
            out.append({"role": "tool", "name": name, "args": args, "result": "(running)"})
        return out[-240:]

    def _status(self, status: str) -> None:
        if self._inst is None:
            return
        fields = {"status": status,
                  "tokens": self._ptok + self._ctok,
                  "ctx_tokens": max(self._last_prompt_tokens, self.est_tokens())}
        if status in ("done", "limit", "stopped", "error"):
            fields["doing"] = ""   # the strip must not keep a stale activity
        if status in ("done", "limit", "stopped", "error"):
            try:
                fields["transcript"] = self.transcript()
            except Exception:
                pass
            if self.worker:
                # A finished worker's Agent stays in hub.live (the Agents tab
                # and selftests inspect it), but its message history — every
                # tool result, the bulk of the memory — is now captured in the
                # snapshot above. Free it: a long-lived server spawns hundreds
                # of workers per day and must not retain them all.
                self.msgs = []
                self._hist_chars = 0
        self.ctx.hub.update(self.id, **fields)

    def _recount(self) -> None:
        """After compaction replaces self.msgs wholesale: rebuild the running
        char total and force the next persist to rewrite the file in full."""
        self._hist_chars = sum(_msg_chars(m) for m in self.msgs)
        self._persisted_n = 0
        self._mem_known = None          # everything is sent again: read memory afresh

    def _persist(self) -> None:
        """Snapshot the main history for restart-resume. Workers are
        throwaway: their transcripts live on the hub, not in the session.
        Growth between compactions is append-only, so we hand the count of
        already-persisted messages to persist_msgs and only write the tail."""
        if self.worker:
            return
        # Appending is only safe while the file is still the one we wrote. If
        # another writer replaced it (an archive/switch, or a second godgpt
        # process — e.g. a bench run — pointed at the same root), appending
        # would graft our tail onto a foreign history: rewrite in full instead.
        if self._persisted_n and self._session_size() != self._persisted_size:
            self._persisted_n = 0
        self._persisted_n = persist_msgs(self.ctx, self.msgs, self._persisted_n)
        self._persisted_size = self._session_size() if self._persisted_n else -1

    def _session_size(self) -> int:
        try:
            return session_path(self.ctx).stat().st_size
        except OSError:
            return -1

    def _tick(self, step: int) -> None:
        if self._inst is not None:
            self.ctx.hub.update(self.id, steps=step, tool_calls=self._tool_calls_done,
                                tokens=self._ptok + self._ctok,
                                doing="thinking…",
                                ctx_tokens=max(self._last_prompt_tokens, self.est_tokens()))

    def est_tokens(self) -> int:
        """chars/3.5 over all message text plus tool-call arguments — the
        fallback when the server never reports prompt_tokens. O(1): _push
        keeps the running total."""
        return int(self._hist_chars // 3.5)

    def context_breakdown(self) -> list:
        """Per-category token estimate for /context (Claude Code's /context
        idea): [(label, est_tokens)] biggest-first, system prompt included."""
        def est(chars):
            return int(chars // 3.5)
        buckets = {"system prompt": len(self.system) + len(getattr(self, "_mem_block", "")),
                   "tool results": 0, "tool calls": 0, "assistant": 0,
                   "user": 0, "summaries": 0}
        for m in self.msgs:
            role = m.get("role")
            text = llm._text_of(m.get("content"))
            if role == "tool":
                buckets["tool results"] += len(text)
            elif role == "assistant":
                for tc in m.get("tool_calls") or []:
                    try:
                        buckets["tool calls"] += len(json.dumps(tc.get("args") or {},
                                                               ensure_ascii=False))
                    except (TypeError, ValueError):
                        buckets["tool calls"] += len(str(tc))
                buckets["assistant"] += len(text)
            elif role == "user":
                if "[Summary of steps" in text[:60]:
                    buckets["summaries"] += len(text)
                else:
                    buckets["user"] += len(text)
        out = [(k, est(v)) for k, v in buckets.items() if v]
        out.sort(key=lambda t: -t[1])
        return out

    # -- prompt prefix ----------------------------------------------------------
    def _sync_memory(self) -> None:
        """Project memory is read into the system prompt once per conversation (and
        again after the history was rewritten). Later changes are appended as a
        note: a changed system prompt makes the server read the whole history
        again, and one recall was enough to reorder the block."""
        if self.worker or not getattr(self.ctx.cfg, "self_improve", True):
            self._mem_block, self._mem_known = "", None
            return
        try:
            from .memory import get_memory
            mem = get_memory(self.ctx)
            block, rows = mem.inject_block(), mem.rows()
            top = {r for r in rows if "\n" + r in block}
            if self._mem_known is None:
                self._mem_block, self._mem_known, self._mem_shown = block, rows, top
                return
            new = sorted(top - self._mem_known)
            gone = sorted(self._mem_shown - rows)
            self._mem_known = self._mem_known | rows
            self._mem_shown = (self._mem_shown | set(new)) - set(gone)
            if new:         # what this chat saved itself is already in its history
                own = "\n".join(str(v) for m in self.msgs for tc in m.get("tool_calls") or []
                                if tc.get("name") == "remember" and isinstance(tc.get("args"), dict)
                                for v in tc["args"].values())
                new = [r for r in new if r.partition("] ")[2] not in own]
            if new or gone:
                self._push({"role": "user", "content": "\n".join(
                    [MEM_NOTE] + new + ["removed: " + r for r in gone])})
        except Exception:
            pass                        # memory is a bonus; never break a run

    def _sync_plan(self) -> None:
        """Tell the model when plan mode was switched. The last note in the history
        is the state it knows, so a restart or a compaction needs no extra care."""
        on, last = bool(getattr(self.ctx, "plan_mode", False)), ""
        for m in reversed(self.msgs):
            c = m.get("content")
            if m.get("role") == "user" and isinstance(c, str) and c.startswith(PLAN_NOTE):
                last = c
                break
        if on != last.startswith(PLAN_NOTE + "ON"):
            self._push({"role": "user", "content": PLAN_ON if on else PLAN_OFF})

    # -- the loop ---------------------------------------------------------------
    def run(self, user_text: str, media: list | None = None) -> str:
        """One user turn; records the run's outcome on the hub record so the
        graph shows every instance's state without touching the loop body."""
        self.tools_this_turn = 0
        self._hard_fail = 0            # the give-up latch is per run: the main agent
        self._hard_fail_noted = False  # lives for the whole chat
        self._overflows = 0
        self._stuck = False
        if not self.worker:
            # Settings can change max_steps while the server runs — honour it
            # on the next run, and tell the user when the new limit is tiny.
            try:
                self.max_steps = max(1, int(self.ctx.cfg.max_steps or 50))
            except (TypeError, ValueError):
                pass
        if not self.worker:
            try:
                from .checkpoint import get_book
                get_book(self.ctx).begin_turn()
            except Exception:
                pass
        self._status("running")
        if not self.worker:
            try:   # a malformed hooks.json silently disables the user's
                from . import hooks    # guards — say so once per run instead
                err = hooks.load_errors(self.ctx.root)
                if err:
                    self.ctx.ui.note(f"hooks.json failed to parse — hooks are INACTIVE: {err}")
            except Exception:
                pass
            try:   # what the project's config file was not allowed to decide
                from .config import all_warnings
                cfg_warn = all_warnings(self.ctx.cfg, self.ctx.root)
                if cfg_warn != getattr(self.ctx, "_cfg_warned", []):
                    self.ctx._cfg_warned = cfg_warn     # once per chat, not per run
                    for w in cfg_warn:
                        self.ctx.ui.note(w)
            except Exception:
                pass
        try:
            result = self._run(user_text, media)
        except llm.Interrupted:
            self._status("stopped")
            raise
        except Exception:
            self._status("error")
            raise
        finally:
            # a persist failure must never REPLACE the run's result/exception
            try:
                self._persist()
            except Exception:
                pass
        if result == "[stopped by user]":
            self._status("stopped")
        elif result.startswith("[provider error]"):
            self._status("error")
        elif self._hit_limit:
            self._hit_limit = False
            self._status("limit")
        elif self._stuck:               # halted by the repeat guard: not "done"
            self._status("limit")
        else:
            self._status("done")
        return result

    def _run(self, user_text: str, media: list | None = None) -> str:
        content: list = [{"type": "text", "text": str(user_text)}]
        if media:
            content += list(media)
        self._push({"role": "user", "content": content})
        from . import presence
        presence.on_start(self)    # who else is working right now
        if self._inst is not None and not self.worker and not self._inst.get("label"):
            self.ctx.hub.update(self.id, label=" ".join(str(user_text).split())[:100])
        if not self.worker:
            # job notices (jobs.notify_done) need the main agent whether or
            # not memory injection is on or succeeds
            self.ctx.last_main_agent = self
            # a chat's agent outlives Settings changes: the worker limit and the
            # model list in the prompt must be today's, not the first turn's
            self.system = prompt.build_system(self.ctx, self.tools,
                                              extra=self._extra_system,
                                              lazy=self._lazy)
        self._sync_memory()

        for step in range(self.max_steps):
            if self.interrupt.is_set():
                _am = {"role": "assistant", "content": "[stopped]"}
                if self._served_by:
                    _am["model"] = self._served_by
                self._push(_am)
                return "[stopped by user]"

            self._drain_inbox()   # human "say" messages land before the next call
            self._tick(step + 1)
            self._pre_step_hook()   # serve: a /compact asked for mid-run folds history HERE
            self._maybe_compact()
            if self._mem_known is None:
                self._sync_memory()     # just compacted: the prompt is new anyway
            self._sync_plan()
            provider = self.ctx.provider_for(self.role, owner=self, model=self.model)
            # snapshot the tool mode ONCE per step: parallel workers share the
            # cached provider and another thread may flip .native mid-step
            # (downgrade) — re-reading it below would mix tool modes
            live_stream = bool(provider.native)
            if (not live_stream and media and not self.worker
                    and not getattr(provider, "sees_images", False)
                    and not getattr(self, "_img_note", False)):
                # prompt/text mode flattens content to text (wire_prompt ->
                # _text_of): an attached image becomes the placeholder string
                # '[image attached]' and the model genuinely cannot see it.
                # That silent drop read to a user as "the image never arrived"
                # (2026-12-09, second PC). Not gated on step 0: tool_mode
                # 'auto' only discovers the server cannot do native calls
                # DURING the first call (provider.downgraded flips mid-call),
                # so the honest moment is the first step that actually ran
                # in prompt mode — note once per run then.
                if any(isinstance(x, dict) and x.get("type") == "image"
                       for x in media):
                    self._img_note = True
                    try:
                        self.ctx.ui.note(
                            "prompt/text mode: the attached image is NOT visible "
                            "to the model (only a text placeholder is) \u2014 run "
                            "the server with --enable-auto-tool-choice (or set "
                            "tool_mode native against a tool-capable server) "
                            "to send images")
                    except Exception:
                        pass
            sys_txt = self.system
            if getattr(self, "_mem_block", ""):
                sys_txt += "\n\n" + self._mem_block
            sys_msg = {"role": "system",
                       "content": sys_txt + ("" if live_stream else
                       "\n" + prompt.FORMAT_SPEC + prompt.tools_spec(self.tools))}
            wired = [sys_msg] + self.msgs
            tools = self.schemas if live_stream else ()
            # In prompt mode we stream nothing: the model may open a tool block
            # mid-sentence and the user must never watch that being typed.
            on_delta = self.ctx.ui.delta if live_stream else None
            on_reasoning = (getattr(self.ctx.ui, "reasoning", None)
                            if live_stream else None)
            # prompt-processing progress (llama-server): only providers whose
            # chat() takes it, only while the step streams to the user
            on_progress = (getattr(self.ctx.ui, "prompt_progress", None)
                           if live_stream and getattr(provider, "supports_progress", False) else None)
            prog_kw = {"on_progress": on_progress} if on_progress is not None else {}
            # tool-call arguments as they stream (native calls only): the user
            # sees "writing edit_file…" instead of a silent screen for minutes
            on_draft = (getattr(self.ctx.ui, "tool_draft", None)
                        if live_stream and getattr(provider, "supports_tool_draft", False) else None)
            if on_draft is not None:
                prog_kw["on_tool_draft"] = on_draft
            # Did this step show the user anything yet? Re-running a step that
            # already streamed would duplicate output, so model fallback below
            # only fires while this stays False.
            streamed = [False]
            shown = []              # the answer text it streamed
            self._think = []        # a retried step starts its thinking afresh
            if on_delta is not None:
                _od = on_delta

                def on_delta(t, _f=streamed, _cb=_od, _s=shown):
                    _f[0] = True
                    _s.append(str(t or ""))
                    _cb(t)
            if on_reasoning is not None:
                # reasoning counts as "showed the user something": a retry
                # after a mid-stream reset would re-stream the whole thinking
                # block otherwise (the streamed guard only saw content)
                _orn = on_reasoning

                def on_reasoning(t, _f=streamed, _cb=_orn, _tb=self._think):
                    _f[0] = True
                    _tb.append(str(t or ""))
                    _cb(t)

            reply = None    # set by the first chat() below; the error paths read it
            shown_all = live_stream     # False once the bubble misses part of the reply
            try:
                try:
                    reply = provider.chat(wired, tools=tools, on_delta=on_delta,
                                          interrupt=self.interrupt,
                                          temperature=self.ctx.cfg.temperature,
                                          on_reasoning=on_reasoning, **prog_kw)
                    if getattr(reply, "vision_off", False):
                        self.ctx.ui.info("this model server cannot read images (no mmproj?) — "
                                         "images are now sent as a text note; turn off "
                                         "'Model can see images' in settings")
                except llm.ToolModeUnsupported as e:
                    if live_stream and getattr(provider, "auto", False) and not provider.native:
                        # tool_mode=auto and the server refused native tools: the
                        # provider is now in prompt mode, so redo this step and the
                        # request is rebuilt (FORMAT_SPEC, no schemas, no streaming)
                        continue
                    # tool_mode=native forbids the fallback; retrying is pointless.
                    return f"[provider error] {e}"
            except llm.Interrupted:
                _am = {"role": "assistant", "content": "[stopped]"}
                if self._served_by:
                    _am["model"] = self._served_by
                self._push(_am)
                return "[stopped by user]"
            except llm.ProviderError as first:
                limit = llm.overflow_limit(first)
                if (limit is not None and not streamed[0] and self._overflows < 3
                        and self._shrink_after_overflow(limit)):
                    continue        # same step again, with a history that fits
                if streamed[0]:
                    # A mid-stream drop (connection reset part-way through the
                    # answer): a normal retry would stream the whole reply a
                    # SECOND time into the same bubble. When the error is
                    # transient or fallbacks are configured, allow ONE silent
                    # retry (on_delta=None — nothing re-streams into the
                    # bubble); the partial goes into history only when we
                    # finally give up. Never more than once.
                    if (getattr(first, "transient", False)
                            or getattr(self.ctx.cfg, "fallback_models", None)):
                        self.ctx.ui.info("the model's reply was cut off mid-stream — asking again")
                        try:
                            self._note_event("provider_retries")
                            reply = provider.chat(wired, tools=tools, on_delta=None,
                                                  interrupt=self.interrupt,
                                                  temperature=self.ctx.cfg.temperature)
                        except llm.Interrupted:
                            _am = {"role": "assistant", "content": "[stopped]"}
                            if self._served_by:
                                _am["model"] = self._served_by
                            self._push(_am)
                            return "[stopped by user]"
                        except (llm.ProviderError, llm.ToolModeUnsupported):
                            reply = None    # give up below: partial + report
                        # only the first half was streamed: final() must show
                        # the whole answer (the CLI prints nothing otherwise)
                        shown_all = False
                        if reply is None:
                            part = getattr(first, "partial", "")
                            if part:
                                # The user SAW this half-answer; without pushing
                                # it the model's history has no trace of it and
                                # the next turn contradicts what is on screen.
                                self._push({"role": "assistant",
                                            "content": part + "\n\n[stream interrupted]"})
                            return f"[provider error] {first}"
                    else:
                        part = getattr(first, "partial", "")
                        if part:
                            # The user SAW this half-answer; without pushing it the
                            # model's history has no trace of it and the next turn
                            # contradicts what is on screen.
                            self._push({"role": "assistant",
                                        "content": part + "\n\n[stream interrupted]"})
                        return f"[provider error] {first}"
                # 429/502/503/504 and connection-level failures (server down/
                # restarting/overloaded, err.transient) get up to 2 retries with
                # backoff (Retry-After honored, jitter so parallel workers don't
                # stampede in lockstep); everything else keeps the old single 1s
                # retry — model reloads and GPU contention clear on their own.
                # Skipped when the silent mid-stream retry above already
                # recovered (reply set) — that retry is the whole budget there.
                if reply is None:
                    e = first
                    # a spent usage limit stays spent for hours: no retries
                    for attempt in (() if getattr(first, "quota", False) else (1, 2)):
                        d = _retry_delay(e, attempt)
                        pause = 1.0 if d is None else d + random.uniform(0, 1)
                        # say it: with a long request_timeout this can go on for
                        # minutes, and a silent wait reads as a hung agent
                        self.ctx.ui.info(f"model server problem ({' '.join(str(e).split())[:160]}) "
                                         f"— retry {attempt} in {pause:.0f}s")
                        if self._pause(pause):
                            _am = {"role": "assistant", "content": "[stopped]"}
                            if self._served_by:
                                _am["model"] = self._served_by
                            self._push(_am)
                            return "[stopped by user]"
                        self._note_event("provider_retries")
                        try:
                            reply = provider.chat(wired, tools=tools, on_delta=on_delta,
                                                  interrupt=self.interrupt,
                                                  temperature=self.ctx.cfg.temperature,
                                                  on_reasoning=on_reasoning)
                            break
                        except llm.Interrupted:
                            _am = {"role": "assistant", "content": "[stopped]"}
                            if self._served_by:
                                _am["model"] = self._served_by
                            self._push(_am)
                            return "[stopped by user]"
                        except (llm.ProviderError, llm.ToolModeUnsupported) as e2:
                            e = e2
                            # streamed[0]: a retry that already streamed part-way
                            # must not be re-run (duplicate output) — bail to
                            # fallback; same for a tool-mode refusal (retrying is
                            # pointless) and once the 2-retry budget is spent.
                            # A second full request_timeout (5 min each by
                            # default) is the end too: the server is not coming back
                            if (d is None or attempt == 2 or streamed[0]
                                    or getattr(e2, "timed_out", False)
                                    or isinstance(e2, llm.ToolModeUnsupported)):
                                break
                if (reply is None and isinstance(e, llm.ToolModeUnsupported) and live_stream
                        and not streamed[0] and getattr(provider, "auto", False)
                        and not provider.native):
                    continue          # auto provider downgraded on a retry: rebuild the step
                if reply is None:
                    # cfg.fallback_models: ordered fallbacks for the main agent.
                    # Only on a pre-stream ProviderError (mid-stream would
                    # duplicate output); a success sticks for the whole run.
                    if not streamed[0] and not self.worker:
                        cur = str(self.model or "")
                        for fb in [str(x or "").strip()
                                   for x in (getattr(self.ctx.cfg, "fallback_models", []) or [])]:
                            if not fb or fb == cur or streamed[0]:
                                continue
                            if not self.ctx.fallback_ok(self.role, fb):
                                continue      # an id of the project's server, not this chat's
                            try:
                                cand = self.ctx.provider_for(self.role, owner=self, model=fb)
                                nlive = bool(cand.native)
                                w2 = wired
                                if nlive != live_stream:   # system prompt follows tool mode
                                    sys2 = dict(wired[0])
                                    sys2["content"] = sys_txt + (
                                        "" if nlive else
                                        "\n" + prompt.FORMAT_SPEC + prompt.tools_spec(self.tools))
                                    w2 = [sys2] + wired[1:]
                                reply = cand.chat(w2, tools=(self.schemas if nlive else ()),
                                                  on_delta=(on_delta if nlive else None),
                                                  interrupt=self.interrupt,
                                                  temperature=self.ctx.cfg.temperature,
                                                  on_reasoning=(on_reasoning if nlive else None))
                                self.model = fb
                                provider = cand
                                self._note_event("fallback_switches")
                                live_stream = shown_all = nlive
                                self.ctx.ui.note(f"model failed — switched to fallback '{fb}'")
                                break
                            except llm.Interrupted:
                                self._push({"role": "assistant", "content": "[stopped]"})
                                return "[stopped by user]"
                            except (llm.ProviderError, llm.ToolModeUnsupported):
                                continue
                    if reply is None:
                        part = getattr(e, "partial", "")
                        if part:
                            # a retry that died mid-stream: same history rule —
                            # the user saw the half-answer, the model must too
                            self._push({"role": "assistant",
                                        "content": part + "\n\n[stream interrupted]"})
                        self._quota_hit = bool(getattr(e, "quota", False))
                        return f"[provider error] {e}"

            # which model actually answered (free router stamps rep.served_by;
            # a pinned/role model is the configured one) — shown on the bubble
            # ALWAYS overwrite: keeping the old value when a reply has no stamp
            # left the free router's model on the label after a provider switch
            _sb = getattr(reply, "served_by", "") or ""
            if not _sb:
                try:
                    _sb = self.model_name()
                except Exception:
                    _sb = ""
            self._served_by = str(_sb or "")
            try:
                _e = base_endpoint(self.ctx)
                self._served_for = (_e.provider, _e.base_url, _e.model)
            except Exception:
                self._served_for = None
            # thinking that was not streamed (prompt mode): the reply has it
            if not self._think and getattr(reply, "reasoning", ""):
                self._think = [str(reply.reasoning)]
            # Prompt mode parses blocks out of the text; native mode tries too —
            # a model that writes blocks over a native connection is telling us
            # its tool calling is broken, so we follow it into prompt mode.
            found, errs = [], []
            if not reply.tool_calls:
                found, errs, _ = llm.extract_tool_calls(
                    reply.text, known={t.name for t in self.tools})
            # before usage/speed/tool_start: the order a native step has
            has_calls = bool(reply.tool_calls or found)
            failed = (not has_calls and bool(errs or reply.parse_errors)
                      and self._corrections < 3)
            if not streamed[0]:
                self._show_unstreamed(reply, has_calls or failed, failed)
            elif not shown_all and (has_calls or failed):
                # cut off, then asked again silently: the rest was not shown
                self._show_retry(reply, "".join(shown), failed)
            if reply.prompt_tokens > 0:
                self._last_prompt_tokens = reply.prompt_tokens
                # what compaction can never remove (system prompt, tool schemas,
                # memory, skills): the real count minus the history estimate
                self._sys_overhead = max(0, reply.prompt_tokens - self.est_tokens())
            if reply.prompt_tokens or reply.completion_tokens:
                self._ptok += reply.prompt_tokens
                self._ctok += reply.completion_tokens
                hub = getattr(self.ctx, "hub", None)
                if hub is not None:
                    tot = hub.note_usage(reply.prompt_tokens, reply.completion_tokens)
                    # live cost: let the UI repaint its token chip mid-run
                    # (workers share the hub, so their replies count too)
                    cb = getattr(self.ctx.ui, "usage", None)
                    if cb is not None:
                        try:
                            cb(tot)
                        except Exception:
                            pass
            # speed of this model call (llm.speed_of) for UIs that show it;
            # optional UI method, like usage — the CLI has none
            if getattr(reply, "timing", None):
                sp = getattr(self.ctx.ui, "speed", None)
                if sp is not None:
                    try:
                        sp(dict(reply.timing))
                    except Exception:
                        pass

            # ---- what does this reply want to run? ----
            calls = [{"id": c.id, "name": c.name, "args": c.args} for c in reply.tool_calls]
            parse_errors = list(reply.parse_errors)
            # calls whose args only became usable after repair_json (native
            # calls carry the flag; prompt-mode ones add below)
            repairs = sum(1 for c in reply.tool_calls if getattr(c, "repaired", False))
            if not calls:
                parse_errors.extend(errs)
                if found:
                    # only tool_mode=auto may fall back: a provider configured
                    # native stays native (one JSON answer must not flip the
                    # shared cached provider for every agent using it)
                    if provider.native and getattr(provider, "auto", False):
                        if hasattr(provider, "downgrade_to_prompt"):
                            provider.downgrade_to_prompt()   # mode-lock guarded
                        else:
                            provider.native = False
                            provider.downgraded = True
                        if not self._downgrade_noted:
                            self._downgrade_noted = True
                            self.ctx.ui.info("server/model answered in text tool blocks — "
                                             "continuing in prompt mode")
                    calls = [{"id": f"p{_PCALL_TAG}_{next(_PCALL_SEQ)}",
                              "name": c["name"], "args": c["args"]}
                             for c in found]
                    repairs += sum(1 for c in found if c.get("repaired"))

            if repairs:
                self._note_event("json_repairs", repairs)   # once per reply
            if not calls:
                if parse_errors and self._corrections < 3:
                    self._corrections += 1
                    self._note_event("correction_turns")
                    self._push({"role": "assistant", "content": reply.text})
                    self._push({"role": "user", "content": prompt.CORRECTION_MSG})
                    # no tool_start follows: end the step for a reload here, or
                    # its text is in neither the file nor `live` once the next
                    # step is over. This order: see serve.history_payload
                    over = None if self.worker else getattr(self.ctx.ui, "step_over", None)
                    if over is not None:
                        over()
                    try:
                        self._persist()
                    except Exception:
                        pass
                    self.ctx.ui.note(f"unparsable tool call, asking again ({self._corrections}/3)")
                    continue
                text = reply.text if reply.text.strip() else "(no response)"
                self._corrections = 0
                # The answer belongs in the history: without it the next turn
                # sends back-to-back user messages and compaction never sees
                # what the model actually said.
                _am = {"role": "assistant", "content": text}
                if self._served_by:
                    _am["model"] = self._served_by
                self._push(_am)
                self.ctx.ui.final(text, streamed=shown_all)
                return text

            warn = WARN_MSG if parse_errors else ""
            _am = {"role": "assistant", "content": reply.text,
                   "tool_calls": calls}
            if self._served_by:
                _am["model"] = self._served_by
            self._push(_am)

            # ---- execute the calls: reads in parallel, writes in order ----
            # (each one is stored and its row closed as it ends: _settle_call)
            results = self._exec_calls(calls, self._settle_call)
            # attachments AFTER all tool results: a user message interleaved
            # between two results of one batch breaks the tool-call/result
            # contiguity strict providers (Anthropic, vLLM) require
            for att in self.ctx.drain_attachments():
                part = {k: v for k, v in att.items() if k in ("type", "data_url")}
                self._push({"role": "user", "content": [
                    {"type": "text", "text": att.get("note", "[attached media]")}, part]})

            # ---- failure-loop breaker ----
            nudge = self._loop_note(results)
            if nudge:
                self._push({"role": "user", "content": nudge})
            note, halt = self._repeat_guard(results)
            if halt:
                self._stuck = True
                return self._handoff(prompt.STUCK_NOTE, halt)
            if note:
                self._push({"role": "user", "content": note})

            self._corrections = 0
            if warn:
                self._push({"role": "user", "content": warn})
            if (not self.worker and step >= 7 and not self._used_todo
                    and not self._nudged and len(self.msgs) >= 2):
                self._push({"role": "user", "content": NUDGE_MSG})
                self._nudged = True

            # keep the on-disk session current mid-run: a hard kill between
            # steps costs at most the step in flight. Best-effort: a disk
            # hiccup must not abort the run — run()'s finally retries.
            try:
                self._persist()
            except Exception:
                pass

        self.ctx.ui.note(f"stopped: step limit ({self.max_steps}) reached")
        return self._handoff(prompt.LIMIT_NOTE)

    def _handoff(self, note: str, lead: str = "") -> str:
        """The run ends before the model said it was done (step limit, repeat
        loop): one no-tools call so what it found still reaches the caller.
        `lead` is a line that says why, put in front of the report."""
        self._hit_limit = True
        try:
            self._maybe_compact()        # the last batch may have filled the window
            provider = self.ctx.provider_for(self.role, owner=self, model=self.model)
            reply = provider.chat([{"role": "system", "content": self.system}] + self.msgs
                                  + [{"role": "user", "content": note}],
                                  tools=(), on_delta=None, interrupt=self.interrupt)
            text = reply.text.strip() or "(stopped at step limit)"
            if lead:
                text = f"{lead}\n{text}"
            _sb = getattr(reply, "served_by", "") or ""
            if _sb:
                self._served_by = _sb
            _am = {"role": "assistant", "content": text}
            if self._served_by:
                _am["model"] = self._served_by
            self._push(_am)
            self.ctx.ui.final(text, streamed=False)
            return text
        except Exception:
            return lead or "(stopped at step limit)"

    def _note_event(self, key: str, n: int = 1) -> None:
        """Hub event counter, guarded: a ctx without a hub (unit fakes) must
        never break the loop."""
        hub = getattr(self.ctx, "hub", None)
        if hub is not None:
            try:
                hub.note_event(key, n)
            except Exception:
                pass

    def _pause(self, seconds: float) -> bool:
        """Sleep that Stop (and, for main, Steer) cuts short. True = interrupted."""
        end = time.monotonic() + seconds
        while not self.interrupt.is_set():
            left = end - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(0.1, left))
        return True

    # -- tool execution ----------------------------------------------------------
    def _run_one(self, c: dict) -> tuple:
        """One call, fully gated. Returns (result_text, ok). Safe to run on a
        worker thread: read-level tools touch nothing shared but the UI."""
        own = [t.name for t in self.tools]
        if self.worker and c["name"] not in own:
            # a worker runs only its own kit (read-only by default, see
            # subagent.run_task); the registry holds the whole tree's tools
            known = self.ctx.registry.get(c["name"]) is not None
            return ((f"ERROR: tool '{c['name']}' is not available to you" if known
                     else f"ERROR: unknown tool '{c['name']}'")
                    + f". Available: {', '.join(own)}."), False
        tool = self.ctx.registry.get(c["name"])
        if tool is not None and c["name"] in getattr(self, "_lazy", {}):
            # the model went straight for a lazy tool without searching —
            # load it and let the call through (it already guessed the args)
            self._promote([tool])
        if tool is None:
            return (f"ERROR: unknown tool '{c['name']}'. "
                    f"Available: {', '.join(self.ctx.registry.names())}."), False
        if getattr(self.ctx, "plan_mode", False) and tool.level != "read":
            return PLAN_MSG, False
        if not self._gate(tool, c["args"]):
            return DENIED_MSG, False
        # user hooks (see godgpt/hooks.py): a PreToolUse exit-2 blocks the call
        try:
            blocked, note = hooks.fire(self.ctx.root, "PreToolUse", c["name"], c["args"],
                                       stop=getattr(self.ctx, "interrupt", None))
        except Exception:
            blocked, note = False, ""
        if blocked:
            return f"BLOCKED by PreToolUse hook: {note}", False
        tok = CALL_ID.set(str(c.get("id") or ""))   # run_command reads it (/api/tool/bg)
        try:
            raw = tool.fn(dict(c["args"]), self.ctx)
        except Exception as e:  # a tool blowing up is data for the model, not a crash
            raw = f"ERROR: {type(e).__name__}: {e}"
        finally:
            CALL_ID.reset(tok)
        result = str(raw.get("text", "")) if isinstance(raw, dict) else str(raw)
        # before hooks, UI, history and truncation (which could cut a key in two)
        result = redact.mask(result, self.ctx)
        ok = not result.startswith("ERROR")
        try:
            _, note = hooks.fire(self.ctx.root, "PostToolUse", c["name"],
                                 c["args"], result=result, ok=ok,
                                 stop=getattr(self.ctx, "interrupt", None))
            if note:
                result += "\n" + redact.mask(note, self.ctx)
        except Exception:
            pass
        if c["name"] == "todo" and ok:
            # Live plan: fire the moment the checklist changes. Emitting only
            # from the results loop below means a todo batched with a slow
            # sibling (task fan-out, long run_command) doesn't reach the UI
            # until that sibling finishes. _broadcast is lock-guarded and
            # non-blocking, so emitting from a parallel-read thread is safe.
            self._emit_plan()
        return result, ok

    def _show_unstreamed(self, reply, goes_on: bool, failed: bool = False) -> None:
        """A reply that streamed nothing (text mode): send its thinking, and if
        the run goes on after it also its prose. A last answer goes out through
        ui.final instead. failed: no tool_start follows to end the paragraph."""
        think = str(getattr(reply, "reasoning", "") or "")
        cb = getattr(self.ctx.ui, "reasoning", None)
        if cb is not None and think.strip():
            for i in range(0, len(think), 4000):     # ServeUI cuts an event at 4000
                cb(think[i:i + 4000])
        if not goes_on:
            return
        text = (reply.text.strip() if reply.tool_calls
                else _prose(reply.text, {t.name for t in self.tools}))
        cb = getattr(self.ctx.ui, "delta", None)
        if cb is not None and text:
            cb(text + ("\n\n" if failed else ""))

    def _show_retry(self, reply, shown: str, failed: bool) -> None:
        """A reply cut off after `shown` was asked for again without streaming,
        and the run goes on after it: send the part of its prose the user has
        not seen, or all of it as a new paragraph if it is worded differently."""
        text = (reply.text.rstrip() if reply.tool_calls
                else _prose(reply.text, {t.name for t in self.tools}))
        if text.startswith(shown):
            rest = text[len(shown):]
        elif shown.startswith(text):
            rest = ""
        else:
            rest = "\n\n" + text.strip()
        rest += "\n\n" if failed else ""
        cb = getattr(self.ctx.ui, "delta", None)
        if cb is not None and rest:
            cb(rest)

    def _settle_call(self, c: dict, result: str, ok: bool) -> None:
        """One call of the batch ended: store its result, then close its row.
        In that order: a client may fetch the full result the moment the row
        closes, and providers that reuse ids per step (c0, c1, ...) would get
        an older call's result if this one were not in msgs yet."""
        self._tool_calls_done += 1
        self.tools_this_turn += 1
        self._push({"role": "tool", "tool_call_id": c["id"], "name": c["name"],
                    "content": _trunc(result, _result_limit(self.ctx.cfg, c["name"]))})
        if c["name"] == "todo":
            self._used_todo = True      # the plan event already fired in _run_one
        self.ctx.ui.tool_end(llm.ToolCall(id=c["id"], name=c["name"], args=c["args"]),
                             result, ok)

    def _exec_calls(self, calls: list, on_done=None) -> list:
        """Run this turn's calls and return [(call, result, ok)] in call order.
        on_done(call, result, ok) fires on this thread, in call order, as soon
        as a call and those before it have ended: a quick read must not look
        busy until a slow command after it returns.

        Independent read-only calls fan out onto threads — a codebase survey
        that wants five files stops being five round trips. Anything that can
        write, shell out, or needs the user's answer runs serially, in order.
        tool_start fires for every call up front so the UI shows the batch."""
        for c in calls:
            self.ctx.ui.tool_start(llm.ToolCall(id=c["id"], name=c["name"], args=c["args"]))
        # live activity for the worker strip: which tool(s) this agent is in
        # right now (the hub record is what the Agents tab and strip read)
        if self._inst is not None:
            names = ", ".join(str(c.get("name") or "?") for c in calls[:3])
            if len(calls) > 3:
                names += f" +{len(calls) - 3}"
            self.ctx.hub.update(self.id, doing=f"calling {names}")

        def parallel_ok(c) -> bool:
            t = self.ctx.registry.get(c["name"])
            return (t is not None and t.level == "read"
                    and c["name"] not in ("task", "recall"))

        serial = not getattr(self.ctx.cfg, "parallel_reads", True) or len(calls) < 2
        if not serial and not all(parallel_ok(c) for c in calls):
            serial = True
        if serial:
            out = []
            for c in calls:
                if self.interrupt.is_set():
                    row = (c, "[stopped by user]", False)
                else:
                    row = (c,) + self._run_one(c)
                out.append(row)
                if on_done is not None:
                    on_done(*row)
            return out

        from concurrent.futures import ThreadPoolExecutor
        from concurrent.futures import wait as _fwait
        pool = ThreadPoolExecutor(max_workers=min(4, len(calls)),
                                  thread_name_prefix="godgpt-tool")
        try:
            futs = [pool.submit(self._run_one, c) for c in calls]
            # Stop awareness, mirroring the serial path's per-call check: poll
            # so a Stop stops waiting on the batch instead of blocking on
            # f.result(). Queued futures are cancelled; ones already running
            # keep running (their tools see the interrupt) but their results
            # are replaced with the serial path's "[stopped by user]".
            out = []
            for c, f in zip(calls, futs):
                while not f.done() and not self.interrupt.is_set():
                    _fwait([f], timeout=0.2)
                if self.interrupt.is_set():
                    for g in futs:
                        g.cancel()      # no-op on running and finished ones
                if f.done() and not f.cancelled():
                    row = (c,) + f.result()
                else:
                    row = (c, "[stopped by user]", False)
                out.append(row)
                if on_done is not None:
                    on_done(*row)
            return out
        finally:
            pool.shutdown(wait=False)   # never block the loop on stragglers

    # -- failure-loop breaker ------------------------------------------------------
    def _loop_note(self, results: list) -> str:
        """Notice the two shapes of an agent stuck in a loop — the same failing
        call twice, or a run of failures on different calls — and hand the model
        one blunt instruction to change approach instead of burning the budget."""
        fails = [(c, r) for c, r, ok in results if not ok]
        if len(fails) < 2 and not results:
            self._fail_streak = 0
            return ""
        all_fail = results and all(not ok for _, _, ok in results)
        if not all_fail:
            self._fail_streak = 0
            self._fail_sigs = ()
            return ""
        self._fail_streak = getattr(self, "_fail_streak", 0) + len(fails)
        sig = tuple(sorted(f"{c['name']}:{_args_key(c['args'])}" for c, _ in fails))
        repeated = sig == getattr(self, "_fail_sigs", ())
        self._fail_sigs = sig
        if self.worker:
            if self._fail_streak >= 4:
                return LOOP_NOTE_WORKER
            return ""
        if repeated or self._fail_streak >= 5:
            self._fail_streak = 0
            return LOOP_NOTE
        return ""

    # -- same-call repeat breaker -----------------------------------------------------
    def _repeat_guard(self, results: list) -> tuple:
        """The failure breaker above misses a worker stuck on a call that keeps
        SUCCEEDING with the same output (polling a file that never changes).
        Identical calls + identical results step after step: nudge, then for a
        worker halt with a report — its step budget would only be burned
        proving it is stuck. Returns (note_to_push, halt_to_return)."""
        sig = tuple(sorted(f"{c['name']}:{_args_key(c['args'])}:{hash(str(r)) & 0xffff:04x}"
                           for c, r, ok in results if ok))
        if sig and sig == getattr(self, "_rep_sigs", ()):
            self._rep_streak = getattr(self, "_rep_streak", 0) + 1
        else:
            self._rep_streak = 0
        self._rep_sigs = sig
        if not sig:
            return "", ""
        if self.worker and self._rep_streak >= 3:
            return "", (f"[stopped: repeated the same tool call {self._rep_streak + 1} "
                        "times with no change — the wait never ends]")
        if self.worker and self._rep_streak >= 2:
            return REPEAT_NOTE_WORKER, ""
        if not self.worker and self._rep_streak >= 3:
            self._rep_streak = 0        # re-nudge only after another 3, don't spam
            return REPEAT_NOTE, ""
        return "", ""

    # -- plan / diff events -----------------------------------------------------------
    def _emit_plan(self) -> None:
        """Push the todo plan to the UI so the chat can pin a live checklist."""
        cb = getattr(self.ctx.ui, "plan", None)
        if cb is None:
            return
        try:
            cb(list(getattr(self.ctx, "todo", []) or []), self.worker)
        except Exception:
            pass

    # -- approval policy ---------------------------------------------------------
    def _gate(self, tool: Tool, args: dict) -> bool:
        """Reads are free; auto/yolo lets everything through; 'ask' bothers the
        user only for write/shell/media and remembers the answer — per tool, or
        for run_command per command prefix ('run:git' approves any git command)."""
        if tool.level == "read" or self.ctx.safety in ("auto", "yolo"):
            return True
        # run_command is approved per prefix only: a bare 'run_command' entry
        # (old 'Always' clicks, hand-written allowed_tools) would approve every
        # command, chained ones included, so it is ignored here.
        if tool.name != "run_command" and tool.name in self.ctx.session_allow:
            return True
        prefix = _cmd_prefix(tool.name, args)
        if prefix and f"run:{prefix}" in self.ctx.session_allow:
            return True
        decision = self.ctx.ui.approve(tool, args)
        if decision == "all":
            if tool.name != "run_command":
                self.ctx.session_allow.add(tool.name)
            elif prefix:
                self.ctx.session_allow.add(f"run:{prefix}")
            else:
                # no safe prefix (chained/piped/redirected): Always = Allow once
                self.ctx.ui.note("approved once only: this command chains, pipes or "
                                 "redirects, so it will be asked again next time")
            return True
        return bool(decision)

    # -- context compaction --------------------------------------------------------
    def _maybe_compact(self) -> None:
        """Auto path: compact only when the estimate crosses the budget.
        Workers skip SOFT compaction (short by design; no bookkeeping calls)
        but still reach the HARD pre-send guard below — a long worker run
        that overflows the window kills the run, and the fresh-agent retry
        overflows identically."""
        if not self.worker and len(self.msgs) < 8:
            return
        try:
            est = max(self._last_prompt_tokens or 0, self.est_tokens())
            window = self._window()
            budget = int(window * self.ctx.cfg.compact_ratio)
            # Compaction only shrinks HISTORY; the system prompt + tool schemas
            # (_sys_overhead, measured from real prompt_tokens) stay. Comparing the
            # raw prompt size fired every step once overhead alone crossed the
            # budget. History may use what overhead leaves, floored at half the
            # budget so a huge overhead (or an under-set context) can't make
            # a tiny history 'over budget'. With overhead < budget/2 this is the
            # old total-vs-budget rule exactly.
            hist = max(est - self._sys_overhead, self.est_tokens())
            # slack: history room the window still allows once the
            # un-compactable overhead (system prompt, tool schemas, memory)
            # is subtracted. slack <= 0 means the prompt alone fills the
            # window — compaction cannot help, so stay lenient (old rule)
            # instead of re-summarizing every step to no effect.
            slack = window - self._sys_overhead
            # Hard pre-send guard: the real prompt (history + overhead) at or
            # over the window must trigger a compaction attempt even when the
            # thrash guard holds — the provider rejects an oversized request
            # outright and the chip would just read >100%. It fires a little
            # BEFORE the window: the reply needs room too, and new tool results
            # are only estimated (dense code runs under 3.5 chars per token).
            limit = window - self._reserve(window)
            hard = window > 0 and slack > 0 and (est >= limit
                                                 or self.est_tokens() + self._sys_overhead >= limit)
            # Workers only obey the hard guard: a soft "over budget" is normal
            # for them and must not spend a summarizer call, but a real
            # overflow would 400 the request and kill the run.
            if self.worker and not hard:
                return
            # Floor: history may use what overhead leaves, floored at half the
            # budget so a huge overhead can't make a tiny history 'over
            # budget' — but never so high that overhead + floor crosses the
            # window (that was how 203k/200k slipped through).
            floor = budget // 2 if slack <= 0 else min(budget // 2, slack)
            if not hard and hist <= max(budget - self._sys_overhead, floor):
                return
            # thrash guard (auto only): the last compaction barely shrank the
            # history, so another one now would just re-summarize the summary.
            # Wait until history has grown 25% past where that one left it.
            # The hard guard bypasses it: re-summarizing beats a provider 400.
            if (not hard and self._compact_ineffective
                    and hist < self._compact_est_at * 1.25):
                return
            # hard-fail latch: a hard compaction whose result STILL does not
            # fit (e.g. one oversized tail message) would re-run the
            # summarizer + archive write EVERY step forever — the thrash
            # guard does not apply to hard compactions. After 2 consecutive
            # such failures stop attempting it (noted once) until the history
            # has grown 25%, i.e. until there is something new to shrink; run()
            # and hydrate() reset the latch.
            if (hard and self._hard_fail >= 2
                    and self.est_tokens() < self._compact_est_at * 1.25):
                if not self._hard_fail_noted:
                    self._hard_fail_noted = True
                    try:
                        self.ctx.ui.note("context still over budget after compaction — "
                                         "stopping compaction attempts for now "
                                         "(the history contains something too large to shrink)")
                    except Exception:
                        pass
                return
        except Exception:
            return
        self._compact()
        if hard and not self.interrupt.is_set():
            # did the hard compaction actually get us under the window? If not
            # (one long turn: the tail itself is too big), cut old tool output;
            # if even that fails count it (the latch above stops after 2)
            if self.est_tokens() + self._sys_overhead >= limit:
                self._trim_results(int(limit * 0.7) - self._sys_overhead)
            if self.est_tokens() + self._sys_overhead >= limit:
                self._hard_fail += 1
            else:
                self._hard_fail = 0

    def _window(self) -> int:
        """Context window of the endpoint this agent really talks to: its
        per-task model pick counts, and so does a smaller window the server
        reported (llm.window_of)."""
        return llm.window_of(self.ctx.endpoint_of(self.role, self.model))

    def _reserve(self, window: int) -> int:
        """Tokens kept free for the reply and for estimate error."""
        want = int(getattr(self.ctx.cfg, "max_tokens", 0) or 0)
        return max(min(window // 10, 8192), min(want, window // 4))

    def _trim_results(self, target: int) -> bool:
        """Cut tool results, oldest first, until the history estimate is at most
        `target` tokens. Calls and results stay paired, so the wire format holds.
        The newest results go last. Returns True if anything was cut."""
        idx = [i for i, m in enumerate(self.msgs) if m.get("role") == "tool"]
        mark = "\n...[dropped to fit the context window — call the tool again if you need it]"
        cut = False
        for group, keep in ((idx[:-2], 300), (idx[-2:], 2000), (idx[-2:], 300)):
            for i in group:
                if self.est_tokens() <= target:
                    break
                text = llm._text_of(self.msgs[i].get("content"))
                if len(text) <= keep + len(mark):
                    continue
                self.msgs[i] = dict(self.msgs[i], content=text[:keep] + mark)
                self._hist_chars -= len(text) - keep - len(mark)
                cut = True
        if cut:
            self._recount()              # also makes the next persist rewrite the file
            self._last_prompt_tokens = 0
            self._reset_provider_session()
        return cut

    def _shrink_after_overflow(self, limit: int) -> bool:
        """The server refused the prompt for size. Remember its real window (the
        configured one was wrong, or our estimate was), shrink the history and
        say whether sending the step again makes sense."""
        self._overflows += 1
        ep = self.ctx.endpoint_of(self.role, self.model)
        conf = int(ep.context or 0)
        llm.note_ctx_limit(ep, limit)
        msg = "the prompt did not fit the model server's context window"
        if limit:
            msg += f" ({limit} tokens"
            msg += f"; configured: {conf} — lower 'context' for this endpoint)" if conf > limit else ")"
        self.ctx.ui.note(msg + " — compacting and trying again")
        before = self.est_tokens()
        self._compact()
        if self.interrupt.is_set():
            return True                  # the loop's own stop check ends the run
        goal = int(before * 0.6)
        if self.est_tokens() > goal:
            self._trim_results(goal)
        return self.est_tokens() < before * 0.95

    def _reset_provider_session(self) -> None:
        """The history was just rewritten (compaction/trim). A provider that
        keeps the conversation server-side (claude-cli --resume) must start a
        fresh session, or it keeps the uncompacted history and the next step
        overflows again ('prompt too long')."""
        provs = list((getattr(self, "_cli_prov", None) or {}).values())
        try:
            over = self.ctx.provider_override.get(self.role)
        except Exception:
            over = None
        if over is not None and not any(p is over for p in provs):
            provs.append(over)
        for prov in provs:
            fn = getattr(prov, "reset_session", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass

    def endpoint_changed(self) -> None:
        """The chat's endpoint was switched (serve_cmds.switch_chat_override):
        drop everything that still describes the old one."""
        self._reset_provider_session()
        self._cli_prov = {}
        self.model = None                # a fallback that stuck named the old server's model
        self.system = prompt.build_system(self.ctx, self.tools, worker=self.worker,
                                          extra=self._extra_system)
        hub = getattr(self.ctx, "hub", None)
        if hub is not None and self.id is not None:
            hub.update(self.id, model=self.model_name())

    def _mark_compact(self, before: int, after: int) -> None:
        """Record a compaction's effect for the auto thrash guard: <10% shrink
        marks it ineffective (auto waits for 25% growth past `after`); a real
        shrink clears the mark. Manual /compact records too but is never gated."""
        self._compact_est_at = after
        self._compact_ineffective = after > before * 0.9

    def _compact(self, keep_frac: float = 0.45) -> bool:
        """Collapse everything between the original request and a tail window
        worth keep_frac of the budget into one summary (the auto path and a
        manual /compact share this). The tail must start on a user message so
        the wire format never sees an assistant-with-calls or a tool result
        without its call. Returns True if the history actually shrank."""
        if len(self.msgs) < 4:
            return False
        i, mid, pin = 0, [], 0
        hist_before = self.est_tokens()
        # visible progress: the summarizer call can take a while and the
        # history is untouched until it returns — say so on the status strip
        # and in the console so the UI is never silently frozen
        try:
            if self._inst is not None:
                self.ctx.hub.update(self.id, doing="compacting context…")
            self.ctx.ui.info(f"compacting context (~{hist_before} est tokens, "
                             "summarizing the middle of the history)…")
        except Exception:
            pass
        try:
            budget = int(self._window() * self.ctx.cfg.compact_ratio)
            need = budget * 3.5 * keep_frac
            msgs, n = self.msgs, len(self.msgs)
            cum, w = 0, n
            while w > 0 and cum < need:  # walk back to the tail window
                w -= 1
                cum += _msg_chars(msgs[w])
            # Tail start: the first user message inside the window (the
            # classic layout [request, summary, tail]); with none there (one
            # long tool-only turn), the first non-tool message, so a tool
            # result never loses its call.
            i = next((k for k in range(max(w, 1), n) if msgs[k].get("role") == "user"), n)
            if i >= n:
                i = next((k for k in range(max(w, 1), n) if msgs[k].get("role") != "tool"), n)
            # If the tail does not start on a REAL user message, the request
            # driving it lies before the window: pin it verbatim and summarize
            # around it. (Keeping the whole tail from that request instead —
            # the old rule — made a long single-request run "compact" only the
            # previous summary, forever: history ~82704 → ~82856.)
            pin = 0
            if i < n and (msgs[i].get("role") != "user" or _is_injected(msgs[i])):
                pin = next((k for k in range(i - 1, 0, -1)
                            if msgs[k].get("role") == "user" and not _is_injected(msgs[k])), 0)
            mid = (msgs[1:pin] + msgs[pin + 1:i]) if pin else msgs[1:i]
            if i >= n or not mid:
                # nothing to fold: guard auto
                self._mark_compact(hist_before, hist_before)
                return False
            try:    # dropped middle stays searchable; must never break compaction
                from .rag import archive_transcript
                archive_transcript(self.ctx,
                                   getattr(self.ctx, "session_name", "") or "session", mid)
            except Exception:
                pass
            dump = _compact_dump(mid)
            prov = self.ctx.provider_for("summarizer")
            summary = prov.chat(
                [{"role": "system", "content": COMPACT_SYSTEM},
                 {"role": "user", "content": dump}],
                tools=(), on_delta=None, interrupt=self.interrupt).text
            self.msgs = ([msgs[0]] + ([msgs[pin]] if pin else [])
                         + [{"role": "user", "ts": round(time.time(), 3),
                             "content": f"[Summary of steps 1..{len(mid)}]\n{summary}"}]
                         + msgs[i:])
            self._recount()
            self._last_prompt_tokens = 0
            self._reset_provider_session()
            after = self.est_tokens()
            self._mark_compact(hist_before, after)
            # history before/after (like-for-like; the old note compared the
            # full prompt incl. system overhead against history alone)
            self._persist()   # manual /compact has no run loop to persist this
            self.ctx.ui.note(f"context compacted (history ~{hist_before} → ~{after} est tokens"
                             + (f", +~{self._sys_overhead} system" if self._sys_overhead else "")
                             + "); tool output details dropped, re-read files if needed")
            return True
        except llm.Interrupted:
            # Stop pressed while the summarizer ran: the history is still
            # INTACT — do not fall into the blunt-placeholder path, which
            # would irreversibly condense it and swallow the stop for one
            # more step. The loop ends on this interrupt anyway.
            return False
        except Exception:
            # The summarizer is a bonus: without it the history still has to fit,
            # so drop the middle with a blunt placeholder instead of losing the run.
            try:
                if i > 1 and mid:
                    self.msgs = ([self.msgs[0]] + ([self.msgs[pin]] if pin else [])
                                 + [{"role": "user", "ts": round(time.time(), 3),
                                     "content": f"[{len(mid)} earlier messages condensed: "
                                                "context over budget; specifics lost]"}]
                                 + self.msgs[i:])
                    self._recount()
                    self._last_prompt_tokens = 0
                    self._reset_provider_session()
                    self._mark_compact(hist_before, self.est_tokens())
                    self._persist()   # same: survive reload/restart
                    return True
            except Exception:
                pass
            return False
