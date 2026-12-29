"""GodGPT2 over HTTP: the same agent loop, driven from a browser.

Plain stdlib HTTP + Server-Sent Events (CORS open, for local dev):
  GET  /health /api/state /api/events /api/config /api/models /api/stats
       /api/history[?name=session-….jsonl]  /api/sessions
  POST /api/run {text, media?}  POST /api/stop  POST /api/approve {id, decision, session}
  POST /api/config {…settings, persist:true}   POST /api/rag {action,…}
  POST /api/session/new  — archive + forget the saved conversation
  POST /api/session/open {name} — archive the current one, resume an archived one
  POST /api/steer {text, media?} — interrupt the current run and start this message next
  POST /api/restart {reason} — move onto the code on disk (godgpt/restart.py)
  POST /api/agent/say {id, text, session?} — talk to one live agent (main or worker)
  POST /api/agent/rerun {id, session?} — start a finished worker's job again (background)
  GET  /api/agents/<id>?report=1 — a finished worker's full report
  POST /api/chat/fork {from, upto? | turn?, key?} — copy a chat (up to a turn) into a new one
  POST /api/chat/cut {session?, turn, key?} — archive the chat, then drop what follows the turn
  POST /api/transcribe {audio, name?, mime?} — voice dictation -> text (stt.py chain)
  POST /api/dictate {action: start|poll|stop, language?, id?} — live dictation from this
       PC's microphone (winspeech.py); pages open on this PC only, never a phone
Parallel chats: /api/state, /api/run, /api/steer, /api/stop, /api/events,
/api/history, /api/agents[/id], /api/session/new|open all take an
optional session (query or body, default "main"; unknown id -> 404; /api/agents
also takes session=all — every chat's tree at once, records tagged with chat). Chats are
created/closed/listed with POST /api/chat/new, POST /api/chat/close {id}
(closing 'main' with another chat open resets it: conversation archived,
worker and id stay alive) and GET /api/chats; each chat has its own conversation, worker thread and
.godgpt/session-<id>.jsonl while the model endpoint and config stay shared.
The conversation itself lives in <root>/.godgpt/session.jsonl (agent.persist_msgs):
a restarted server hydrates the new Agent from it, /api/history replays it.
ServeUI implements the Agent's UI protocol by broadcasting every event as SSE
to all /api/events clients; approvals block until a browser POSTs a decision.
/api/config changes the live cfg/Ctx (agents pick it up on their next call) and
optionally merges the touched keys back into the JSON file the config came from.
Command/logic helpers (slash commands, chat/session lifecycle,
config payloads, origin gate) live in serve_cmds.py and are re-imported
here, so every `from .serve import ...` call site keeps working.
"""
from __future__ import annotations

import json
import os
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import __version__, llm
from . import media as _media
from .media import MIME_BY_EXT

_IMG_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}

# Largest POST body we will buffer. media[] rides in the same JSON body as
# base64 (~4/3 inflation) and each image is capped at media.MAX_IMAGE_BYTES
# = 4 MB decoded, so 64 MB carries ~12 max-size attachments — comfortably a
# media-heavy message. The old 200 MB cap bought nothing: a few concurrent
# bodies that big OOM the server and kill every conversation.
_MAX_BODY = 64_000_000

# v1.1: the LAN pairing listener arms a 15 s socket timeout in setup() that
# also covers the body read. A phone behind a flaky link (cellular via a
# Tailscale route) can stall a single recv of a multi-MB media upload for
# longer than that; the handler then closes mid-upload and the phone sees
# ECONNRESET ("Write failed, errno 104") instead of an answer. Once the
# request line and headers have parsed, a POST may legitimately still be
# uploading: re-arm this generous per-recv idle deadline for the body
# (the same one the SSE writer uses). A connection that never sends a
# request line at all still dies at LAN_IO_TIMEOUT.
_LAN_POST_IDLE = 120.0


def _image_part_from_client(m: dict) -> dict | None:
    """Validate client-supplied media[] and build an image content part.
    Returns None when the entry is not an image; raises ValueError on
    malformed base64 or oversize payloads. The mime is allowlisted (a comma
    in it would break llm.py's first-comma data URL split) and the DECODED
    size is capped at media.MAX_IMAGE_BYTES (shrunk to fit when Pillow can)."""
    import base64 as _b64
    from . import media
    name = str(m.get("name") or "file")
    mime = str(m.get("mime") or "").lower()
    ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if not (mime.startswith("image/") or ext in _IMG_EXT):
        return None
    try:
        raw = _b64.b64decode(str(m.get("data") or ""), validate=True)
    except Exception:
        raise ValueError(f"attached image {name}: data is not valid base64")
    good = media.sanitize_image_mime(mime, ext)
    if raw[:2] == b"BM" or len(raw) > media.MAX_IMAGE_BYTES:
        # a photo straight off a phone or a BMP from the clipboard: convert it
        # instead of refusing (or sending BMP bytes labelled image/png)
        got = media.shrink_image(raw)
        if got is not None:
            good, raw = got
        elif raw[:2] == b"BM":
            raise ValueError(f"attached image {name}: BMP is not supported — "
                             "save it as png or jpg first")
    if len(raw) > media.MAX_IMAGE_BYTES:
        raise ValueError(f"attached image {name} is too large "
                         f"({len(raw) // 1_000_000} MB > {media.MAX_IMAGE_BYTES // 1_000_000} MB limit)")
    b64 = _b64.b64encode(raw).decode("ascii")
    return {"type": "image", "data_url": f"data:{good};base64,{b64}", "name": name}


# Events a slow client must never lose: each one opens or closes something the
# page (or a blocked agent) waits for. Everything else is progress.
_CRITICAL = frozenset(("done", "error", "agent_final", "approval_req", "ask_req",
                       "approval_closed", "ask_closed"))
# chat-wide STATUS frames: never stamped with the worker that emitted them (a
# batch frame describes the whole batch, an mcp frame the whole server). NOT
# critical: a chatty fan-out must never evict done / approval_req from a slow
# client's queue. An evicted status frame only sets the gap flag, and the
# resync repaints from /api/state (batches) and /api/mcp.
_STATUS_EVENTS = frozenset(("mcp", "batch"))
_BATCH_MIN_GAP = 0.5        # s between two non-final frames of one batch
_BATCH_TTL = 3600.0         # s a retained non-final frame survives without news
_BATCH_INIT = threading.Lock()
# events kept per chat for SSE replay: a tab that reconnects (tab switch, phone
# waking up, flaky Wi-Fi) gets what it missed instead of a silent gap
EVENT_RING = 2000


class _Ev(tuple):
    """A (name, payload) queue item that also carries its broadcast seq: still
    a 2-tuple for every reader that unpacks it."""


def _ev(name, payload, seq):
    e = _Ev((name, payload))
    e.seq = seq
    return e


def _put_evicting(q: queue.Queue, item: tuple) -> bool:
    """Queue item without ever blocking: a full queue gives up its oldest
    NON-critical event (a 100k-token thinking stream must not push out done or
    approval_req). All of it under the queue's own mutex — the SSE thread is
    reading from the other end. False = item was dropped."""
    with q.mutex:
        if 0 < q.maxsize <= len(q.queue):
            for i, it in enumerate(q.queue):
                if it[0] not in _CRITICAL:
                    del q.queue[i]
                    break
            else:
                if item[0] not in _CRITICAL:
                    q.gap = True              # _sse tells the client to resync
                    return False
                q.queue.popleft()
            q.gap = True
        q.queue.append(item)
        q.unfinished_tasks += 1
        q.not_empty.notify()
        return True


_MIN_KEYS = ("id", "parent", "label", "status", "steps", "tool_calls",
             "tokens", "ctx_tokens", "role", "job", "chat", "model", "doing",
             "started", "ended", "result")


from .serve_cmds import (
    delete_session,
    _restart_watchdog,
    set_serve_port,
    _state_payload,
    chat_model_id, chat_model_payload, chat_run_start, load_chat_override,
    load_chat_swarm, save_chat_swarm,
    chat_think_id, chat_think_payload, set_chat_think,
    project_changed, set_chat_model,
    _roles_payload,
    _config_payload,
    _apply_config,
    _merge_allowed_tools,
    trust_folder,
    _persist_config, _persist_scoped, _managed_values,
    _list_models,
    _rag_preface,
    _hub_records,
    _agent_rows,
    _all_chat_rows,
    _drain_inbox,
    _forget_run,
    _park_or_start,
    _release_slot,
    run_compact,
    _new_chat_id,
    _inbox_path,
    _persist_inboxes,
    _restore_inboxes,
    _say_refusal,
    _live_plan,
    _origin_allowed,
    post_origin_blocked,
    REMOTE_COOKIE,
    remote_token,
    remote_urls,
    is_loopback,
    request_token,
    token_ok,
    same_host_origin,
    proxied,
    note_recent_folder,
    folder_choices,
    local_servers,
    allow_origin_port,
    phone_ssl_context,
    lan_hosts,
    phone_login_configured,
    check_phone_login,
    LoginLimiter,
    free_serve_port,
    spawn_folder_server,
    close_chat,
    fork_session,
    cut_chat,
    mark_turns,
    rerun_worker,
    stop_worker,
    worker_report,
    board_all_payload,
    ensure_agent,
    workers_sidecar,
    read_workers_log,
    history_workers,
    _slash_command,
    mcp_status_rows, mcp_restart, mcp_refresh_note, refresh_mcp_live,
    _CFG_LOCK,
    _PROVIDERS,
    _TOOL_MODES,
    _SAFETIES,
    _ROLE_RE,
)


from .ui_stamp import current_agent as _stamp_agent
from .ui_stamp import hub_mark as _hub_mark, result_line as _result_line


def history_payload(ui, ctx, name: str = "") -> dict:
    """GET /api/history body. The live snapshot (seq + main's unsaved step)
    is taken FIRST: an event landing while rows/workers are read is then in
    rows AND replayed from seq (clients tolerate the overlap) instead of in
    neither. A step whose tools are still running is in neither the file nor
    `live` (tool_start cleared it): its text comes from the agent, as a last row.
    Raises ValueError on a bad archive name."""
    from .agent import history_view, shown_text
    ref = getattr(ui, "agent_ref", None)
    running = (not name and callable(ref)
               and (getattr(ui, "busy", False) or getattr(ui, "unattended_active", False)))
    for _ in range(3):
        live = ui.live_snapshot()
        rows, n = history_view(ctx, name=name)
        # a step leaves `live` first and is saved after that: if none left
        # while the file was read, no text is in both
        if not running or ui.live_snapshot().get("ended") is live.get("ended"):
            break
    m = live.get("ended") if running else None
    msgs = list(getattr(ref(), "msgs", None) or []) if m else []
    # its place in the history; None: compacted away meanwhile
    i = next((k for k in range(len(msgs) - 1, -1, -1) if msgs[k] is m), None)
    if not name:
        mark_turns(ctx, rows, n)   # per-turn fork/cut buttons
    # worker groups to splice back in (see history_workers)
    workers = _fit_workers(history_workers(ui, ctx, name, len(rows), live.get("workers")))
    if i is not None and not live["text"] and not live["reasoning"]:
        text = shown_text(m, msgs[i + 1] if i + 1 < len(msgs) else None)
        if text.strip() and not any(r.get("role") == "assistant" and r.get("ts") == m.get("ts")
                                    for r in rows):     # same ts: saved meanwhile
            row = {"role": "assistant", "text": text, "ts": m.get("ts")}
            for k in ("model", "reasoning"):
                if m.get(k):
                    row[k] = m[k]
            if m.get("tool_calls"):     # a client may have this text live too
                row["inflight"] = True
            rows.append(row)
            for w in workers:           # the workers this step started go below it
                if w.get("after_msg") == i + 1:
                    w["after"] = len(rows)
    return {"ok": True, "messages": n, "rows": rows, "name": name,
            "workers": workers, "seq": live["seq"],
            "live": {} if name else {"reasoning": live["reasoning"], "text": live["text"]}}

# chat-/tree-wide events never carry a worker stamp (board rows have their
# own string 'agent'; agents/usage describe the whole tree)
_UNSTAMPED = frozenset(("board", "agents", "usage"))
# run texts the server writes itself (serve.py restart/resume, job notices)
_NOT_USER_TEXT = ("(system)", "[background job finished]")

# stamped worker events kept in the per-chat worker log (reload/restart replay);
# worker 'delta' text is aggregated per agent and flushed as one 'agent_text'
_WLOG_EVENTS = frozenset(("tool_start", "tool_end", "info", "error", "diff", "agent_final", "media"))
_WLOG_CAP = 2000
# one worker message or report, live and in that log: far above an ordinary one;
# a longer one says how much is missing (_wtext_entry, `len` of agent_final)
_WTEXT_CAP = 100_000
# /api/history: the workers part stays whole up to this many bytes, newest first;
# older worker texts and reports are then sent with this many characters
_WRESP_BUDGET = 2_000_000
_WRESP_CUT = 2000


def _wtext_more(more: int, why: str) -> str:
    return f"\n\n[… {more} more characters, {why}]"


def _wtext_entry(buf: dict) -> dict:
    """agent_text payload of a worker's collected text ({text, len, agent}).
    `len` (the real size) is only there when the text is not whole."""
    d = {"text": buf["text"], "agent": dict(buf["agent"])}
    more = buf["len"] - len(buf["text"])
    if more > 0:
        d.update(text=d["text"] + _wtext_more(more, "not kept"), len=buf["len"])
    return d


def _fit_workers(workers: list) -> list:
    """Keep the `workers` of one /api/history answer near _WRESP_BUDGET: once
    the newest entries have used it up, older agent_text/agent_final texts are
    cut to _WRESP_CUT characters (`cut`: true, `len`: the real size). Changed
    entries are copies: the log in memory and on disk keeps the whole text.
    A text still being written (`live`) is never cut, deltas continue it."""
    out, used = list(workers), 0
    for i in range(len(out) - 1, -1, -1):
        d = out[i].get("d")
        if not isinstance(d, dict):
            continue
        if used <= _WRESP_BUDGET:
            used += len(json.dumps(d, ensure_ascii=False, default=str).encode("utf-8", "replace"))
            if used <= _WRESP_BUDGET:
                continue
        text = d.get("text")
        if out[i].get("ev") not in ("agent_text", "agent_final") or d.get("live") \
                or not isinstance(text, str) or len(text) <= _WRESP_CUT:
            continue
        size = int(d.get("len") or 0) or len(text)
        short = text[:_WRESP_CUT]
        if out[i]["ev"] == "agent_text":     # clients add the note to a report themselves
            short += _wtext_more(size - _WRESP_CUT, "not loaded")
        out[i] = dict(out[i], d=dict(d, text=short, len=size, cut=True))
    return out


def _same_report(text: str, final: dict) -> bool:
    """Is this streamed text just the report agent_final carries? A long report
    is cut there (`len` has its real size): then the text starts with it. A
    worker that failed or was stopped ends with a marker, not its report: only
    an equal text is the same one there."""
    t, f = " ".join(text.split()), str(final.get("text") or "")
    cut = int(final.get("len") or 0) > len(f)
    f = " ".join(f.split())
    if not final.get("ok", True):
        return t == f
    return t in f or (cut and bool(f) and t.startswith(f))


def _wlog_payload(name: str, payload: dict) -> dict:
    """Compact copy of an SSE payload for the worker log: strings cut (diffs
    4000, everything else 400; a report stays whole), nested args shallow-capped."""
    lim = 4000 if name == "diff" else (_WTEXT_CAP if name == "agent_final" else 400)

    def cut(v, n):
        if isinstance(v, str):
            return v if len(v) <= n else v[:n] + "…"
        if isinstance(v, dict):
            return {str(k): cut(x, 400) for k, x in list(v.items())[:30]}
        if isinstance(v, (list, tuple)):
            return [cut(x, 400) for x in list(v)[:30]]
        return v
    return {k: (dict(v) if k == "agent" and isinstance(v, dict) else cut(v, lim))
            for k, v in payload.items()}


class ServeUI:
    """UI protocol → SSE broadcast to every connected client."""

    def __init__(self):
        self._clients: list[queue.Queue] = []
        self._lock = threading.Lock()
        # SSE replay: every broadcast gets the id '<epoch>:<seq>'; the epoch
        # changes per server run, so an id from before a restart forces a resync
        import secrets
        from collections import deque
        self._epoch = secrets.token_hex(4)
        self._seq = 0
        self._ring = deque(maxlen=EVENT_RING)
        # the main agent's step in flight (thinking + partial answer): not in
        # the saved history yet, so /api/history hands it over (live_snapshot)
        self._live_think = ""
        self._live_text = ""
        self._live_ended = None     # the message of the step that left them last
        self._pending: dict[int, dict] = {}
        self._aid = 0
        self.busy = False
        self.unattended_active = False
        # mirrors the chat's persistent swarm choice (prompt mode, not a run)
        self.swarm_active = False
        # True while the worker is inside a run. agent.run() calls ui.final at
        # the end of EVERY turn (and run_unattended then starts the next
        # turn), so the run slot must be held here, not by ui.final alone.
        self._in_run = False
        self.ctx = None  # set by run_server; hub/agent_index live on Ctx
        # session counters (tokens themselves sum in the hub, off real replies);
        # _run counts the message currently in flight so the done event can
        # carry per-run figures next to the totals.
        self.stats = {"tools": 0, "tool_fails": 0, "runs": 0}
        self._run = None
        self.last_run = None  # {"run": {in,out,reqs,tools,fails,secs}, "total": {...}}
        self.last_served_by = ""  # model that answered the last reply (free failover)
        self.agent_ref = None  # () -> the main Agent or None; set by run_server
        # The board: a per-chat ring of chat<->agent interactions (task
        # dispatches, worker reports, say/steer/inbox hand-offs) shown in the
        # webview's Board tab. Bounded; replayed via GET /api/board so a tab
        # opened mid-run still sees the story so far.
        self.board: list = []
        # worker-event log (see _wlog_note): loaded lazily from the sidecar
        self._wlock = threading.Lock()
        self._wlog = None
        self._wseq = 0
        self._wtext: dict = {}
        # latest swarm-batch frame per batch id (tools/task.py -> batch_progress):
        # /api/state replays the non-final ones so a reload mid-swarm repaints
        # the board instead of showing nothing until the next worker finishes
        self._batches: dict = {}
        # the last MCP status frame this chat saw (GET /api/mcp, restart, save)
        self._mcp_frame: list = []

    def board_add(self, kind: str, text: str, agent: str = "", status: str = "",
                link=None):
        """Record one chat<->agent interaction and stream it to the Board tab.
        kind: dispatch|report|say|steer|queue|note. link (optional dict with
        "to" + "text") marks a chat<->chat hand-off so the Board graph can draw
        the edge and label it with what was transported. Never raises."""
        try:
            row = {"t": time.time(), "kind": str(kind)[:12],
                   "text": " ".join(str(text or "").split())[:400],
                   "agent": str(agent or "")[:40], "status": str(status or "")[:12]}
            if isinstance(link, dict):
                row["link"] = {"from": str(link.get("from") or "")[:40],
                               "to": str(link.get("to") or "")[:40],
                               "text": " ".join(str(link.get("text") or "").split())[:160]}
            with self._lock:
                self.board.append(row)
                if len(self.board) > 300:
                    del self.board[:-300]
            self._broadcast("board", row)
        except Exception:
            pass

    # -- worker-event log: worker groups survive a reload / restart -----------
    def _wpath(self):
        from .agent import session_path
        return workers_sidecar(session_path(self.ctx))

    def _wload_locked(self) -> list:
        if self._wlog is not None:
            return self._wlog
        self._wlog, self._wtext = [], {}
        try:
            from .agent import session_path
            sp = session_path(self.ctx)
            wp = workers_sidecar(sp)
            if sp.exists():
                self._wlog = read_workers_log(wp, _WLOG_CAP)
            elif wp.exists():
                wp.unlink()   # no conversation to belong to: stale leftover
        except Exception:
            pass
        for e in self._wlog:
            try:
                self._wseq = max(self._wseq, int(e.get("seq") or 0))
            except (TypeError, ValueError):
                pass
        return self._wlog

    def _main_len(self) -> int:
        try:
            a = self.agent_ref() if callable(self.agent_ref) else None
            return len(getattr(a, "msgs", None) or [])
        except Exception:
            return 0

    def _wlog_media(self, payload: dict, ag: dict):
        """The log keeps a reference to a picture; its bytes go beside the
        session. None: not saved. Called before _wlock is taken (disk write)."""
        try:
            from .agent import _save_image, image_url
            url = image_url(_save_image(str(payload.get("data_url") or ""),
                                        self._wpath().parent / "images")[0])
            return {"name": payload.get("name"), "url": url, "agent": dict(ag)} if url else None
        except Exception:
            return None

    def _wlog_note(self, name: str, payload: dict, ag: dict) -> None:
        """Record one stamped worker event. Caller holds _wlock (_broadcast).
        Never raises, never blocks long."""
        try:
            log = self._wload_locked()
            key = ag.get("uid") or ag.get("id")
            if name == "delta":
                t = str(payload.get("text") or "")
                buf = self._wtext.setdefault(key, {"text": "", "len": 0, "agent": dict(ag)})
                buf["text"] += t[:max(0, _WTEXT_CAP - len(buf["text"]))]
                buf["len"] += len(t)
                return
            buf = self._wtext.pop(key, None)
            items = []
            # streamed text is flushed before the agent's next logged event;
            # skipped when it is just the final report agent_final repeats
            if buf and buf["text"].strip() and not (
                    name == "agent_final" and _same_report(buf["text"], payload)):
                items.append(("agent_text", _wtext_entry(buf)))
            items.append((name, _wlog_payload(name, payload)))
            after, lines = self._main_len(), []
            for ev, d in items:
                self._wseq += 1
                e = {"seq": self._wseq, "after": after,
                     "ts": round(time.time(), 3), "ev": ev, "d": d}
                log.append(e)
                lines.append(json.dumps(e, ensure_ascii=False, default=str))
            rewrite = len(log) > _WLOG_CAP + 200
            if rewrite:
                del log[:-_WLOG_CAP]
            wp = self._wpath()
            wp.parent.mkdir(parents=True, exist_ok=True)
            if rewrite:
                tmp = wp.with_name(wp.name + ".tmp")
                with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                    for e in log:
                        f.write(json.dumps(e, ensure_ascii=False, default=str) + "\n")
                os.replace(str(tmp), str(wp))
            else:
                with open(wp, "a", encoding="utf-8", newline="\n") as f:
                    for ln in lines:
                        f.write(ln + "\n")
        except Exception:
            pass

    def _wlog_now_locked(self):
        """The log plus, per worker still writing, its text so far as one last
        agent_text entry (`live`: later deltas continue it). Those entries are
        only handed out: the next logged event writes the text to the log.
        None without a ctx (history_workers then asks workers_log)."""
        if self.ctx is None:
            return None
        out = list(self._wload_locked())
        after, ts = self._main_len(), round(time.time(), 3)
        for buf in self._wtext.values():
            if buf["text"].strip():
                out.append({"seq": self._wseq + 1 + len(out), "after": after, "ts": ts,
                            "ev": "agent_text", "d": dict(_wtext_entry(buf), live=True)})
        return out

    def workers_log(self) -> list:
        if self.ctx is None:
            return []
        with self._wlock:
            return [dict(e) for e in self._wload_locked()]

    def wlog_rotate(self, archived: str = "", adopt: str = "") -> None:
        """The session file moved: the sidecar follows it to `archived`
        (deleted when nothing was archived); `adopt` (an archive name being
        reopened) brings that archive's sidecar back in as the live one."""
        if self.ctx is None:
            return
        with self._wlock:
            try:
                wp = self._wpath()
                try:
                    if archived:
                        os.replace(str(wp), str(workers_sidecar(archived)))
                    else:
                        wp.unlink()
                except OSError:
                    pass
                if adopt:
                    try:
                        os.replace(str(workers_sidecar(wp.with_name(adopt))), str(wp))
                    except OSError:
                        pass
            except Exception:
                pass
            self._wlog, self._wtext = None, {}

    def wlog_cut(self, archived: str, keep: list) -> None:
        """The chat was cut after a turn: the full sidecar follows the archive,
        the live one starts again from the entries of the kept turns."""
        self.wlog_rotate(archived)
        if self.ctx is None or not keep:
            return
        with self._wlock:
            try:
                # tmp + os.replace like every other sidecar write: a crash
                # mid-rewrite must not leave a torn file the next replay
                # reads as nothing (worker groups would silently vanish)
                wp = self._wpath()
                tmp = wp.with_name(wp.name + ".tmp")
                with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                    for e in keep:
                        f.write(json.dumps(e, ensure_ascii=False, default=str) + "\n")
                os.replace(str(tmp), str(wp))
            except Exception:
                pass
            self._wlog, self._wtext = None, {}

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=1024)
        with self._lock:
            self._clients.append(q)
        return q

    def subscribe_since(self, last_id=""):
        """(queue, backlog, resync, cur_id): subscribe and take the events after
        last_id ('epoch:seq') in ONE critical section, so nothing falls between
        the replay and the live feed. resync=True when they are gone (another
        server run, ring overflow): the client must reload its history."""
        q: queue.Queue = queue.Queue(maxsize=1024)
        q.gap = False
        back, resync = [], False
        ep, _, s = str(last_id or "").strip().partition(":")
        with self._lock:
            if ep:
                try:
                    n = int(s)
                except ValueError:
                    n = -1
                first = self._ring[0][0] if self._ring else self._seq + 1
                if ep != self._epoch or n < 0 or n > self._seq or n + 1 < first:
                    resync = True
                else:
                    back = [x for x in self._ring if x[0] > n]
            self._clients.append(q)
            cur = f"{self._epoch}:{self._seq}"
        return q, back, resync, cur

    def live_snapshot(self) -> dict:
        """{seq, reasoning, text, ended, workers}: the latest event id and the
        main agent's unsaved step up to it, read together (GET /api/history).
        ended: the message of the step before, which may not be saved yet
        either. workers: the worker log up to that same event, with the text
        running workers are writing: a client that resumes from seq gets the
        rest and nothing twice (_broadcast holds _wlock over both)."""
        with self._wlock:
            workers = self._wlog_now_locked()
            with self._lock:
                return {"seq": f"{self._epoch}:{self._seq}", "reasoning": self._live_think,
                        "text": self._live_text, "ended": self._live_ended,
                        "workers": workers}

    def _last_reply(self):
        try:
            from .agent import last_reply
            return last_reply(self.agent_ref()) if callable(self.agent_ref) else None
        except Exception:
            return None

    def step_over(self) -> None:
        """Main's step is in its history but no tool_start or done follows (a
        call that did not parse): `live` is free for the next step. Optional UI
        method, called before the step is saved; no event, windows keep going."""
        if _stamp_agent() is not None:
            return
        ended = self._last_reply()
        with self._lock:
            self._live_think = self._live_text = ""
            self._live_ended = ended

    def event_id(self) -> str:
        """Id of the latest broadcast (GET /api/history: connect with ?since=)."""
        with self._lock:
            return f"{self._epoch}:{self._seq}"

    def unsubscribe(self, q):
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)

    def try_begin(self) -> bool:
        """Claim the run slot atomically — two POSTs landing at the same
        moment must not both pass a busy check and queue overlapping runs
        on the one worker thread. The stop/steer flags are cleared HERE, at
        claim time (every run_q.put follows a successful claim): the worker
        used to clear them when it dequeued, so a Stop pressed between the
        claim and the dequeue — busy is already True, so /api/stop accepts
        it — was wiped before the run started. A refused claim never touches
        the flags: a pending Stop belongs to the run in progress."""
        with self._lock:
            if self.busy or self.unattended_active:
                return False
            self.busy = True
            self._in_run = True
            if self.ctx is not None:
                self.ctx.interrupt.clear()
                _sev = getattr(self.ctx, "steer_event", None)
                if _sev is not None:
                    _sev.clear()
            return True

    def _broadcast(self, name: str, payload: dict):
        # worker identity (ui_stamp.StampUI): every event a forked worker emits
        # through this shared UI says whose it is; main's stay unstamped
        ag = _stamp_agent()
        if ag is not None and isinstance(payload, dict) \
                and name not in _UNSTAMPED and name not in _STATUS_EVENTS:
            payload.setdefault("agent", dict(ag))
            if self.ctx is not None and (name == "delta" or name in _WLOG_EVENTS):
                note = self._wlog_media(payload, ag) if name == "media" else payload
                # logged and numbered in one step: see live_snapshot.
                # Lock order: _wlock, then _lock
                with self._wlock:
                    if note is not None:
                        self._wlog_note(name, note, ag)
                    self._emit(name, payload)
                return
        self._emit(name, payload)

    def _emit(self, name: str, payload: dict) -> None:
        """Number one event and hand it to every client (_broadcast only)."""
        # events after which main's step is in its message list. Not 'speed':
        # that one comes before the message does
        ends = (name in ("tool_start", "done", "error", "user_msg")
                and isinstance(payload, dict) and "agent" not in payload)
        ended = self._last_reply() if ends else None
        # under the lock: ids reach every queue in order (worker threads
        # broadcast concurrently); _put_evicting never blocks
        with self._lock:
            self._seq += 1
            seq = self._seq
            self._ring.append((seq, name, payload))
            if isinstance(payload, dict) and "agent" not in payload:   # main's own
                if name == "reasoning":
                    self._live_think = (self._live_think + str(payload.get("text") or ""))[-20000:]
                elif name == "delta":
                    self._live_text = (self._live_text + str(payload.get("text") or ""))[-60000:]
                elif ends:
                    self._live_think = self._live_text = ""
                    self._live_ended = ended
            for q in self._clients:
                _put_evicting(q, _ev(name, payload, seq))

    # -- UI protocol -----------------------------------------------------------
    def user_msg(self, text, media: int = 0, images=None) -> None:
        """A message of the user's entered the conversation: every open window
        shows it as a bubble (the one that sent it already has its own; it
        matches the text and skips it). Text the server made up itself (a
        restart or job-finished notice) is not the user's and is not shown.
        images (optional list of {name, data_url}) lets windows that never saw
        the composer draw the actual thumbnails."""
        t = str(text or "")
        if t.startswith(_NOT_USER_TEXT):
            return
        row = {"type": "user_msg", "text": t[:20000], "media": int(media or 0)}
        if images:
            row["images"] = [im for im in images if isinstance(im, dict)][:8]
        self._broadcast("user_msg", row)

    def delta(self, text):
        self._broadcast("delta", {"text": text})

    def reasoning(self, text):
        # thinking-channel deltas (thinking models): a separate stream so the
        # webview can show them in a collapsible block, never mixed into the answer
        self._broadcast("reasoning", {"text": str(text)[:4000]})

    def prompt_progress(self, p):
        """llama-server prompt processing: tokens done of total (cache = how
        many came from the KV cache) → SSE 'prompt_progress' for the % bar."""
        if isinstance(p, dict):
            self._broadcast("prompt_progress", {k: int(p.get(k) or 0) for k in
                                                ("total", "cache", "processed", "time_ms")})

    def tool_draft(self, d):
        """A native tool call whose arguments are still streaming (llm.py
        _tool_draft, throttled): SSE 'tool_draft' so the windows show "writing
        edit_file…" with a live tail instead of nothing until tool_start."""
        if isinstance(d, dict):
            self._broadcast("tool_draft", {"index": int(d.get("index") or 0),
                                           "id": str(d.get("id") or ""),
                                           "name": str(d.get("name") or "?")[:80],
                                           "chars": int(d.get("chars") or 0),
                                           "tail": str(d.get("tail") or "")[-400:]})

    def batch_progress(self, payload) -> None:
        """Swarm fan-out progress (tools/task.py calls this on the chat's UI):
        broadcast one 'batch' frame and keep the latest per batch id so
        /api/state can repaint the board after a reload. A final frame is
        broadcast, then dropped from the retained set. Never raises: a UI that
        cannot take a progress frame must never break the fan-out.
        payload = {batch, owner, label, total, done, failed, running, queued,
                   elapsed, final, workers:[{i,label,status,agent}]}; a worker
                   status may also be "timeout"."""
        try:
            if not isinstance(payload, dict):
                return
            bid = str(payload.get("batch") or "")
            if not bid:
                return
            frame = dict(payload)
            frame["done"] = int(frame.get("done") or 0)
            frame["total"] = int(frame.get("total") or 0)
            workers = []
            for w in (frame.get("workers") or [])[:64]:
                if isinstance(w, dict):
                    workers.append({"i": w.get("i"),
                                    "label": str(w.get("label") or "")[:120],
                                    "status": str(w.get("status") or "")[:16],
                                    "agent": w.get("agent")})
            frame["workers"] = workers
            st = self._bstate()
            now = time.monotonic()
            with st["lock"]:                  # orders one batch's frames, final last
                with self._lock:
                    if frame.get("final"):
                        self._batches.pop(bid, None)
                    else:
                        self._batches[bid] = frame
                    self._prune_batches(st, now)
                if frame.get("final"):
                    st["due"].pop(bid, None)
                    st["sent"].pop(bid, None)
                    st["seen"].pop(bid, None)
                    self._broadcast("batch", frame)
                    return
                st["seen"][bid] = now
                wait = _BATCH_MIN_GAP - (now - st["sent"].get(bid, 0.0))
                if wait <= 0:
                    st["sent"][bid] = now
                    st["due"].pop(bid, None)
                    self._broadcast("batch", frame)
                elif not st["due"].get(bid):
                    # throttled: one trailing flush sends the LATEST frame
                    st["due"][bid] = True
                    t = threading.Timer(wait, self._batch_flush, (bid,))
                    t.daemon = True
                    t.start()
        except Exception:
            pass

    def _bstate(self) -> dict:
        st = self.__dict__.get("_bst")
        if st is None:
            with _BATCH_INIT:
                st = self.__dict__.get("_bst")
                if st is None:
                    st = {"lock": threading.Lock(), "sent": {}, "due": {}, "seen": {}}
                    self._bst = st
        return st

    def _batch_flush(self, bid) -> None:
        """Trailing send of a throttled batch: its latest retained frame,
        unless the final frame already went out (that pops 'due')."""
        try:
            st = self._bstate()
            with st["lock"]:
                if not st["due"].pop(bid, None):
                    return
                with self._lock:
                    frame = self._batches.get(bid)
                if frame is None:
                    return
                st["sent"][bid] = time.monotonic()
                self._broadcast("batch", frame)
        except Exception:
            pass

    def _prune_batches(self, st, now) -> None:
        """Caller holds self._lock. A batch whose engine died before its final
        frame must not replay as live forever, nor grow the dict."""
        for bid in [b for b in list(self._batches)
                    if now - st["seen"].get(b, now) > _BATCH_TTL]:
            self._batches.pop(bid, None)
            st["seen"].pop(bid, None)
            st["sent"].pop(bid, None)

    def batches(self) -> list:
        """The swarm batches still in flight (their latest non-final frame)."""
        st = self._bstate()
        with self._lock:
            self._prune_batches(st, time.monotonic())
            return list(self._batches.values())

    def mcp_status(self, servers=None) -> list:
        """Remember the latest MCP status frame so a reload has it without
        re-reading the config; returns what is retained."""
        if servers is not None:
            self._mcp_frame = [dict(r) for r in servers if isinstance(r, dict)]
        return self._mcp_frame

    def tool_start(self, call):
        with self._lock:
            self.stats["tools"] += 1
            if self._run is not None:
                self._run["tools"] += 1
        self._broadcast("tool_start", {"name": getattr(call, "name", "?"),
                                       "id": getattr(call, "id", None),
                                       "args": getattr(call, "args", {})})

    def tool_end(self, call, result, ok):
        if getattr(call, "name", "") == "task":
            # the board's core row: what the chat asked the workers and how it
            # went — the full report lives in the tool result / Agents tab
            args = getattr(call, "args", {}) or {}
            specs = args.get("tasks") or []
            n = len(specs) if isinstance(specs, list) else 0
            first = ""
            try:
                first = str(specs[0].get("prompt") or "") if specs else ""
            except (AttributeError, IndexError):
                pass
            self.board_add("dispatch", f"delegated {n} task(s): {first}",
                           "workers", "ok" if ok else "fail")
        if not ok:
            with self._lock:
                self.stats["tool_fails"] += 1
                if self._run is not None:
                    self._run["fails"] += 1
        self._broadcast("tool_end", {"name": getattr(call, "name", "?"), "ok": bool(ok),
                                     "id": getattr(call, "id", None),   # same id as tool_start
                                     "result": (result or "")[:400],
                                     "len": len(result or "")})   # > 400: GET /api/toolcall has the rest

    def media(self, name: str, data_url: str):
        """An image a tool opened for the model (read_image): broadcast the
        bytes so every window can show the user what the model is seeing.
        Bounded to a sane size — a 1.5 MB photo is fine, a misconfigured
        endpoint must not flood the SSE queue."""
        du = str(data_url or "")
        if not du.startswith("data:image/"):
            return
        self._broadcast("media", {"name": str(name or "")[:200], "data_url": du[:8_000_000]})

    def tool_output(self, stream, text):
        """Live run_command output (shell.py calls this from its reader
        threads, throttled). Rides to the webview as SSE 'tool_output'."""
        self._broadcast("tool_output", {"stream": str(stream), "text": str(text)[:4000]})

    def job_event(self, job):
        """Background-job lifecycle from godgpt/jobs.py: emitted on start and
        on every status change. Rides to the webview as SSE 'job'."""
        self._broadcast("job", {"job": job})

    def job_output(self, job_id, stream, text):
        """Throttled live output of a background job, as SSE 'job_output'."""
        self._broadcast("job_output", {"job": job_id, "stream": str(stream),
                                       "text": str(text)[:4000]})

    def info(self, text):
        self._broadcast("info", {"text": str(text)})

    def plan(self, items, worker=False):
        """Live todo checklist from the main agent (workers' plans are skipped
        by the chat UI but still streamed for the Agents tab)."""
        self._broadcast("plan", {"items": items, "worker": bool(worker)})

    def diff(self, path, diff):
        self._broadcast("diff", {"path": str(path), "diff": str(diff)[:20000]})

    def usage(self, totals):
        """Live hub totals after each provider reply (agent.py) → SSE
        'usage'. The webview chip used to move only on done/poll; now the
        token burn is visible while the run is still spending it."""
        try:
            with self._lock:
                tools, fails = self.stats["tools"], self.stats["tool_fails"]
            self._broadcast("usage", {"in": int(totals.get("prompt", 0)),
                                      "out": int(totals.get("completion", 0)),
                                      "reqs": int(totals.get("reqs", 0)),
                                      "tools": tools, "fails": fails,
                                      **self._ctx_fill()})
        except Exception:
            pass


    def speed(self, timing):
        """One model call's speed (llm.speed_of: tokens, ms, tokens/s, and
        whether the server or the wall clock measured them) → SSE 'speed'.
        Workers' calls arrive stamped with their agent like every event."""
        if isinstance(timing, dict) and timing:
            self._broadcast("speed", {k: v for k, v in timing.items()
                                      if isinstance(v, (int, float, str))})

    def error(self, text):
        self._broadcast("error", {"text": str(text)})

    def note(self, text):
        self.info(text)

    def _served_model(self) -> str:
        """The model that actually answered last: the main agent's own record
        (agent._served_by, set from the reply) wins; else any cached free
        router's last_used. provider_for('main') is NOT the main agent's
        provider (its role is 'default'), so it must never be the source."""
        ep = None
        try:
            from .agent import base_endpoint
            ep = base_endpoint(self.ctx)
        except Exception:
            ep = None
        try:
            ref = getattr(self, "agent_ref", None)
            ag = ref() if callable(ref) else None
            sb = getattr(ag, "_served_by", "") if ag is not None else ""
            sf = getattr(ag, "_served_for", None) if ag is not None else None
            # recorded under another provider/model (the user switched since):
            # stale, never the label of a reply on the current endpoint
            if sb and ep is not None and sf is not None and \
                    tuple(sf) != (ep.provider, ep.base_url, ep.model):
                sb = ""
            if sb:
                return str(sb)
        except Exception:
            pass
        # the free routers' last_used only describes the free pool: on a pinned
        # provider it is some other role's model, not main's (nemotron on Qwen)
        if ep is not None and getattr(ep, "provider", "") != "free":
            return str(getattr(ep, "model", "") or "")
        try:
            provs = getattr(getattr(self, "ctx", None), "_provs", None) or {}
            for prov in list(provs.values()):
                lu = getattr(prov, "last_used", None)
                if lu:
                    return f"{lu[0]}/{lu[1]}"
        except Exception:
            pass
        return str(getattr(self, "last_served_by", "") or "")

    def final(self, text, streamed=False, stats=None):
        if _stamp_agent() is not None:
            # a forked worker's answer is its report, not the chat's: never
            # 'done' (the webview would close main's bubble) and never the run
            # bookkeeping (busy / _in_run / stats belong to main's run)
            # the worker's own model: its agent record carries _served_by
            model = ""
            try:
                ag = _stamp_agent()
                hub = getattr(getattr(self, "ctx", None), "hub", None)
                live = getattr(hub, "live", None) or {}
                w = live.get(ag.get("id")) if isinstance(ag, dict) else None
                model = str(getattr(w, "_served_by", "") or "") if w is not None else ""
            except Exception:
                model = ""
            if not model:
                model = self._served_model()
            # never self.last_served_by: that is main's chat-wide label
            self._broadcast("agent_final", {"text": str(text or "")[:_WTEXT_CAP], "ok": True,
                                            "len": len(str(text or "")), "model": model or None})
            return
        payload = {"text": text or "", "streamed": bool(streamed)}
        _m = self._served_model()
        if _m:
            self.last_served_by = _m
            payload["model"] = _m
        if stats:
            payload["stats"] = stats
        else:
            with self._lock:
                inside = self._in_run
            if inside:
                # agent.run closed one turn — in unattended mode the driver
                # will immediately start the next. Mark it a turn so the chat
                # closes its bubble; busy and the run slot stay held until
                # the worker's real final done.
                payload["turn"] = True
                self._broadcast("done", payload)
                return
        self.busy = False   # release BEFORE the done event: a client that
        # sends the next message the instant it sees done must not race
        # try_begin against a still-set busy flag (spurious 409)
        self._broadcast("done", payload)

    def agent_closed(self, text, ok: bool = False):
        """A worker ended without ui.final (stopped, provider error, crash):
        close its group in the webview anyway. Optional UI method, called by
        subagent._run_marked; the CLI has none."""
        if _stamp_agent() is None:
            return   # main's turn ends with done, not agent_final
        model = self._served_model() or None
        # a worker path: never self.last_served_by (main's chat-wide label)
        self._broadcast("agent_final", {"text": str(text or "")[:_WTEXT_CAP], "ok": bool(ok),
                                        "len": len(str(text or "")), "model": model})

    def end_in_run(self):
        with self._lock:
            self._in_run = False

    # -- run accounting --------------------------------------------------------
    def begin_run(self):
        with self._lock:
            self._run = {"tools": 0, "fails": 0}

    def end_run(self, base_totals, secs) -> dict:
        """Close the current run: per-run tokens = hub totals minus the figures
        captured when it started (workers included — they share the hub)."""
        with self._lock:
            run_tools = (self._run or {}).get("tools", 0)
            run_fails = (self._run or {}).get("fails", 0)
            self._run = None
            self.stats["runs"] += 1
            runs = self.stats["runs"]
            tools_all, fails_all = self.stats["tools"], self.stats["tool_fails"]
        hub = getattr(self.ctx, "hub", None) if self.ctx is not None else None
        tot = hub.totals() if hub is not None else {}
        run = {"in": max(0, tot.get("prompt", 0) - base_totals.get("prompt", 0)),
               "out": max(0, tot.get("completion", 0) - base_totals.get("completion", 0)),
               "reqs": max(0, tot.get("reqs", 0) - base_totals.get("reqs", 0)),
               "tools": run_tools, "fails": run_fails, "secs": round(secs, 1)}
        total = {"in": tot.get("prompt", 0), "out": tot.get("completion", 0),
                 "reqs": tot.get("reqs", 0), "tools": tools_all,
                 "fails": fails_all, "runs": runs, **self._ctx_fill()}
        self.last_run = {"run": run, "total": total}
        return self.last_run

    def _ctx_fill(self) -> dict:
        """How full the main agent's context is right now — the number that
        matters for compaction. (Prompt tokens summed over every call grow by
        the whole history each step, so they read as tens of millions.)"""
        used = 0
        a = self.agent_ref() if self.agent_ref else None
        if a is not None:
            try:
                used = max(int(getattr(a, "_last_prompt_tokens", 0) or 0), a.est_tokens())
            except Exception:
                used = 0
        cfg = getattr(self.ctx, "cfg", None)
        return {"ctx": used, "num_ctx": int(getattr(cfg, "num_ctx", 0) or 0)}

    def snapshot_stats(self) -> dict:
        hub = getattr(self.ctx, "hub", None) if self.ctx is not None else None
        tot = hub.totals() if hub is not None else {}
        with self._lock:
            s = dict(self.stats)
        return {"total": {"in": tot.get("prompt", 0), "out": tot.get("completion", 0),
                          "reqs": tot.get("reqs", 0), "tools": s["tools"],
                          "fails": s["tool_fails"], "runs": s["runs"],
                          **self._ctx_fill()},
                "last": self.last_run}

    def approve(self, tool, args):
        # Review-first: for file edits attach the unified diff this call
        # WOULD produce (computed from args, disk untouched) so the human
        # approves a visible change instead of raw JSON. Built BEFORE the
        # entry is registered so the replay snapshot exists the instant the
        # event is pending (see the _sse replay below).
        ev = {"id": 0, "name": getattr(tool, "name", str(tool)), "args": args}
        _ag = _stamp_agent()
        if _ag is not None:
            ev["agent"] = dict(_ag)   # stamped BEFORE registration: the replay keeps it
        try:
            from .tools.files import preview_diff
            d = preview_diff(self.ctx, ev["name"], args)
            if d:
                ev["diff"] = d
        except Exception:
            pass
        with self._lock:
            self._aid += 1
            aid = self._aid
            ev["id"] = aid
            # kind/ev set HERE, not after the broadcast: a subscriber that
            # registers between the broadcast's client-list snapshot and a
            # later kind/ev assignment would see neither the live event nor
            # the replay — the run would block on an invisible card for 10 min.
            ent = {"event": threading.Event(), "decision": None,
                   "kind": "approval_req", "ev": ev}
            self._pending[aid] = ent
        self._broadcast("approval_req", ev)
        # Never hang longer than 10 min on a stale page — and wake early when
        # the stop button fires, so a pending approval can't block a stop.
        deadline = time.time() + 600
        got = False
        while True:
            if ent["event"].wait(0.5):
                got = True
                break
            if self.ctx is not None and (
                    self.ctx.interrupt.is_set() or
                    getattr(self.ctx, "steer_event", None) is not None and
                    self.ctx.steer_event.is_set()):
                break
            if time.time() >= deadline:
                break
        with self._lock:
            # pop UNDER the lock: a concurrent decide()/answer_ask() must not
            # win the race and set a decision on an entry we are about to drop
            # (two windows clicking the same card = first answer stands).
            gone = self._pending.pop(aid, None)
        if gone is None and not got:
            # decide() took the entry between our last look and this pop and has
            # told its window "ok": that decision stands, wait for it to land
            got = ent["event"].wait(2.0)
        if not got:
            # timeout / Stop without a decision: tell every open tab so the
            # still-enabled card cannot lie about the outcome on a late click.
            reason = "timeout" if time.time() >= deadline else "closed"
            self._broadcast("approval_closed", {"id": aid, "reason": reason})
            return False
        d = ent["decision"]
        return True if d == "yes" else ("all" if d == "all" else False)

    def agent_event(self, rec):
        """Agent-graph update: the changed record plus a minimal tree snapshot."""
        try:
            if (rec.get("role") == "worker"
                    and str(rec.get("status")) in ("done", "limit", "error", "stopped")):
                self.board_add("report", rec.get("label") or "",
                               f"#{rec.get('id')}", str(rec.get("status")))
        except Exception:
            pass
        minimal = [{k: r.get(k) for k in _MIN_KEYS} for r in _hub_records(self.ctx)]
        self._broadcast("agents", {"rec": rec, "agents": minimal})

    def decide(self, aid: int, decision: str) -> bool:
        with self._lock:
            # pop atomically: the FIRST decision wins. A second window (or a
            # retry after the wait already timed out) gets False instead of
            # silently overwriting the answer the agent is acting on.
            ent = self._pending.pop(aid, None)
        if ent:
            ent["decision"] = decision
            ent["event"].set()
            # the other windows still show this card with live buttons
            self._broadcast("approval_closed", {"id": aid, "reason": "answered",
                                                "decision": decision})
        return bool(ent)

    def ask_user(self, question: str, options=None) -> str:
        """ask_user tool backend: a question card in every open tab of this
        chat (approval-style), answered via POST /api/ask. Blocks up to 10
        minutes, wakes early on Stop; '' = nobody answered (the tool turns
        that into 'proceed with your best judgement')."""
        q_payload = {"id": 0, "question": question,
                     "options": list(options or [])}
        _ag = _stamp_agent()
        if _ag is not None:
            q_payload["agent"] = dict(_ag)   # replayed snapshot keeps it too
        with self._lock:
            self._aid += 1
            aid = self._aid
            q_payload["id"] = aid
            # kind/ev registered atomically with _pending (same race as
            # approve(): a subscriber between the broadcast snapshot and a
            # later kind/ev set would get neither live event nor replay).
            ent = {"event": threading.Event(), "answer": None,
                   "kind": "ask_req", "ev": q_payload}
            self._pending[aid] = ent
        self.board_add("ask", question, f"#{_ag['id']}" if _ag else "main", "waiting")
        self._broadcast("ask_req", q_payload)
        deadline = time.time() + 600
        while True:
            if ent["event"].wait(0.5):
                break
            if self.ctx is not None and (
                    self.ctx.interrupt.is_set() or
                    getattr(self.ctx, "steer_event", None) is not None and
                    self.ctx.steer_event.is_set()):
                break   # stop/steer: don't hold the loop hostage
            if time.time() >= deadline:
                break
        with self._lock:
            # pop under the lock (same race as decide(): first answer wins)
            gone = self._pending.pop(aid, None)
        if gone is None:
            ent["event"].wait(2.0)      # answered at the last moment (see approve)
        ans = str(ent["answer"] or "").strip()
        if gone is not None:
            # nobody answered (timeout / Stop): close the card in every tab so
            # a later click fails loudly instead of pretending it was heard.
            reason = "timeout" if time.time() >= deadline else "closed"
            self._broadcast("ask_closed", {"id": aid, "reason": reason})
        self.board_add("ask", question, "main", "answered" if ans else "timeout")
        return ans

    def answer_ask(self, aid: int, answer: str) -> bool:
        with self._lock:
            # pop atomically: the FIRST answer wins (see decide()).
            ent = self._pending.pop(aid, None)
        if ent:
            ent["answer"] = str(answer or "")
            ent["event"].set()
            self._broadcast("ask_closed", {"id": aid, "reason": "answered"})
        return bool(ent)


def _code_watch(root, stop: threading.Event) -> str | None:
    """Return a short description of a godgpt/*.py change since the last call,
    or None. Cheap: one stat per file every few seconds, dev mode only."""
    global _code_watch_state
    d = Path(root) / "godgpt"
    if not d.is_dir():
        return None
    sig = {}
    for f in d.rglob("*.py"):
        try:
            sig[str(f)] = f.stat().st_mtime_ns
        except OSError:
            pass
    prev = _code_watch_state
    _code_watch_state = sig
    if prev is None or stop.is_set():
        return None
    changed = [k for k in sig if prev.get(k) != sig[k]]
    changed += [k for k in prev if k not in sig]
    if not changed:
        return None
    try:
        names = ", ".join(Path(k).name for k in sorted(changed)[:4])
    except Exception:
        names = f"{len(changed)} files"
    return names


_code_watch_state: dict | None = None


def _code_watcher(ctx, request) -> None:
    """Dev-mode thread: when godgpt/*.py changes on disk, call request(reason)
    — which is request_restart, so the full safety machinery applies
    (preflight, idle wait, resume). Off unless cfg.auto_restart."""
    stop = threading.Event()
    last_fire = 0.0
    while not stop.is_set():
        time.sleep(3.0)
        if not getattr(ctx.cfg, "auto_restart", False):
            continue
        if not rs_running():
            continue
        try:
            names = _code_watch(ctx.root, stop)
        except Exception:
            continue
        if not names:
            continue
        now = time.time()
        if now - last_fire < 20.0:      # debounce a burst of edits
            continue
        last_fire = now
        try:
            request(f"auto-restart on code change: {names}")
        except Exception:
            return


def rs_running() -> bool:
    from . import restart as _rs
    try:
        return bool(_rs.supervised())
    except Exception:
        return False

def run_server(ctx, host: str = "127.0.0.1", port: int = 8712, public_url: str = "",
               phone_hub: bool = False, use_tls: bool = False, pairing: bool = False,
               pair_port=None):
    """Serve the agent on http://host:port until Ctrl+C. Returns None, or
    {"switch_root": dir} when the phone page switched folders: the caller
    (cli.py) then builds a Ctx for that folder and serves it on the same port.
    public_url: the tailnet address that forwards here (cli --phone).
    phone_hub: also serve the phone page on 127.0.0.1:cfg.phone_port (8720)
    when that port is free, retrying while it is taken (cli --serve, so every
    VS Code window can host it; the first one wins, the next takes over when
    it closes). Only the hub follows the phone's folder switches.
    pairing: phone pairing (docs/PHONE_PAIRING.md, v1.1) - UDP discovery,
    /api/pair/* and a second, always-TLS listener on 0.0.0.0:pair_port
    (None = cfg.phone_pair_port, 8723) that phones talk to; the main bind
    (e.g. the extension's plain-http loopback) is left as it is.

    Several chats live side by side: `chats` maps a chat id to its own Ctx,
    ServeUI, agent, run queue and worker thread, all on the ONE shared cfg (one
    model endpoint — runs interleave, which is fine for a single GPU). 'main' is
    the original chat and the default of every session-aware endpoint, so a
    client that never sends ?session= keeps talking to it unchanged."""
    from .agent import Agent, Ctx, _title_of, session_path
    from . import restart as rs
    from . import discovery as _discovery, pairing as _pairing

    MAX_CHATS = 8   # a chat costs a thread plus a full context window on one GPU
    # Remote access: bound to anything but loopback, every request from another
    # machine must carry this token (serve_cmds.remote_token). Bound to
    # loopback, only local clients can connect, so no token is needed.
    local_only = host in ("localhost", "") or is_loopback(host)
    # public_url: a tailnet name forwards here (cli --phone): its requests
    # arrive through the loopback proxy and need the token as well
    hub_port = int(getattr(ctx.cfg, "phone_port", 8720) or 0) if phone_hub else 0
    if hub_port == port:
        hub_port = 0   # this IS the phone server (cli --phone)
    remote_tok = remote_token(create=not local_only or bool(public_url) or bool(hub_port))
    # Phone folder switch (POST /api/folder), two ways:
    #  - a GodGPT server already runs in that folder (VS Code's): ATTACH —
    #    /api/* is forwarded to it, so phone and editor share one live chat
    #    and no second server writes the same session file;
    #  - otherwise this server stops and returns the new root to the CLI,
    #    which serves it next on the same port.
    #  - on the phone hub (a VS Code window's server) the server must stay
    #    where it is, so it starts a GodGPT server in that folder and attaches.
    attach = {"port": 0, "root": "", "gen": 0}
    # paired phones (LAN listener) switch on their own: the browser phone page
    # and the VS Code webview stay where they are
    lan_attach = {"port": 0, "root": "", "gen": 0}
    switch_state = {"root": ""}
    spawned: dict = {}   # root -> Popen the hub started (one per folder)
    login_limit = LoginLimiter()   # phone user+password: slows guessing down
    # phone pairing (docs/PHONE_PAIRING.md v1.1): phones use the separate LAN
    # listener started below, so any main bind works (loopback included)
    pair_on = bool(pairing)
    pair_store = _pairing.PairStore() if pair_on else None   # .fp set once the LAN listener runs
    closing = threading.Event()   # tells open SSE streams to end
    note_recent_folder(ctx.root)
    chats: dict = {}
    chats_lock = threading.Lock()   # guards the registry; held only for dict work
    last_hit = {"t": time.time()}   # last request: a phone-spawned server stops once idle
    # serve_cmds' /mcp restart has no closure over these; hand it a reference
    ctx.chats_ref = chats
    ctx.chats_lock = chats_lock
    # One process, one restart: the reason is shared so a restart can wait for
    # EVERY chat to go idle instead of cutting a side chat mid-step.
    restart_state = {"reason": None}

    exit_lock = threading.Lock()

    _mcp_busy = threading.local()
    _mcp_deb = {"lock": threading.Lock(), "t": 0.0, "due": False}

    def _mcp_failed(_name):
        # godgpt/mcp.py calls this when a server dies / times out: re-read the
        # status and tell every chat (the Settings panel greys the row out).
        # STATUS ONLY (rebuild=False) and never re-entered: rebuilding a
        # registry lists tools, which spawns the server that just failed and
        # would fire this very hook again — an endless loop.
        if getattr(_mcp_busy, "on", False):
            return
        # collapse a burst (one failing server times out every queued call):
        # at most one status refresh per second, the last one trailing
        now = time.monotonic()
        with _mcp_deb["lock"]:
            wait = 1.0 - (now - _mcp_deb["t"])
            if wait > 0:
                if not _mcp_deb["due"]:
                    _mcp_deb["due"] = True
                    t = threading.Timer(wait, _mcp_trailing)
                    t.daemon = True
                    t.start()
                return
            _mcp_deb["t"] = now
        _mcp_busy.on = True
        try:
            refresh_mcp_live(ctx, chats, chats_lock, rebuild=False)
        except Exception:
            pass
        finally:
            _mcp_busy.on = False

    def _mcp_trailing():
        with _mcp_deb["lock"]:
            _mcp_deb["due"] = False
            _mcp_deb["t"] = 0.0
        _mcp_failed(None)

    try:
        from . import mcp as _mcp
        _mcp.on_failure(_mcp_failed, key="serve")
    except Exception:
        pass

    def _running_elsewhere(me_ui=None) -> list:
        """Chats still mid-run (or between the run's end and its inbox
        hand-off), the chat whose turn just ended excluded."""
        return [c for c in list(chats.values()) if c["ui"] is not me_ui and (
            c["ui"].busy or getattr(c["ui"], "unattended_active", False)
            or c.get("finishing"))]

    def _carry_autopilot(chat: dict, item) -> None:
        """A parked steer/run keeps only its text in the inbox. If it was to
        run unattended, its budget goes to the resume file instead."""
        o = (item[2] if len(item) > 2 else None) or {}
        if not o.get("unattended"):
            return
        try:
            rs.save_resume(ctx.root, {
                "at": time.time(), "reason": restart_state["reason"] or "restart",
                "max_turns": int(o.get("max_turns") or 0),
                "max_minutes": int(o.get("max_minutes") or 480)}, cid=chat["id"])
        except (OSError, TypeError, ValueError):
            pass

    def _park_pending() -> None:
        """Hand every not-yet-run input back to its chat inbox so
        _persist_inboxes writes it: a stored /steer and a claimed run still
        waiting in run_q both die with os._exit otherwise."""
        for c in list(chats.values()):
            lock, st = c.get("steer_lock"), c.get("state")
            moved = []
            if lock is not None and isinstance(st, dict):
                with lock:
                    s, st["steer"] = st.get("steer"), None
                if s is not None:
                    moved.append(str(s[0]))
                    _carry_autopilot(c, s)
            q = c.get("run_q")
            while q is not None:
                try:
                    item = q.get_nowait()
                except queue.Empty:
                    break
                if item is None:
                    q.put(None)     # a close sentinel stays for the worker
                    break
                if item[0]:
                    moved.append(str(item[0]))
                    _carry_autopilot(c, item)
                elif item[1]:
                    # an image-only run (empty text + media, legal per
                    # POST /api/run): the text inbox would drop the
                    # attachment and run_q dies with os._exit, so persist the
                    # whole tuple for the respawned server to replay.
                    try:
                        rs.save_pending_run(ctx.root, {
                            "at": time.time(), "item": [item[0] or "", item[1],
                                                        item[2] or {}]},
                            cid=c.get("id", "main"))
                    except (OSError, TypeError, ValueError):
                        pass
            if moved and "inbox_lock" in c:
                with c["inbox_lock"]:
                    c["inbox"].extend(moved)

    def _save_cut_autopilots(reason: str) -> None:
        """An autopilot still running when the bounded wait ran out never
        reaches the worker's save_resume: carry its remaining budget here."""
        for cid, c in list(chats.items()):
            u = c.get("unattended")
            if not u or u.get("saved"):
                continue
            if c["ctx"].interrupt.is_set() and not c.get("restart_stop"):
                continue    # the user pressed Stop: never revive that autopilot
            try:
                prog = u.get("prog") or {}
                spent = (time.time() - u["t0"]) / 60
                mt = int(u.get("max_turns") or 0)
                rs.save_resume(ctx.root, {
                    "at": time.time(), "reason": reason,
                    "max_turns": max(1, mt - prog.get("turn", 0)) if mt else 0,
                    "max_minutes": max(1, int(u.get("max_minutes", 480) - spent))},
                    cid=c.get("id", cid))
                u["saved"] = True
            except Exception:
                pass

    def exit_for_restart(me_ui=None, wait: float = 30.0):
        """One-shot: the first caller exits the process for the restart, every
        later caller returns at once. A chat whose turn ended must not cut
        another chat mid-run: wait (bounded — the 20 s watchdog stops what is
        still running) until no OTHER chat is busy, then persist every chat's
        inbox, parked steers/queued runs and cut autopilots right before
        os._exit, so nothing that arrived meanwhile dies with the process."""
        with exit_lock:
            if restart_state.get("exiting"):
                return
            restart_state["exiting"] = True
        reason = restart_state["reason"] or "restart"
        deadline = time.time() + wait
        while _running_elsewhere(me_ui) and time.time() < deadline:
            time.sleep(0.2)
        # Every chat has its own SSE stream, so every chat's tab must hear it.
        for c in list(chats.values()):
            c["ui"].info(f"restarting the server on the new code ({reason}) — the chat reloads in a moment")
            c["ui"]._broadcast("restarting", {"reason": reason})
        _park_pending()
        _persist_inboxes(ctx.root, chats)   # queued messages must outlive os._exit
        time.sleep(0.6)  # let the SSE clients get the news
        # again, last thing: a /api/run, /api/queue or /steer parked during the
        # sleep (answered 202) must survive too, and so must an autopilot the
        # bounded wait gave up on
        _park_pending()
        _save_cut_autopilots(reason)
        _persist_inboxes(ctx.root, chats)
        os._exit(rs.RESTART_EXIT)  # every step is already persisted; the supervisor respawns us

    def request_restart(reason: str, by: str | None = None) -> str:
        if not rs.supervised():
            return ("ERROR: this server was not started by the VS Code extension, so nothing would "
                    "start it again. Ask the user to restart it.")
        if restart_state["reason"]:
            if by:
                rs.save_continue(ctx.root, {"at": time.time(),
                                          "reason": restart_state["reason"]}, cid=by)
            return f"a restart is already scheduled ({restart_state['reason']})"
        ui.info("restart requested — checking that the code on disk starts…")
        err = rs.preflight(ctx.cfg)
        if err:
            ui.error(f"restart refused: the code on disk does not start — {err.splitlines()[0]}")
            return ("ERROR: restart refused — a test server from the code on disk did not come up. "
                    f"Fix this first:\n{err}")
        restart_state["reason"] = reason
        if by:
            # the agent asked for this restart: its chat continues on the new
            # code even when the run was attended (no resume file then)
            rs.save_continue(ctx.root, {"at": time.time(), "reason": reason}, cid=by)
        # The idle check spans ALL chats: replacing the process would cut a side
        # chat's run mid-step. A run that squeezes in during the preflight is
        # still caught — the worker's finally exits on the scheduled reason.
        if not any(c["ui"].busy or c["ui"].unattended_active
                   for c in list(chats.values())) and ui.try_begin():
            # idle: claim the slot so no run starts underneath us
            threading.Thread(target=exit_for_restart, args=(ui,), daemon=True).start()
            return ("OK: the code starts; restarting now. This chat continues "
                    "automatically on the new code.")
        threading.Thread(target=_restart_watchdog,
                         args=(chats, restart_state),
                         kwargs={"on_still_pending": exit_for_restart},
                         daemon=True).start()
        ui.info(f"restart scheduled ({reason}) — when this turn ends, at the latest in ~20 s")
        return ("OK: the new code starts. The server restarts when this turn ends (at the latest "
                "~20 s from now — a long run in any chat is stopped for it): finish your turn now "
                "with a one-line status. This chat continues automatically on the new code "
                "(an unattended run also carries its remaining budget).")

    ctx.request_restart = request_restart

    def _shown(chat, msgs):
        """Inbox messages an unattended run takes as its next turn: shown in
        every window as they enter the conversation."""
        for m in msgs or []:
            if str(m).strip():
                chat["ui"].user_msg(m)
        return msgs

    def worker_loop(chat: dict):
        """One chat's run loop: the old single-session worker(), reading that
        chat's queue/ctx/ui instead of the module-level singletons. A None item
        is the close sentinel — the thread retires with its chat."""
        cctx, ui, state = chat["ctx"], chat["ui"], chat["state"]
        run_q, steer_lock = chat["run_q"], chat["steer_lock"]
        is_main = chat["id"] == "main"
        while True:
            item = run_q.get()
            if item is None:
                break
            if chat.get("closed"):
                # close_chat won the race against a queued run: drop it
                # instead of executing on a chat whose session is archived
                continue
            text, media, opts = item
            opts = opts or {}
            state["opts"] = opts
            hub = getattr(cctx, "hub", None)
            base = hub.totals() if hub is not None else {}
            t0 = time.time()
            ui.begin_run()
            ui.user_msg(text, len(media or []),
                        [im for im in (media or []) if isinstance(im, dict)] or None)
            # The stop button arms ctx.interrupt; the flags were already
            # cleared at CLAIM time (ServeUI.try_begin, before the item hit
            # run_q) — clearing them HERE instead let a Stop pressed between
            # the claim and this dequeue vanish. Nothing to clear now; a Stop
            # that arrived after the claim must survive into this run.
            chat.pop("restart_stop", None)
            try:
                if state["agent"] is None:
                    # Restart-proof conversation: agent._persist snapshots the
                    # canonical history every step, so a server that (re)starts
                    # here can continue the conversation instead of forgetting.
                    # ensure_agent hydrates from session_path(ctx) — honoring
                    # ctx.session_name, so each chat restores its own history.
                    ensure_agent(cctx, state)
                chat_run_start(cctx, state, ui)
                _hub_mark(state["agent"], started=t0, ended=None, result="")
                # The chat's /api/queue inbox reaches the agent at EVERY step
                # boundary now, not only between turns: a message queued while
                # the agent blocks in a task fan-out (waiting on workers) lands
                # as soon as the current provider call ends. Peek/commit pair:
                # the message is removed from the chat inbox only AFTER it is
                # in the agent history, and a pending restart hands everything
                # back to the inbox for _persist_inboxes to write to disk.
                def _peek_inbox():
                    if restart_state["reason"]:
                        return []
                    with chat["inbox_lock"]:
                        return list(chat["inbox"])

                def _commit_inbox(t, _c=chat):
                    with _c["inbox_lock"]:
                        try:
                            _c["inbox"].remove(str(t))
                            chat["ui"].board_add("queue", str(t), "main", "delivered")
                            chat["ui"].user_msg(t)
                        except ValueError:
                            pass

                state["agent"].chat_inbox = _peek_inbox
                state["agent"].chat_inbox_commit = _commit_inbox
                # a /compact parked while this run holds the slot is fulfilled HERE,
                # on the worker thread, at every step boundary (never from the HTTP
                # thread: two writers on agent.msgs would corrupt the history)
                def _fulfil_compact(_c=chat, _a=state["agent"], _ui=ui):
                    if not _c["compact_req"].is_set():
                        return
                    _c["compact_req"].clear()
                    _ui.note(run_compact(_a))
                state["agent"].pre_step = _fulfil_compact
                if _live_plan(cctx):   # re-pin: steer/switch cleared the panel; a
                    try:               # fully-done checklist is history, not a plan
                        state["agent"]._emit_plan()
                    except Exception:
                        pass
                text = _rag_preface(cctx, text)
                # swarm: the chat's choice, applied to the live agent for this
                # run; the UI flag mirrors it
                _sw_on = bool(chat.get("swarm"))
                ui.swarm_active = _sw_on
                state["agent"].set_swarm(_sw_on)
                if opts.get("unattended"):
                    from .cli import run_unattended  # driver lives in the CLI
                    ui.unattended_active = True
                    prog: dict = {}
                    max_turns = int(opts.get("max_turns") or 0)
                    max_minutes = int(opts.get("max_minutes") or 480)
                    # exit_for_restart carries the budget over itself if the
                    # bounded wait gives up before this run reaches save_resume
                    chat["unattended"] = {"t0": t0, "max_turns": max_turns,
                                          "max_minutes": max_minutes, "prog": prog}
                    try:
                        out = run_unattended(state["agent"], ui, text,
                                             max_turns=max_turns, max_minutes=max_minutes,
                                             show_final=False, reflect=False,
                                             should_pause=lambda: bool(restart_state["reason"]),
                                             pause_info=prog,
                                             # once a restart is pending stop
                                             # draining: run_unattended could
                                             # take the inbox as the NEXT turn
                                             # text and then pause for the
                                             # restart — that text would die
                                             # with os._exit. Parked messages
                                             # are persisted and replayed.
                                             get_inbox=lambda: ([] if restart_state["reason"]
                                                                else _shown(chat, _drain_inbox(chat))))
                    finally:
                        ui.unattended_active = False
                    # Every chat hands its remaining budget to the respawned
                    # server in its own resume-<cid>.json (main keeps resume.json).
                    # A run the restart watchdog cut mid-turn never reaches the
                    # between-turns pause check, so it sets no "paused" flag:
                    # without this the autopilot would silently die on the new
                    # server (only the chat that ASKED for the restart gets a
                    # continue marker). A user-pressed stop is not a restart_stop.
                    if prog.get("paused") or (prog.get("interrupted")
                                              and chat.get("restart_stop")):
                        # carry the rest of the budget over to the respawned server
                        spent = (time.time() - t0) / 60
                        rs.save_resume(ctx.root, {
                            "at": time.time(), "reason": restart_state["reason"],
                            "max_turns": max(1, max_turns - prog.get("turn", 0)) if max_turns else 0,
                            "max_minutes": max(1, int(max_minutes - spent))},
                            cid=chat["id"])
                        (chat.get("unattended") or {})["saved"] = True
                else:
                    out = state["agent"].run(text, media=media)
                if chat["compact_req"].is_set():
                    # parked after the last step boundary: fold it NOW, while this
                    # worker still owns the agent, not at some next run (also covers
                    # an unattended autopilot that ended with the request pending)
                    chat["compact_req"].clear()
                    ui.note(run_compact(state["agent"]))
            except llm.Interrupted:
                out = "[stopped by user]"
            except (KeyboardInterrupt, SystemExit) as e:
                # run_unattended raises SystemExit(130) on a double Ctrl+C,
                # and a console Ctrl+C lands KeyboardInterrupt on THIS thread.
                # Both are BaseException: uncaught they would kill the worker
                # loop and brick the chat (every later run queues forever).
                cctx.interrupt.set()
                out = "[stopped by user]"
                ui.note(f"run interrupted ({type(e).__name__}) — worker stays alive")
            except Exception as e:
                out = f"[error] {e}"
            finally:
                chat.pop("unattended", None)   # the autopilot (if any) is over
                chat["finishing"] = True        # until the inbox hand-off below
                stats = ui.end_run(base, time.time() - t0)
                ui.end_in_run()  # from here ui.final closes the run for real
                _hub_mark(state["agent"], ended=time.time(), result=_result_line(out))
                ui.final(out, streamed=False, stats=stats)
                # A run that carried a resume/continue marker for THIS start
                # consumed it: drop the on-disk file now that the run ENDED —
                # not at startup. If the process dies mid-run (window reload),
                # the file survives and the next start replays the autopilot
                # instead of losing it silently. clear_if_same keeps a NEWER
                # marker (a restart requested during this run saved one).
                carry = chat.pop("carry", None)
                if carry is not None:
                    try:
                        rs.clear_if_same(ctx.root, carry[0], carry[1], carry[2])
                    except Exception:
                        pass
                # Auto-improvement: if the run struggled, a background agent
                # distils durable lessons into project memory (never blocks).
                # ...but not when the run ended because the user steered it: the
                # steered message takes over right now, it is not friction
                try:
                    with steer_lock:
                        _steered = state["steer"] is not None
                    if not _steered:
                        from .memory import maybe_reflect
                        maybe_reflect(cctx, ui, out or "", (stats or {}).get("run"))
                except Exception:
                    pass
                state["opts"] = None
                with steer_lock:
                    steer, state["steer"] = state["steer"], None
                if steer is not None:
                    # restart pending: run_q dies with os._exit — park it
                    if not restart_state["reason"] and ui.try_begin():
                        # the steered message takes the slot straight away
                        ui.info(f"steer: {steer[0][:80]}")
                        ui.board_add("steer", steer[0], "main", "delivered")
                        run_q.put(steer)
                    else:
                        # a concurrent /api/run or inbox follow-up won the
                        # slot: queue the text for THAT run's drain instead of
                        # running it unclaimed (busy=False breaks stop/close)
                        # or losing it entirely. A MEDIA steer must not take
                        # the text-only inbox - the attachment would vanish
                        # (the user sees their note arrive minus the image).
                        # Hand the FULL tuple back to the slot so the claimer's
                        # own finally runs it as a real run; a newer steer that
                        # already replaced this one wins and this falls back to
                        # the text inbox. Restart keeps the old carry path.
                        parked = False
                        if steer[1] is not None and not restart_state["reason"]:
                            with steer_lock:
                                if state["steer"] is None:
                                    state["steer"] = steer
                                    parked = True
                        if not parked:
                            with chat["inbox_lock"]:
                                chat["inbox"].append(steer[0])
                        if restart_state["reason"]:
                            _carry_autopilot(chat, steer)
                        ui.note("steer kept for the restart" if restart_state["reason"]
                                else ("steer kept whole for the next turn (attachment preserved)"
                                      if parked else
                                      "steer handed to the run that just claimed the chat"))
                for m in _drain_inbox(chat):
                    # a message queued via /api/queue that no turn consumed
                    if steer is not None:
                        # a steer also ends the run as "[stopped by user]", but
                        # nobody pressed Stop: the steered run takes it along
                        with chat["inbox_lock"]:
                            chat["inbox"].append(m)
                    elif (isinstance(out, str) and out == "[stopped by user]"
                          and not (restart_state["reason"] and chat.get("restart_stop"))):
                        # (a restart-watchdog stop is not a user Stop: its
                        # queued text is persisted below, not handed back)
                        # Stop means stop: hand it back to the UI instead of
                        # auto-starting a run the user just cancelled
                        ui.note(f"queued message returned after stop: {m[:60]}")
                        ui._broadcast("queue_return", {"text": m})
                    elif restart_state["reason"]:
                        # a restart is pending: run_q dies with os._exit, so
                        # re-park the message in the inbox — exit_for_restart
                        # persists it and the new server replays it. (This is
                        # how "don't restart!" queued mid-run survives.)
                        with chat["inbox_lock"]:
                            chat["inbox"].append(m)
                    elif ui.try_begin():
                        # claim the slot: a run must never execute with busy=False
                        # (stop would no-op, close would not be refused, /api/run
                        # would queue a second concurrent run)
                        ui.info(f"queued message starts a follow-up run: {m[:60]}")
                        ui.board_add("queue", m, "main", "run")
                        run_q.put((m, None, {}))
                    else:
                        # a run claimed the slot meanwhile: keep it for that run's drain
                        with chat["inbox_lock"]:
                            chat["inbox"].append(m)
                chat["finishing"] = False
                if restart_state["reason"]:
                    # exits only once every OTHER chat is idle (bounded): a
                    # side chat mid-run is not cut by this chat's turn ending
                    exit_for_restart(ui)

    def _wake_if_idle(chat: dict) -> None:
        """A background job finished while its chat sat idle: claim the run
        slot and queue a wake-up run so the agent reports what the job
        produced. When the chat is busy nothing is needed — jobs.notify_done
        already said() into the running turn's inbox."""
        try:
            if chat.get("closed") or restart_state["reason"]:
                return      # a run started now would only be cut by the restart
            cui = chat["ui"]
            if (not cui.busy and not getattr(cui, "unattended_active", False)
                    and cui.try_begin()):
                chat["run_q"].put((
                    "[background job finished] One of your background jobs "
                    "finished. Summarize what it produced for the user: use "
                    "jobs(action='list') then jobs(action='read', job=N).",
                    None, {}))
        except Exception:
            pass

    def _build_chat(cid: str, chat_ctx=None) -> dict:
        """Build one chat (ctx + ui + queue + worker thread) WITHOUT touching
        the registry — the caller registers it under chats_lock, so creating a
        chat and claiming its id is one atomic step. 'main' adopts the ctx the
        CLI built; a side chat gets a fresh Ctx on the SAME cfg — sharing the
        endpoint/config is deliberate (one model, one settings page), while
        plan_mode, safety, interrupt, hub and the conversation stay per-chat.
        ctx.session_name is what routes its history to session-<cid>.jsonl."""
        if chat_ctx is None:
            chat_ctx = Ctx(ctx.cfg, ctx.root, None)
            chat_ctx.session_name = cid
            # one worker budget for the WHOLE server: max_total_workers caps
            # live workers across every chat, not per chat (8 chats must not
            # mean 8x the staff on one GPU)
            chat_ctx._worker_slots = ctx._worker_slots
        chat_ui = ServeUI()
        chat_ctx.ui = chat_ui        # tools and sub-agents reach the UI via ctx
        chat_ui.ctx = chat_ctx       # approvals watch this chat's interrupt event
        # the model this chat was switched to (restart, fork); '' = all well
        lost = load_chat_override(chat_ctx)
        if lost:
            chat_ui.note(lost)
        # the chat's persisted swarm choice rides the same sidecar; the UI
        # flag simply mirrors it (swarm is a prompt mode, not a run)
        try:
            _sw = load_chat_swarm(chat_ctx, cid)
        except Exception:
            _sw = False
        chat_ui.swarm_active = _sw
        chat = {"id": cid, "ctx": chat_ctx, "ui": chat_ui,
                "swarm": _sw,
                "state": {"agent": None, "opts": None, "steer": None},
                "steer_lock": threading.Lock(), "run_q": queue.Queue(),
                "inbox": [], "inbox_lock": threading.Lock(),
                # a /compact that arrived while the chat was busy: parked here, the
                # worker folds the history at its next step boundary (agent.pre_step)
                "compact_req": threading.Event(),
                "thread": None}
        # The Agents tab / say feature read the live agent through this lambda;
        # per-chat, so a side chat's ctx_fill can't point at the main agent.
        chat_ui.agent_ref = lambda: chat["state"]["agent"]
        def _rr(reason, _cid=cid):
            return request_restart(reason, by=_cid)
        chat_ctx.request_restart = _rr
        # _release_slot (serve_cmds) has no access to exit_for_restart; this
        # closure is its hand-off: a NON-worker claim releasing while a
        # restart is pending must be able to fire the exit, or the server
        # sits in restart-pending limbo (no worker finally will ever run).
        # Threaded so the caller's HTTP response still goes out;
        # exit_for_restart is one-shot, so extra hand-offs return at once.
        chat["restart_handoff"] = lambda: threading.Thread(
            target=exit_for_restart, args=(chat_ui,), daemon=True).start()
        # a background job finishing on an idle chat starts a wake-up run
        chat_ctx.job_wake = lambda: _wake_if_idle(chat)
        chat_ctx.chat_api = lambda op, args, _c=chat_ctx: chat_api(_c, op, args)
        chat_ctx.peers = lambda: list(chats.items())     # presence.py
        chat_ctx.config_changed = lambda: clear_provider_caches()    # /profile in any chat
        chat["thread"] = threading.Thread(target=worker_loop, args=(chat,),
                                          daemon=True, name=f"godgpt-run-{cid}")
        chat["thread"].start()
        return chat

    def make_chat(cid: str, chat_ctx=None) -> dict:
        with chats_lock:
            chat = _build_chat(cid, chat_ctx)
            chats[cid] = chat
        return chat

    def _peek_session(c):
        """(title, message count) of a chat whose agent is not built yet, read
        from its session file; cached on the chat by (mtime, size)."""
        try:
            sp = session_path(c["ctx"])
            st = sp.stat()
        except OSError:
            return "new chat", 0
        key = (st.st_mtime_ns, st.st_size)
        hit = c.get("peek")
        if hit and hit[0] == key:
            return hit[1], hit[2]
        title, n = "new chat", 0
        try:
            with sp.open("r", encoding="utf-8", errors="replace") as f:
                for ln in f:
                    if not ln.strip():
                        continue
                    n += 1
                    if title == "new chat" and '"role": "user"' in ln[:40]:
                        try:
                            m = json.loads(ln)
                        except ValueError:
                            continue
                        txt = llm._text_of(m.get("content"))
                        if txt.strip() and not txt.startswith(("[Summary of steps", "[stopped")):
                            title = _title_of(txt) or "new chat"
        except OSError:
            pass
        c["peek"] = (key, title, n)
        return title, n

    def chat_list() -> list:
        """Rows for the chat switcher: id, busy, title, message count. The title
        is the chat's first user message — the agent keeps its msgs in memory,
        so this costs nothing; a chat nobody spoke in is 'new chat'."""
        with chats_lock:
            items = list(chats.items())
        rows = []
        for cid, c in items:
            agent = c["state"]["agent"]
            if agent is None:
                # not built until the chat's first run after a restart: the
                # saved file still knows the title and the message count
                title, n_msgs = _peek_session(c)
            else:
                msgs = list(getattr(agent, "msgs", []) or [])
                n_msgs = len(msgs)
                title = "new chat"
                for m in msgs:
                    if m.get("role") == "user":
                        title = _title_of(llm._text_of(m.get("content"))) or "new chat"
                        break
            rows.append({"id": cid, "busy": bool(c["ui"].busy),
                         "title": title, "messages": n_msgs})
        return rows

    def _chat_msgs(c):
        """(msgs, busy) of a chat: the agent's in-memory history when it has
        one, else its session file (text only - no image bytes)."""
        agent = c['state']['agent']
        if agent is not None:
            msgs = list(getattr(agent, 'msgs', []) or [])
        else:
            try:
                from .agent import load_msgs
                msgs = load_msgs(c['ctx'], restore=False)   # text only: no image bytes
            except Exception:
                msgs = []
        return msgs, bool(c['ui'].busy)

    def _last_reply(c, limit=3000):
        msgs, _ = _chat_msgs(c)
        for m in reversed(msgs):
            if m.get('role') == 'assistant' and not m.get('tool_calls'):
                t = llm._text_of(m.get('content')).strip()
                if t:
                    return t[-limit:]
        return ''

    def _hist_rows(c, n=6, cap=4000):
        """The last n messages of a chat as compact lines (role, tool names,
        clipped text), so one chat can pick up another's thread instead of
        guessing from its final sentence. n is capped at 20 and the whole
        answer at cap chars - the NEWEST messages win when the cap bites, so a
        history read can never flood the caller's context."""
        msgs, _ = _chat_msgs(c)
        try:
            n = int(n)
        except (TypeError, ValueError):
            n = 6
        n = max(1, min(n, 20))
        rows = []
        for m in msgs[-n:]:
            role = str(m.get('role') or '?')
            txt = ' '.join(str(llm._text_of(m.get('content'))).split())
            tcs = m.get('tool_calls') or []
            if tcs:
                names = ', '.join(str(t.get('name') or '?') for t in tcs[:6])
                txt = ('[calls: ' + names + '] ' + txt).strip()
            if role == 'tool':
                txt = ('[' + str(m.get('name') or '') + '] ' + txt).strip()
            if len(txt) > 500:
                txt = txt[:500] + '...'
            rows.append(role + ': ' + (txt or '(empty)'))
        keep = []
        total = 0
        for r in reversed(rows):            # newest first until the cap bites
            total += len(r) + 1
            if total > cap and keep:
                keep.append('(%d older message(s) dropped)' % (len(rows) - len(keep)))
                break
            keep.append(r)
        return list(reversed(keep))

    def _deliver(c, me_ctx, me, text):
        """Hand a message to another chat and start its run; returns the tool's
        answer. A busy target takes the message into its inbox: it lands at
        that run's next step boundary, or starts a follow-up run.
        The hand-off belongs on the audit trail of BOTH chats: the board is how
        a parallel chat's work becomes visible from here (the all-chats view
        merges these rows). link={from,to,text} marks it for the Board graph:
        both rings carry the same directed edge, so the client dedupes by pair
        -> one edge, drawn from either chat's board, labelled with what was
        transported."""
        if restart_state['reason']:
            return 'ERROR: the server is about to restart; try again after it is back'
        msg = ("[message from chat '" + me + "'; answer it with the chat tool: "
               "action=send chat=" + me + "]\n" + text)
        claimed, queued = c['ui'].try_begin(), False
        if not claimed:
            _code, res = _park_or_start(c, msg)
            if not res.get('ok'):
                return 'ERROR: chat ' + c['id'] + ' was closed'
            queued = not res.get('started')
            if queued and not c['ui'].busy:
                # the run ended between the refused claim and the append: its
                # own drain may have missed the message, so hand it on here
                _release_slot(c, restart_pending=bool(restart_state['reason']),
                              already_released=True)
        c['ui'].info('message from chat ' + me + ': ' + text[:80])
        _lk = {'from': me, 'to': c['id'], 'text': text}
        c['ui'].board_add('say', 'message from chat ' + me + ': ' + text[:120],
                          me, 'sent', link=_lk)
        my_ui = getattr(me_ctx, 'ui', None)
        if my_ui is not None:
            my_ui.board_add('say', 'sent to chat ' + c['id'] + ': ' + text[:120],
                            c['id'], 'sent', link=_lk)
        if claimed:
            c['run_q'].put((msg, None, None))
        if queued:
            return ('queued for chat ' + c['id'] + ': it is busy, so the message reaches it at '
                    'its next step or right after this run. Do not resend it; use '
                    'action=wait or action=read for the reply.')
        return 'sent to chat ' + c['id'] + '; it is running now. Use action=read on it later for its reply.'

    def chat_api(me_ctx, op, args):
        # backs the chat tool: list / send / read / history / wait / new across
        # the chats of this server
        me = getattr(me_ctx, 'session_name', '') or 'main'
        if op == 'list':
            rows = []
            for r in chat_list():
                rid = r['id']
                tag = ' (this chat)' if rid == me else ''
                st = 'busy' if r['busy'] else 'idle'
                rows.append(rid + tag + ' [' + st + '] ' + str(r['messages']) + ' msgs - ' + r['title'])
            return '\n'.join(rows)
        if op == 'new':
            # a side chat from the tool: the same lifecycle as POST /api/chat/new
            # (claim the id under the lock, build OUTSIDE it - a thread starts -,
            # then re-check cap+collision before registering).
            if restart_state['reason']:
                return 'ERROR: the server is about to restart; try again after it is back'
            cid = ''
            with chats_lock:
                if len(chats) < MAX_CHATS:
                    cid = _new_chat_id(chats)
            if not cid:
                return 'ERROR: too many chats (' + str(MAX_CHATS) + ' max) - close one first'
            c = _build_chat(cid)
            with chats_lock:
                if len(chats) < MAX_CHATS and cid not in chats:
                    chats[cid] = c
                    registered = True
                else:
                    registered = False
            if not registered:
                c['run_q'].put(None)   # retire the worker we just started
                return 'ERROR: too many chats (' + str(MAX_CHATS) + ' max) - close one first'
            text = str(args.get('text') or '').strip()
            if text:
                return 'created chat ' + cid + '; ' + _deliver(c, me_ctx, me, text)
            return ('created chat ' + cid + ' (idle, empty) - give it work with '
                    'action=send chat=' + cid)
        with chats_lock:
            c = chats.get(str(args.get('chat') or '').strip())
        if c is None:
            return 'ERROR: no such chat (use action=list)'
        st = 'busy' if (c['ui'].busy or getattr(c['ui'], 'unattended_active', False)) else 'idle'
        if op == 'read':
            return '[' + c['id'] + ' is ' + st + '] latest reply:\n' + (_last_reply(c) or '(none yet)')
        if op == 'history':
            rows = _hist_rows(c, args.get('n'))
            return ('[' + c['id'] + ' is ' + st + '] last ' + str(len(rows)) +
                    ' message(s):\n' + ('\n'.join(rows) or '(no messages yet)'))
        if op == 'wait':
            # the missing half of send: block here instead of busy-polling a
            # chat. Ends when the target goes idle, the timeout bites, or MY
            # run is stopped (Stop must not leave me parked for minutes).
            if c['id'] == me:
                return 'ERROR: that is this chat - it cannot wait on itself'
            try:
                timeout = float(args.get('timeout') or 60)
            except (TypeError, ValueError):
                timeout = 60.0
            timeout = max(0.0, min(timeout, 600.0))
            # 'finishing': between two runs, while the inbox is handed on
            was_busy = st == 'busy' or bool(c.get('finishing'))
            t_end = time.monotonic() + timeout
            while (c['ui'].busy or getattr(c['ui'], 'unattended_active', False)
                   or c.get('finishing')):
                sev = getattr(me_ctx, 'interrupt', None)
                if sev is not None and sev.is_set():
                    return ('stopped while waiting for chat ' + c['id'] +
                            '; it may still be running - check with action=read')
                if time.monotonic() >= t_end:
                    return ('chat ' + c['id'] + ' is STILL BUSY after ' + ('%gs' % timeout) +
                            ' - keep working and action=read it later')
                # A message the user typed while I wait must not sit in
                # the inbox until the timeout bites: the run drains it at
                # the next step boundary anyway, so end the wait NOW and
                # let the agent react to the human instead of the peer.
                with chats_lock:
                    mc = chats.get(me)
                if mc is not None:
                    with mc['inbox_lock']:
                        pend = mc['inbox'][0] if mc['inbox'] else None
                    if pend:
                        who = ('another chat' if str(pend).startswith("[message from chat '")
                               else 'user')
                        return (who + ' messaged this chat while you waited for '
                                'chat ' + c['id'] + ' (it lands in your history '
                                'now) - react to it: ' + str(pend)[:200])
                time.sleep(0.25)
            rep = _last_reply(c)
            if not was_busy:
                return ('chat ' + c['id'] + ' is already idle; latest reply:\n' +
                        (rep or '(none yet)'))
            return 'chat ' + c['id'] + ' finished; latest reply:\n' + (rep or '(none yet)')
        if op == 'send':
            if c['id'] == me:
                return 'ERROR: that is this chat'
            text = str(args.get('text') or '').strip()
            if not text:
                return 'ERROR: text is empty'
            return _deliver(c, me_ctx, me, text)
        return 'ERROR: unknown action (list | send | read | history | wait | new)'

    main = make_chat("main", chat_ctx=ctx)
    # the live registry, for introspection and the selftest: chat_api is a
    # closure over it, so a test can drive every action without HTTP.
    ctx.chat_registry = chats
    # The main chat keeps the original names: global endpoints, the restart
    # notices and the unattended-resume slot all mean "the main chat".
    ui = main["ui"]
    state = main["state"]
    run_q = main["run_q"]
    steer_lock = main["steer_lock"]

    # Side chats live in memory only, their history is on disk: bring back
    # every session-p<digits>.jsonl (newest MAX_CHATS-1) so a restart does not
    # strand them. Closed chats are archived on close, so they stay closed.
    try:
        import re as _re
        from pathlib import Path as _P
        found = []
        for fp in (_P(ctx.root) / ".godgpt").glob("session-p*.jsonl"):
            mm = _re.match(r"^session-(p\d+)\.jsonl$", fp.name)
            if mm and fp.stat().st_size > 0:
                found.append((fp.stat().st_mtime, mm.group(1)))
        keep = sorted(found, reverse=True)[:MAX_CHATS - 1]
        for _mt, rcid in reversed(keep):
            make_chat(rcid)
    except Exception:
        pass

    def clear_provider_caches():
        """Every chat caches its own providers, fallback and prompt: a new key
        or endpoint must reach all of them, not just main."""
        with chats_lock:
            rows = list(chats.values())
        for c in rows:
            try:
                project_changed(c, restart_pending=bool(restart_state["reason"]))
            except Exception:
                pass

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # keep the console clean
            pass

        def setup(self):
            # v1.1: the LAN pairing listener does its TLS handshake lazily, in
            # this thread (do_handshake_on_connect=False), so a silent LAN
            # client would pin the thread forever. A socket timeout set before
            # the first byte covers the handshake and the request read. SSE is
            # unaffected: it only blocks on writes and re-arms its own 120 s
            # deadline in _sse once the request is parsed.
            if getattr(self.server, "pair_lan", False):
                try:
                    self.request.settimeout(_pairing.LAN_IO_TIMEOUT)
                except OSError:
                    pass
            super().setup()

        def _cors(self):
            # NOT a blanket "*": this server has no auth and holds an API key.
            # Only the extension webview and localhost pages may READ it —
            # a random website the user visits must not be able to fetch
            # /api/config or drive /api/run from the browser. (The same
            # allowlist gates the POSTs themselves in do_POST — see
            # post_origin_blocked, so reading and mutating never drift.)
            origin = str(self.headers.get("Origin") or "")
            if _origin_allowed(origin):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "content-type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")

        def _send(self, code: int, obj, headers=()):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            for k, v in headers:
                self.send_header(k, v)
            self._cors()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        def _send_image(self, raw: bytes, mime: str):
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("X-Content-Type-Options", "nosniff")
            # the name is the content's hash: it can never change
            self.send_header("Cache-Control", "private, max-age=31536000, immutable")
            self._cors()
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except OSError:
                pass

        def _body(self) -> dict:
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise ValueError("bad Content-Length")
            # cap shared with do_POST's 413 gate — see _MAX_BODY
            if not 0 <= n <= _MAX_BODY:
                raise ValueError(f"body too large (max {_MAX_BODY // 1_000_000} MB)")
            raw = self.rfile.read(n) if n else b""
            return json.loads(raw.decode("utf-8")) if raw else {}

        def _proxy(self, method: str, body: bytes = b"") -> None:
            """Forward this /api request to the attached server (another
            GodGPT on this PC) and stream its answer back — SSE included.
            Sent from loopback with no Origin, so that server's gates treat
            it as a local native client. Upstream gone: detach and say so."""
            import http.client
            fwd = self._fwd()
            port_, gen = fwd["port"], fwd["gen"]
            sse = urlsplit(self.path).path == "/api/events"
            try:
                up = http.client.HTTPConnection("127.0.0.1", port_, timeout=130 if sse else 600)
                hdrs = {"Content-Type": "application/json"} if method == "POST" else {}
                up.request(method, self.path, body=body or None, headers=hdrs)
                r = up.getresponse()
            except OSError:
                gone = fwd["root"]
                fwd.update(port=0, root="", gen=gen + 1)
                self._send(502, {"ok": False, "error": f"the GodGPT server for {gone} is not "
                                 "running any more: back to this server's folder"})
                return
            try:
                self.send_response(r.status)
                for k in ("Content-Type", "Cache-Control", "X-Accel-Buffering"):
                    if r.getheader(k):
                        self.send_header(k, r.getheader(k))
                self.send_header("Connection", "close")
                if not sse and r.getheader("Content-Length"):
                    self.send_header("Content-Length", r.getheader("Content-Length"))
                self.end_headers()
                if not sse:
                    self.wfile.write(r.read())
                    return
                while not closing.is_set() and fwd["gen"] == gen:
                    chunk = r.read1(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except OSError:
                pass
            finally:
                up.close()

        def _phone(self) -> bool:
            """This listener faces the phone: the hub, or the main one when
            there is no hub. Only it follows folder switches, so a phone
            attaching elsewhere never redirects the VS Code webview."""
            return getattr(self.server, "phone_facing", True)

        def _fwd(self) -> dict:
            """Where this listener's phone is attached (port 0 = this server)."""
            return lan_attach if self._lan() else attach

        def _attached(self, path: str) -> bool:
            """This request goes to the attached server (not the folder list)."""
            return bool(self._fwd()["port"]) and self._phone() and path.startswith("/api/") and \
                path not in ("/api/folders", "/api/folder")

        def _remote_authed(self) -> bool:
            """The request carries the valid remote token (cookie, Bearer or ?t=)."""
            q = parse_qs(urlsplit(self.path).query)
            tok = request_token(self.headers, q)
            # a paired phone's own device token opens the same doors (pairing.py)
            return token_ok(tok, remote_tok) or bool(_pairing.device_for_token(tok))

        def _gate(self) -> bool:
            """Remote-access gate, run before ANY route: a client on this machine
            passes as before; anything else needs the remote token. Answers 401
            itself and returns False when the request must stop here."""
            last_hit["t"] = time.time()
            if not self._lan() and urlsplit(self.path).path in _pairing.OPEN_PATHS:
                self._not_found()   # v1.1: pairing start/claim live on the LAN listener only
                return False
            if (not self._lan() and is_loopback(self.client_address[0])
                    and not proxied(self.headers)):
                # this PC - unless the Host header says a web page reached us
                # through DNS rebinding (evil.example -> 127.0.0.1)
                if _pairing.loopback_host(self.headers.get("Host")) or self._remote_authed():
                    return True
                self._send(403, {"ok": False, "error": "a local request must address localhost, "
                                 "127.0.0.1 or [::1] (Host header)"})
                return False
            if self._remote_authed():
                return True
            path = urlsplit(self.path).path
            if self._lan():
                # v1.1: anonymous, the LAN listener reaches pairing start/claim
                # only (404 unless --pairing, rate-limited); no password login
                # and no login/locked page there
                if self.command == "POST" and path in _pairing.OPEN_PATHS:
                    return True
                if path in ("/api/login", "/m", "/m/"):
                    self._not_found()
                    return False
            elif self.command == "POST" and path == "/api/login":
                return True   # the login itself (rate-limited in _login)
            if path in ("/m", "/m/"):
                from .mobile import LOCKED_PAGE, LOGIN_PAGE
                self._send_html(401, LOGIN_PAGE if phone_login_configured() else LOCKED_PAGE)
            else:
                self._send(401, {"ok": False, "error": "remote access needs the token "
                                 "(open the /m?t=… link the server printed)"})
            return False

        def _not_found(self) -> None:
            """404 for a route this listener does not serve (v1.1: start/claim
            off the LAN listener, login pages on it). A small body is drained
            so the reply is not lost to a reset on close."""
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if 0 < n <= 65536:
                try:
                    self.rfile.read(n)
                except OSError:
                    pass
            elif n != 0:
                self.close_connection = True
            self._send(404, {"ok": False, "error": "not found"})

        def _pair_route(self, method: str, path: str) -> bool:
            """Phone pairing and paired devices (pairing.api, docs/PHONE_PAIRING.md).
            True = answered. local = this PC itself: never on the LAN pairing
            listener, loopback, not proxied, a localhost Host header."""
            ip = self.client_address[0]
            prox = bool(proxied(self.headers))
            local = self._local_pc()
            auth = str(self.headers.get("Authorization") or "")
            bearer = (auth[7:].strip() if auth[:7].lower() == "bearer "
                      else request_token(self.headers, parse_qs(urlsplit(self.path).query)))
            try:
                blen = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                blen = -1
            res = _pairing.api(pair_store, method, path, self._body, ip, local, pair_on, bearer,
                               proxied=prox, body_len=blen)
            if res is None:
                return False
            code, obj, hdrs = res
            if code == 413:
                self.close_connection = True   # the body was never read
            self._send(code, obj, headers=hdrs)
            return True

        def _lan(self) -> bool:
            """This request came in on the LAN pairing listener (v1.1): never
            trusted as this PC, whatever its source address says."""
            return bool(getattr(self.server, "pair_lan", False))

        def _local_pc(self) -> bool:
            return (not self._lan() and is_loopback(self.client_address[0])
                    and not proxied(self.headers)
                    and _pairing.loopback_host(self.headers.get("Host")))

        def _mic_ok(self) -> bool:
            """May this request open this PC's microphone? Only a page open on
            this PC: _local_pc, no trace of any proxy or tunnel (a wider net
            than proxied(): cloudflared, ngrok, Via), and an allowlisted Origin.
            The Origin is REQUIRED: another GodGPT server's _proxy relays a
            phone from loopback with no forwarding header and no Origin."""
            for h in self.headers.keys():
                if h.lower().startswith(("x-forwarded", "forwarded", "x-real-", "x-original-",
                                         "x-client-ip", "true-client-ip", "via", "cf-",
                                         "cdn-loop", "tailscale-", "ngrok-")):
                    return False
            return self._local_pc() and _origin_allowed(self.headers.get("Origin"))

        def _dictate(self, body: dict) -> None:
            """POST /api/dictate: always HTTP 200, {ok: false, error} on refusal."""
            from . import winspeech
            if not self._mic_ok():
                self._send(200, {"ok": False, "error": "dictation with the PC microphone only "
                                 "works from a page open on this PC"})
                return
            action = body.get("action")
            if action == "start":
                res = winspeech.start(body.get("language"))
            elif action == "poll":
                res = winspeech.poll(body.get("id"))
            elif action == "stop":
                res = winspeech.stop(body.get("id"))
            else:
                res = {"ok": False, "error": "action must be start, poll or stop"}
            self._send(200, res)

        def _login(self) -> None:
            """POST /api/login {user, password}: the phone's sign-in form. A
            right login gets the token cookie, exactly like the /m?t= link."""
            origin = self.headers.get("Origin")
            n = 0
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                pass
            raw = self.rfile.read(n) if 0 < n <= 4096 else b""
            if origin and post_origin_blocked(origin) and not (
                    same_host_origin(origin, self.headers.get("Host"))
                    or same_host_origin(origin, self.headers.get("X-Forwarded-Host"))):
                self._send(403, {"ok": False, "error": "cross-origin request blocked"})
                return
            if not phone_login_configured():
                self._send(404, {"ok": False, "error": "no phone login is set: on the PC run "
                                 "godgpt --phone-password"})
                return
            if not remote_tok:
                self._send(503, {"ok": False, "error": "this server has no access token "
                                 "(no home folder to keep it in)"})
                return
            w = login_limit.wait()
            if w > 0:
                self._send(429, {"ok": False, "wait": int(w) + 1,
                                 "error": f"too many wrong attempts: try again in {int(w) + 1}s"})
                return
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                self._send(400, {"ok": False, "error": "bad request"})
                return
            if check_phone_login(str(body.get("user") or ""), str(body.get("password") or "")):
                login_limit.ok()
                self._send(200, {"ok": True}, headers=[(
                    "Set-Cookie", f"{REMOTE_COOKIE}={remote_tok}; Path=/; HttpOnly; "
                    "SameSite=Strict; Max-Age=31536000")])
                return
            login_limit.failed()
            self._send(401, {"ok": False, "error": "wrong user name or password"})

        def _send_html(self, code: int, html: str, headers=()):
            body = html.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; script-src 'unsafe-inline'; "
                             "style-src 'unsafe-inline'; img-src 'self' data: blob:; "
                             "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        def do_OPTIONS(self):
            if not self._gate():
                return
            self.send_response(204)
            self._cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            if not self._gate():
                return
            path = urlsplit(self.path).path  # ?last=… and friends are ignored
            if path in ("/m", "/m/"):
                # the phone chat page (godgpt/mobile.py). Arriving with ?t=:
                # trade it for an HttpOnly cookie and drop it from the address
                # bar, so the token is not left in history or a shared screenshot.
                q = parse_qs(urlsplit(self.path).query)
                if (q.get("t") or [""])[0]:
                    self.send_response(303)
                    given = q["t"][0]
                    # the remote token, or a paired phone's device token: the
                    # cookie then holds that same token
                    keep = remote_tok if token_ok(given, remote_tok) else (
                        given if _pairing.device_for_token(given) else "")
                    if keep:
                        self.send_header("Set-Cookie",
                                         f"{REMOTE_COOKIE}={keep}; Path=/; HttpOnly; "
                                         "SameSite=Strict; Max-Age=31536000")
                    self.send_header("Location", "/m")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                from .mobile import PAGE
                self._send_html(200, PAGE)
                return
            if path.startswith(("/api/pair/", "/api/devices")) and self._pair_route("GET", path):
                return
            if self._attached(path):
                self._proxy("GET")
                return
            if path == "/health":
                self._send(200, {"ok": True, "app": "godgpt", "version": __version__})
            elif path == "/api/state":
                c = self._chat((parse_qs(urlsplit(self.path).query).get("session") or [""])[0])
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                # Same payload as always, plus which chat it describes and the
                # switcher rows — one round trip for the whole header.
                payload = _state_payload(c["ctx"], c["ui"])
                payload["session"] = c["id"]
                payload["chats"] = chat_list()
                self._send(200, payload)
            elif chat_model_id(path):
                c = self._chat(chat_model_id(path))
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                self._send(200, chat_model_payload(c["ctx"], c["id"]))
            elif chat_think_id(path):
                c = self._chat(chat_think_id(path))
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                self._send(200, chat_think_payload(c["ctx"]))
            elif path == "/api/chats":
                self._send(200, {"ok": True, "chats": chat_list()})
            elif path == "/api/config":
                self._send(200, _config_payload(ctx, ui))
            elif path == "/api/mcp":
                # every configured server, disabled / not-yet-started included
                rows = mcp_status_rows(ctx)
                ui.mcp_status(rows)
                self._send(200, {"ok": True, "servers": rows})
            elif path == "/api/stats":
                # session-scoped like its neighbours: a side tab must see its
                # own token/tool totals, not main's
                c = self._chat((parse_qs(urlsplit(self.path).query).get("session") or [""])[0])
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                self._send(200, {"ok": True, **c["ui"].snapshot_stats()})
            elif path == "/api/models":
                q = parse_qs(urlsplit(self.path).query)
                if (q.get("profile") or [""])[0].strip():
                    self._profile_models(q["profile"][0])
                    return
                ep = ctx.cfg.endpoint
                provider = (q.get("provider") or [ep.provider])[0]
                base = (q.get("base_url") or [ep.base_url])[0]
                # the configured api_key goes ONLY to the configured server:
                # an arbitrary base_url here used to receive a Bearer-authorized
                # request (key exfiltration + SSRF from any page that could
                # reach the port)
                key = ep.api_key if str(base).rstrip("/") == str(ep.base_url).rstrip("/") else ""
                self._send(200, _list_models(provider, base, key, cfg=ctx.cfg))
            elif path == "/api/providers":
                # free LLM presets (providers.py): never a key, only has_env_key
                # + has_free_key / free_ready / free_reason (free_router.status)
                from .serve_cmds import _providers_payload
                self._send(200, _providers_payload(ctx.cfg))
            elif path == "/api/rag":
                try:
                    from .rag import get_rag
                    self._send(200, get_rag(ctx).status())
                except Exception as e:
                    self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
            elif path == "/api/free/models":
                # one free preset's live model list + its priority order (the
                # Settings model editor); the preset's key never leaves here
                try:
                    from . import free_router
                    q = parse_qs(urlsplit(self.path).query)
                    c = self._chat((q.get("session") or [""])[0])
                    if c is None:
                        self._send(404, {"ok": False, "error": "no such chat"})
                        return
                    r = free_router.live_models(c["ctx"].cfg, (q.get("preset") or [""])[0])
                    self._send(200 if r.get("ok") else 404, r)
                except Exception as e:
                    self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
            elif path == "/api/history":
                # Replay rows for a freshly opened/reloaded chat tab: the
                # saved conversation, in the same shape as a transcript.
                try:
                    q = parse_qs(urlsplit(self.path).query)
                    c = self._chat((q.get("session") or [""])[0])
                    if c is None:
                        self._send(404, {"ok": False, "error": "no such chat"})
                        return
                    name = (q.get("name") or [""])[0]   # an archive preview wins over session
                    # the Ctx (not cfg) so session_name picks the right file
                    # snapshot (seq + live) first, then rows/workers
                    self._send(200, history_payload(c["ui"], c["ctx"], name))
                except ValueError as e:
                    self._send(400, {"ok": False, "error": str(e)})
                except Exception as e:
                    self._send(500, {"ok": False,
                                     "error": f"{type(e).__name__}: {e}"})
            elif path.startswith("/api/image/"):
                # an image kept beside the session: what history rows and the
                # worker log point at instead of carrying the bytes
                from .agent import kept_image
                c = self._chat((parse_qs(urlsplit(self.path).query).get("session") or [""])[0])
                raw, mime = kept_image(c["ctx"], path[len("/api/image/"):]) if c else (None, "")
                if raw is None:
                    self._send(404, {"ok": False, "error": "no such image"})
                    return
                self._send_image(raw, mime)
            elif path == "/api/sessions":
                try:
                    from .agent import list_sessions
                    c = self._chat((parse_qs(urlsplit(self.path).query).get("session") or [""])[0])
                    if c is None:
                        self._send(404, {"ok": False, "error": "no such chat"})
                        return
                    # per-chat: a side chat lists ITS session file (+ the
                    # shared archive pool), and reports ITS busy flag — the
                    # Ctx (not cfg) so session_name picks the right file
                    self._send(200, {"ok": True, "sessions": list_sessions(c["ctx"]),
                                     "busy": bool(c["ui"].busy)})
                except Exception as e:
                    self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
            elif path == "/api/memory":
                try:
                    from .memory import get_memory
                    mem = get_memory(ctx)
                    self._send(200, {"ok": True, "entries": mem.all(),
                                     "inject": mem.inject_block()})
                except Exception as e:
                    self._send(500, {"ok": False,
                                     "error": f"{type(e).__name__}: {e}"})
            elif path == "/api/events":
                c = self._chat((parse_qs(urlsplit(self.path).query).get("session") or [""])[0])
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                self._sse(c["ui"])
            elif path == "/api/agents":
                sid = (parse_qs(urlsplit(self.path).query).get("session") or [""])[0]
                if str(sid or "").strip() == "all":
                    # every chat's hub at once; each record tagged with its chat id
                    with chats_lock:
                        every = list(chats.items())
                    self._send(200, {"ok": True, "agents": _all_chat_rows(every)})
                    return
                c = self._chat(sid)
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                # each chat has its own hub, so the Agents tab shows that
                # chat's tree, not every chat's at once
                self._send(200, {"agents": _agent_rows(c["ctx"])})
            elif path == "/api/board":
                # Board tab replay: the chat<->agent interaction log so far
                # (dispatches, reports, say/steer/queue hand-offs).
                # ?all=1: every chat's board merged, rows tagged with 'chat'
                # (the webview polls this; SSE board events stay per-chat).
                q = parse_qs(urlsplit(self.path).query)
                if str((q.get("all") or [""])[0]).strip().lower() in ("1", "true", "yes"):
                    with chats_lock:
                        every = list(chats.items())
                    self._send(200, {"ok": True, "all": True,
                                     "board": board_all_payload(every)})
                    return
                c = self._chat((q.get("session") or [""])[0])
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                with c["ui"]._lock:
                    rows = list(c["ui"].board)
                self._send(200, {"ok": True, "board": rows})
            elif path == "/api/toolcall":
                # the whole call behind a tool row: the live tool_end carries a
                # 400-char preview and /api/history 160 chars — the UIs fetch
                # the rest on demand (?id=<call id>&mi=<history message index>)
                qs = parse_qs(urlsplit(self.path).query)
                c = self._chat((qs.get("session") or [""])[0])
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                from .agent import tool_call_full, load_msgs
                cid = (qs.get("id") or [""])[0]
                mi = (qs.get("mi") or [None])[0]
                ag = c["state"].get("agent")
                got = None
                if ag is not None:
                    got = tool_call_full(getattr(ag, "msgs", None), cid, mi)
                if got is None:
                    try:
                        got = tool_call_full(load_msgs(c["ctx"], restore=False), cid, mi)
                    except Exception:
                        got = None
                if got is None:
                    self._send(404, {"ok": False, "error": "call not in this chat's history "
                                     "(a worker's calls live in its own transcript)"})
                    return
                self._send(200, dict(got, ok=True, id=cid))
            elif path == "/api/jobs/output":
                # a background job's whole kept output (jobs.py keeps ~64 KB):
                # the strips show an 8k tail, this is the full terminal
                qs = parse_qs(urlsplit(self.path).query)
                c = self._chat((qs.get("session") or [""])[0])
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                from .jobs import read_job
                try:
                    jid = int((qs.get("id") or [""])[0])
                except ValueError:
                    self._send(400, {"ok": False, "error": "bad job id"})
                    return
                txt = read_job(c["ctx"], jid, max_chars=10_000_000)
                if txt.startswith("ERROR:"):
                    self._send(404, {"ok": False, "error": txt[6:].strip()})
                    return
                self._send(200, {"ok": True, "id": jid, "text": txt})
            elif path == "/api/jobs":
                c = self._chat((parse_qs(urlsplit(self.path).query).get("session") or [""])[0])
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                try:
                    from .jobs import list_jobs
                    self._send(200, {"jobs": list_jobs(c["ctx"])})
                except Exception as e:
                    self._send(500, {"ok": False,
                                     "error": f"{type(e).__name__}: {e}"})
            elif path.startswith("/api/agents/"):
                aid = path[len("/api/agents/"):]
                # same routing rule as /api/agents: an id lives in the hub of the
                # chat that spawned the agent (default: main)
                c = self._chat((parse_qs(urlsplit(self.path).query).get("session") or [""])[0])
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                if (parse_qs(urlsplit(self.path).query).get("report") or [""])[0] == "1":
                    self._send(*worker_report(c["ctx"], aid))
                    return
                live = getattr(c["ctx"], "agent_index", None) or {}
                rec = next((r for r in _hub_records(c["ctx"]) if str(r.get("id")) == aid), None)
                inst = live.get(aid)
                if inst is None:
                    try:
                        inst = live.get(int(aid))
                    except (TypeError, ValueError):
                        pass
                if rec is None and inst is None:
                    self._send(404, {"ok": False, "error": f"no such agent: {aid}"})
                else:
                    out = {k: v for k, v in (rec or {}).items() if k != "transcript"}
                    if inst is not None and hasattr(inst, "transcript"):
                        try:
                            # live transcript only when non-empty: a finished
                            # worker frees its msgs (memory), its history then
                            # lives in the hub snapshot — same rule as tree()
                            tr = inst.transcript()
                            out["transcript"] = tr or (rec or {}).get("transcript") or []
                        except Exception as e:
                            out["transcript"] = (rec or {}).get("transcript") or []
                            out["transcript_error"] = str(e)
                    else:
                        out["transcript"] = (rec or {}).get("transcript") or []
                    self._send(200, out)
            elif path == "/api/folders" and self._phone():
                # the phone's folder switcher: folders GodGPT ran in (and runs
                # in right now), plus the "folders" config list
                running = local_servers(skip_port=self.server.server_address[1])
                cur = self._fwd()["root"] or str(ctx.root)
                rows = folder_choices(ctx.cfg, cur, running=running, home=str(ctx.root))
                self._send(200, {"ok": True, "current": cur, "folders": rows})
            elif path in ("/", ""):
                self._send(200, {"ok": True, "app": "godgpt",
                                 "hint": "POST /api/run {text}; watch /api/events (SSE)"})
            else:
                self._send(404, {"ok": False, "error": f"no such path: {path}"})

        def _chat(self, cid) -> dict:
            """Resolve a chat id from ?session= / the body. Empty means 'main',
            so every pre-parallel client keeps hitting the original chat; an
            unknown id returns None and the caller answers 404."""
            cid = str(cid or "").strip() or "main"
            with chats_lock:
                return chats.get(cid)

        def _profile_models(self, name):
            """/api/models with `profile`: that profile's own server, asked with
            its own key. Nothing else in the request counts, so the key cannot
            be pointed at another base_url."""
            from . import profiles
            ep = profiles.endpoint(str(name).strip(), ctx.cfg)
            if ep is None:
                self._send(400, {"ok": False, "error": f"no profile named {str(name)!r}"})
                return
            self._send(200, _list_models(ep.provider, ep.base_url, ep.api_key, cfg=ctx.cfg))

        def _sse(self, ui):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self._cors()
            self.send_header("Connection", "close")
            self.end_headers()
            # the browser's own reconnect sends Last-Event-ID; a page that
            # reconnects by hand (tab back in view, after /api/history) ?since=
            since = str(self.headers.get("Last-Event-ID") or "").strip() \
                or (parse_qs(urlsplit(self.path).query).get("since") or [""])[0]
            q, back, resync, cur = ui.subscribe_since(since)
            todo = _live_plan(getattr(ui, "ctx", None))
            if todo:
                # fresh subscriber: replay the retained checklist (same
                # (name, payload) shape as _broadcast)
                q.put_nowait(("plan", {"items": todo, "worker": False}))
            # ... and the retained status frames: a tab opened mid-swarm sees the
            # batches still running, and the MCP panel has its rows at once
            for _frame in ui.batches():
                try:
                    q.put_nowait(("batch", _frame))
                except queue.Full:
                    pass
            _rows = ui.mcp_status()
            if _rows:
                try:
                    q.put_nowait(("mcp", {"servers": list(_rows)}))
                except queue.Full:
                    pass
            # replay any still-open approval/ask cards: a reload, a tab
            # switch or a second window must be able to answer them (the
            # agent is blocked waiting on exactly these ids)
            with ui._lock:
                for e in ui._pending.values():
                    if e.get("ev") and e.get("kind"):
                        try:
                            q.put_nowait((e["kind"], e["ev"]))
                        except queue.Full:
                            pass
            # A half-open tab (pulled cable, sleeping laptop) never sends a
            # RST, so a write to it can block this handler thread forever and
            # its subscriber with it — a thread + queue leak per dead tab. A
            # write deadline turns that stall into a socket.timeout, which the
            # OSError handler below already reads as "gone": the loop ends and
            # unsubscribe runs. Generous on purpose: we ping every 15 s, so a
            # live client (even a throttled background tab) drains long inside
            # 120 s and only a genuinely stuck one is cut.
            try:
                self.connection.settimeout(120)
            except OSError:
                pass
            def frame(it):
                seq = getattr(it, "seq", None)
                sid = f"id: {ui._epoch}:{seq}\n" if seq is not None else ""
                return f"{sid}event: {it[0]}\ndata: {json.dumps(it[1], ensure_ascii=False)}\n\n"

            resync_msg = 'event: resync\ndata: {"reason": "missed events are gone"}\n\n'
            try:
                if resync:   # the id moves on: the browser must not ask again
                    self.wfile.write((f"id: {cur}\n" + resync_msg).encode("utf-8"))
                elif back:
                    self.wfile.write("".join(frame(_ev(n, p, s)) for s, n, p in back).encode("utf-8"))
                self.wfile.flush()
                while not closing.is_set():   # a folder switch ends every stream
                    try:
                        msg = frame(q.get(timeout=15))
                    except queue.Empty:
                        msg = ": ping\n\n"
                    if getattr(q, "gap", False):   # this client lost events
                        q.gap = False
                        msg = resync_msg + msg
                    self.wfile.write(msg.encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                ui.unsubscribe(q)

        def do_DELETE(self):
            # same gates as do_POST: remote token, then the CSRF origin check
            path = urlsplit(self.path).path
            if not self._gate():
                return
            origin = self.headers.get("Origin")
            if post_origin_blocked(origin) and not (
                    self._remote_authed()
                    and (same_host_origin(origin, self.headers.get("Host"))
                         or same_host_origin(origin, self.headers.get("X-Forwarded-Host")))):
                self._send(403, {"ok": False, "error": "cross-origin request blocked"})
                return
            if path.startswith("/api/devices/") and self._pair_route("DELETE", path):
                return
            if path == "/api/providers/custom":
                from . import providers
                pid = (parse_qs(urlsplit(self.path).query).get("id") or [""])[0]
                try:
                    with _CFG_LOCK:
                        gone = providers.delete_user(pid)
                except ValueError as e:
                    self._send(404, {"ok": False, "error": str(e)})
                    return
                except OSError as e:
                    self._send(500, {"ok": False, "error": f"could not save: {e}"})
                    return
                self._send(200, {"ok": True, "deleted": gone})
                return
            self._send(404, {"ok": False, "error": "not found"})

        def do_POST(self):
            if getattr(self.server, "pair_lan", False):
                # The request line + headers are in: this POST may carry a
                # multi-MB media body. The pairing listener's short request-
                # read timeout (setup) is for idle or silent sockets - a
                # phone uploading screenshots over a slow link must not be
                # cut mid-body (see _LAN_POST_IDLE).
                try:
                    self.connection.settimeout(_LAN_POST_IDLE)
                except OSError:
                    pass
            path = urlsplit(self.path).path
            # CSRF gate BEFORE anything else: CORS only gates response READING;
            # the request itself runs, and a text/plain cross-origin POST needs
            # no preflight, so a random page could otherwise drive /api/run.
            # Same allowlist as _cors (post_origin_blocked). No Origin header
            # (curl, scripts, node fetch) = native client, allowed. GET/SSE are
            # unchanged: reads are gated by CORS. Drain the body first so the
            # socket stays sane on a keep-alive connection.
            if not self._gate():
                return
            if path == "/api/login":
                self._login()
                return
            if path == "/api/logout":
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if 0 < n <= 4096:
                        self.rfile.read(n)
                except (ValueError, OSError):
                    pass
                self._send(200, {"ok": True}, headers=[(
                    "Set-Cookie", f"{REMOTE_COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0")])
                return
            origin = self.headers.get("Origin")
            # the phone page posts from its own origin (http://<pc-ip>:port),
            # which the localhost allowlist does not know: accepted only on a
            # request that ALSO carries the token (SameSite=Strict cookie)
            if post_origin_blocked(origin) and not (
                    self._remote_authed()
                    and (same_host_origin(origin, self.headers.get("Host"))
                         or same_host_origin(origin, self.headers.get("X-Forwarded-Host")))):
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if 0 < n <= _MAX_BODY:
                        self.rfile.read(n)
                except (ValueError, OSError):
                    pass
                self._send(403, {"ok": False, "error": "cross-origin request blocked"})
                return
            if path.startswith(("/api/pair/", "/api/devices")) and self._pair_route("POST", path):
                return
            try:
                # 413 BEFORE buffering: a body over the cap must never be read
                # into RAM (that is the whole point of _MAX_BODY). HTTP/1.0
                # here — the socket closes after the response, so the unread
                # remainder costs nothing.
                if int(self.headers.get("Content-Length") or 0) > _MAX_BODY:
                    self._send(413, {"ok": False, "error":
                                     f"body too large (max {_MAX_BODY // 1_000_000} MB)"})
                    return
            except ValueError:
                pass  # junk Content-Length: _body answers 400
            try:
                body = self._body()
                if not isinstance(body, dict):
                    raise ValueError("body must be a JSON object")
            except ValueError as e:  # includes json.JSONDecodeError
                self._send(400, {"ok": False, "error": str(e)})
                return
            if path == "/api/dictate":
                # BEFORE _attached: _proxy would relay a phone to the other
                # server as a local client. This PC's mic is the same either way.
                self._dictate(body)
                return
            if self._attached(path):
                self._proxy("POST", json.dumps(body).encode("utf-8"))
                return
            if path == "/api/transcribe":
                # voice dictation: base64 audio -> text through the stt chain
                # (endpoint -> local -> groq, and groq only if stt.groq). No
                # backend is a 200 with
                # fallback:"webspeech" so the page can silently use Web Speech.
                import base64 as _b64
                from . import stt
                b64 = str(body.get("audio") or "").strip()
                if b64.startswith("data:"):     # tolerate a raw data URL
                    b64 = b64.split(",", 1)[-1]
                try:
                    raw = _b64.b64decode(b64)
                except ValueError:
                    raw = b""
                if not raw:
                    self._send(400, {"ok": False, "error": "empty audio"})
                    return
                name = str(body.get("name") or "voice.webm")
                mime = str(body.get("mime") or "audio/webm")
                # optional language pin (BCP-47 short code): live dictation
                # sends the language it detected on the first slice so the
                # rest of the take cannot flip (4 s slices fool auto-detect)
                import re as _relang
                lang = _relang.sub(r"[^A-Za-z0-9_-]", "", str(body.get("language") or ""))[:16]
                # engine pick from the dictation UI: "" (config chain) |
                # "local" (never leave this machine) | "groq" (cloud first).
                prefer = str(body.get("backend") or "").strip().lower()
                if prefer not in ("local", "groq"):
                    prefer = None
                # carry-over: the tail of what this take already heard, so the
                # next slice continues the sentence instead of starting a new
                # one (kills the periods and repeated words at slice seams)
                carry = _relang.sub(r"\s+", " ", str(body.get("context") or ""))[:240].strip()
                text, backend, err = stt.transcribe(raw, mime, name, ctx.cfg,
                                                    lang=lang or None, prefer=prefer,
                                                    context=carry or None)
                if text is None:
                    from . import winspeech
                    # device: this client may use /api/dictate instead
                    self._send(200, {"ok": False, "error": err or "no speech backend",
                                     "fallback": "webspeech",
                                     "device": self._mic_ok() and winspeech.available()})
                else:
                    resp = {"ok": True, "text": text, "backend": backend}
                    if backend == "local" and not lang and stt.last_info.get("lang"):
                        resp["lang"] = stt.last_info["lang"]
                        resp["lang_prob"] = stt.last_info.get("prob", 0)
                    self._send(200, resp)
                return
            if path in ("/api/run", "/api/steer"):
                text = str(body.get("text") or "").strip()
                if not text and not (body.get("media") or []):
                    # an image with no text is a legitimate message (the
                    # composer allows it: "what does this show?")
                    self._send(400, {"ok": False, "error": "empty text"})
                    return
                c = self._chat(body.get("session"))
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                # Local names on purpose (never rebind the enclosing ui/state):
                # a rebinding would go local to do_POST and break the other
                # branches. Everything below is THIS chat's busy flag, queue,
                # steer slot and slash-command state.
                cui, cstate = c["ui"], c["state"]
                crun_q, csteer_lock, cctx = c["run_q"], c["steer_lock"], c["ctx"]
                slash_claimed = False
                if path == "/api/run" and text.startswith("/"):
                    if not cui.try_begin():
                        # /compact is the one slash command that works DURING a run:
                        # it must not touch agent.msgs from this thread, so park a
                        # request the worker fulfils at its next step boundary
                        # (agent.pre_step). The answer arrives as info/done events
                        # exactly like the quiet-server path.
                        if text.strip().lower().split(" ", 1)[0] == "/compact":
                            c["compact_req"].set()
                            if cui.try_begin():
                                # the run ended between the two claims: the worker
                                # already passed its end-of-run fulfilment check, so
                                # fold HERE rather than strand the request until
                                # some next run (the worker thread cannot touch the
                                # agent now — we hold the slot)
                                c["compact_req"].clear()
                                try:
                                    ans = run_compact(ensure_agent(cctx, cstate))
                                except Exception as e:
                                    ans = f"compact failed: {e}"
                                cui.end_in_run()
                                cui.final(ans, streamed=False)
                                _release_slot(c,
                                              restart_pending=bool(restart_state["reason"]),
                                              already_released=True)
                                self._send(202, {"ok": True, "slash": True})
                                return
                            cctx.ui.note("compact queued \u2014 it folds the history "
                                         "at the next step of the running turn")
                            self._send(202, {"ok": True, "slash": True,
                                              "compact_queued": True})
                            return
                        self._send(409, {"ok": False, "error": "busy"})
                        return
                    slash_claimed = True
                    try:
                        answer, rewritten = _slash_command(cctx, cstate, text)
                    except Exception as e:
                        answer, rewritten = f"command failed: {e}", None
                    if answer is not None:
                        # final() alone: broadcasting info() too made every
                        # slash answer appear twice (an info line AND a bubble)
                        cui.end_in_run()
                        cui.final(answer, streamed=False)   # releases the slot
                        # a /steer accepted DURING the slash command has no
                        # worker finally to drain it (the worker never ran) —
                        # hand it the slot now or it strands until some later
                        # unrelated run's finally replays it
                        # (_release_slot also drains a message queued meanwhile)
                        # already_released: final() set busy=False above and
                        # broadcast done — a new run may have claimed the slot
                        # in between; _release_slot must not wipe its claim.
                        _release_slot(c, restart_pending=bool(restart_state["reason"]),
                                      already_released=True)
                        self._send(202, {"ok": True, "slash": True})
                        return
                    if rewritten is not None:
                        text = rewritten          # custom command: run as a prompt
                    else:                         # not a command after all: free it
                        slash_claimed = False
                        _release_slot(c, restart_pending=bool(restart_state["reason"]))
                # Parse the payload before claiming the slot: a malformed
                # body must not leave busy=True behind.
                parts = []
                for m in body.get("media") or []:
                    if not isinstance(m, dict):
                        continue
                    name = str(m.get("name") or "file")
                    mime = str(m.get("mime") or "").lower()
                    ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
                    if mime.startswith("image/") or ext in _IMG_EXT:
                        try:
                            part = _image_part_from_client(m)
                        except ValueError as e:
                            if slash_claimed:     # custom slash command held the slot
                                _release_slot(c, restart_pending=bool(restart_state["reason"]))
                            self._send(400, {"ok": False, "error": str(e)})
                            return
                        if part is not None:
                            parts.append(part)
                    elif (mime.startswith("audio/") or
                          ext in (".mp3", ".wav", ".m4a", ".ogg", ".flac")):
                        # audio input: same chain as /api/transcribe (endpoint -> groq -> local)
                        import base64 as _b64
                        from . import stt
                        try:
                            raw = _b64.b64decode(str(m.get("data") or ""))
                        except ValueError:
                            raw = b""
                        try:
                            txt, _backend, _err = stt.transcribe(raw, mime, name, ctx.cfg)
                        except Exception:
                            if slash_claimed:     # custom slash command held the slot
                                slash_claimed = False
                                _release_slot(c, restart_pending=bool(restart_state["reason"]))
                            raise
                        parts.append({"type": "text",
                                      "text": f"[transcription of attached audio {name}]\n{txt}"
                                              if txt else
                                              f"(attached audio file {name} — set audio_transcription "
                                              "in godgpt.json to transcribe it)"})
                    elif (mime.startswith("video/") or
                          ext in (".mp4", ".webm", ".mov", ".mkv")):
                        import base64 as _b64
                        try:
                            raw = _b64.b64decode(str(m.get("data") or ""), validate=True)
                        except Exception:
                            raw = b""
                        if not raw:
                            parts.append({"type": "text",
                                          "text": f"(attached video {name} — unreadable data)"})
                        elif len(raw) > _media.MAX_VIDEO_BYTES:
                            parts.append({"type": "text",
                                          "text": f"(attached video {name} — "
                                                  f"{len(raw) // 1_000_000} MB > "
                                                  f"{_media.MAX_VIDEO_BYTES // 1_000_000} MB limit)"})
                        else:
                            parts.extend(_media.video_parts(raw, name, ctx.cfg))
                    else:
                        parts.append({"type": "text",
                                      "text": f"(attached {mime or 'unknown'} file {name} — not shown to the model)"})
                opts = None
                if body.get("unattended"):
                    opts = {"unattended": True,
                            "max_turns": body.get("max_turns") or 0,
                            "max_minutes": body.get("max_minutes") or 480}
                if isinstance(body.get("swarm"), bool):
                    # per-chat persistent run-mode choice: store, mirror on the
                    # UI, persist (un-checking must clear the sidecar too)
                    c["swarm"] = bool(body["swarm"])
                    cui.swarm_active = bool(body["swarm"])
                    try:
                        save_chat_swarm(cctx, c["id"], c["swarm"])
                    except OSError:
                        pass
                if restart_state["reason"]:
                    if slash_claimed:
                        # a custom slash command claimed the slot above; free it
                        # before parking/refusing or the chat stays busy forever
                        # (restart pending: a stored steer is parked, not run)
                        slash_claimed = False
                        _release_slot(c, restart_pending=True)
                    # a scheduled restart must not be postponed forever by fresh
                    # runs. Plain text parks in the server inbox (persisted
                    # before os._exit, replayed by the respawned server); media,
                    # unattended runs and slash commands still need a live slot,
                    # so they keep the 409 client-queue path.
                    if (path == "/api/run" and not (parts or opts)
                            and not text.startswith("/")):
                        self._send(*_park_or_start(c, text, restart_pending=True))
                    else:
                        self._send(409, {"ok": False, "error": "a restart is pending — "
                                                               "send again in a few seconds"})
                    return
                if path == "/api/steer":
                    with csteer_lock:      # one steer slot per chat
                        if not cui.try_begin():
                            cur = cstate["opts"] or {}
                            if opts is None and cur.get("unattended"):
                                opts = dict(cur)  # steering redirects an unattended run, it doesn't end it
                            replaced = cstate["steer"] is not None
                            cstate["steer"] = (text, parts or None, opts)
                            # steer_event interrupts ONLY the main agent —
                            # live workers keep running and their reports
                            # still reach the steered turn
                            cctx.steer_event.set()
                            cui.info("steer: interrupting the current run — your message goes next"
                                     + (" (replaces the previous steer)" if replaced else ""))
                            self._send(202, {"ok": True, "steered": True})
                            return
                    crun_q.put((text, parts or None, opts))
                    cui.info(f"run: {text[:80]}" + (" (unattended)" if opts else ""))
                    self._send(202, {"ok": True, "steered": False})
                elif not (slash_claimed or cui.try_begin()):
                    # busy: plain text lands in the server inbox (visible to
                    # every window, survives reload AND restart, drains between
                    # turns or right after the run); bodies that need the full
                    # run path (media, unattended opts, slash commands) keep
                    # the 409 so the webview re-queues them locally as before
                    if parts or opts or text.startswith("/"):
                        self._send(409, {"ok": False, "error": "busy"})
                    else:
                        self._send(*_park_or_start(c, text))
                else:
                    crun_q.put((text, parts or None, opts))
                    cui.info(f"run: {text[:80]}" + (" (unattended)" if opts else ""))
                    self._send(202, {"ok": True})
            elif path == "/api/folder" and self._phone():
                # switch to another folder GodGPT knows (folder_choices): never
                # an arbitrary path from the phone
                fwd = self._fwd()
                want = str(body.get("path") or "").strip()
                running = local_servers(skip_port=self.server.server_address[1])
                rows = folder_choices(ctx.cfg, fwd["root"] or str(ctx.root),
                                      running=running, home=str(ctx.root))
                row = next((r for r in rows if want and
                            os.path.normcase(r["path"]) == os.path.normcase(want)), None)
                if row is None:
                    self._send(400, {"ok": False, "error": "not one of your folders: start "
                                     "GodGPT there once, or add it to \"folders\" in "
                                     "~/.godgpt/config.json"})
                    return
                if os.path.normcase(row["path"]) == os.path.normcase(str(ctx.root)):
                    fwd.update(port=0, root="", gen=fwd["gen"] + 1)   # back home
                    self._send(200, {"ok": True, "root": row["path"], "mode": "home"})
                    return
                if row.get("port"):
                    fwd.update(port=int(row["port"]), root=row["path"], gen=fwd["gen"] + 1)
                    self._send(200, {"ok": True, "root": row["path"], "mode": "attached",
                                     "port": fwd["port"]})
                    return
                if getattr(self.server, "spawns", False):
                    # the hub: start a server in that folder, attach when it answers
                    self._send(*_start_folder(row["path"], fwd))
                    return
                if restart_state["reason"] or switch_state["root"]:
                    self._send(409, {"ok": False, "error": "the server is already restarting"})
                    return
                # claim EVERY chat's run slot, so no run starts on the old
                # folder while this server goes down; never released (the
                # server is being replaced), except on refusal
                with chats_lock:
                    every = list(chats.values())
                claimed = []
                for c in every:
                    if not c["ui"].try_begin():
                        for k in claimed:
                            _release_slot(k)
                        self._send(409, {"ok": False, "error": "a chat in this folder is busy: "
                                         "stop it first"})
                        return
                    claimed.append(c)
                switch_state["root"] = row["path"]
                fwd.update(port=0, root="", gen=fwd["gen"] + 1)
                self._send(202, {"ok": True, "root": row["path"], "mode": "restart"})

                def _switch():
                    time.sleep(0.3)   # let the answer reach the phone first
                    closing.set()
                    for c in every:   # wake the SSE loops so they see closing
                        try:
                            c["ui"]._broadcast("folder", {"root": row["path"]})
                        except Exception:
                            pass
                    srv.shutdown()
                threading.Thread(target=_switch, daemon=True, name="godgpt-folder").start()
            elif path == "/api/restart":
                msg = request_restart(str(body.get("reason") or "").strip() or "requested from the UI")
                ok = not msg.startswith("ERROR")
                self._send(200 if ok else 409, {"ok": ok, "text": msg})
            elif path == "/api/chat/new":
                # A side chat is cheap: a Ctx, a UI, a thread. The id is short
                # and path-safe because it becomes session-<id>.jsonl.
                # Optional {role}: the chat starts with that job title's
                # persona and a read-only tool kit (cross-chat review: a
                # second, independent context auditing a diff).
                role = str(body.get("role") or "").strip().lower()
                if role:
                    from .prompt import role_defs
                    if role not in role_defs(ctx.cfg, ctx.root)[0]:
                        self._send(400, {"ok": False,
                                         "error": f"unknown role '{role}'"})
                        return
                # The lock is held only for registry dict work — never across
                # _build_chat (starts a thread) or _send (blocking socket
                # write). Shape: claim a candidate id under the lock, build
                # OUTSIDE it, then re-acquire to re-check cap+collision and
                # register. A concurrent POST that picked the same ms-based id
                # loses the re-check, retires its unregistered chat on the None
                # sentinel and answers 409 — nothing half-built enters the
                # registry. (The cap can be momentarily over-ambitious between
                # the two lock sections; the re-check at registration is what
                # actually enforces it.)
                cid = ""
                with chats_lock:
                    if len(chats) < MAX_CHATS:
                        cid = _new_chat_id(chats)   # ms-based, strictly increasing
                if not cid:
                    self._send(409, {"ok": False, "error": "too many chats"})
                    return
                chat = _build_chat(cid)
                if role:
                    chat["ctx"].chat_role = role
                with chats_lock:
                    if len(chats) < MAX_CHATS and cid not in chats:
                        chats[cid] = chat
                        registered = True
                    else:
                        registered = False
                if not registered:
                    chat["run_q"].put(None)   # retire the worker we just started
                    self._send(409, {"ok": False, "error": "too many chats"})
                    return
                self._send(200, {"ok": True, "id": cid})
            elif chat_model_id(path):
                # this chat only; /api/config stays the project's
                c = self._chat(chat_model_id(path))
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                self._send(*set_chat_model(c, body, restart_pending=bool(restart_state["reason"])))
            elif chat_think_id(path):
                # this chat only; no 409 when busy: the next model call uses it
                c = self._chat(chat_think_id(path))
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                self._send(*set_chat_think(c["ctx"], body))
            elif path == "/api/chat/fork":
                # "fork a chat from turn N" (roadmap #6): copy the source's
                # persisted conversation (optionally only the first `upto`
                # user turns) into a brand-new chat's session file, then
                # build the chat on it. The source keeps running untouched.
                src = str(body.get("from") or "main")
                try:
                    upto = int(body.get("upto") or 0)
                except (TypeError, ValueError):
                    upto = 0
                # Same shape as /api/chat/new: fork_session (file I/O),
                # _build_chat (starts a thread) and _send (blocking write) all
                # run OUTSIDE chats_lock; the lock only guards id claim and
                # the re-check-and-register at the end.
                cid = ""
                with chats_lock:
                    if len(chats) < MAX_CHATS:
                        cid = _new_chat_id(chats)   # collision-safe (see serve_cmds)
                if not cid:
                    self._send(409, {"ok": False, "error": "too many chats"})
                    return
                ok_cp, nkept, err = fork_session(ctx.root, src, cid, upto,
                                                 turn=body.get("turn"),
                                                 key=str(body.get("key") or ""))
                if not ok_cp:
                    self._send(400, {"ok": False, "error": err})
                    return
                chat = _build_chat(cid)
                with chats_lock:
                    if len(chats) < MAX_CHATS and cid not in chats:
                        chats[cid] = chat
                        registered = True
                    else:
                        registered = False
                if not registered:
                    chat["run_q"].put(None)   # retire the worker we just started
                    self._send(409, {"ok": False, "error": "too many chats"})
                    return
                self._send(200, {"ok": True, "id": cid, "messages": nkept})
            elif path == "/api/queue":
                # mid-run inbox: the UI hands a queued message to a running
                # (typically unattended) chat so it lands between turns
                c = self._chat(body.get("session"))
                txt = str(body.get("text") or "").strip()
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                elif not txt:
                    self._send(400, {"ok": False, "error": "text required"})
                else:
                    # one code path for idle / busy / restart-pending: claim the
                    # slot atomically or park in the inbox (the inbox survives
                    # the restart exit, so a pending restart no longer refuses)
                    self._send(*_park_or_start(c, txt,
                                               restart_pending=bool(restart_state["reason"])))
            elif path == "/api/swarm":
                # Persist the swarm toggle the moment the box flips. The old
                # design only stored the choice with the next /api/run, so
                # switching chats (or reloading) before sending re-read the
                # stale server truth and silently unchecked the box.
                c = self._chat(body.get("session"))
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                else:
                    on = bool(body.get("swarm"))
                    c["swarm"] = on
                    c["ui"].swarm_active = on
                    try:
                        save_chat_swarm(c["ctx"], c["id"], on)
                    except OSError:
                        pass
                    self._send(200, {"ok": True, "swarm": on})
            elif path == "/api/mcp/restart":
                # one server by name; every chat's registry is rebuilt so the
                # tools of a server that came back are offered again
                name = str(body.get("name") or "")
                ok, err = mcp_restart(ctx, name)
                rows = refresh_mcp_live(ctx, chats, chats_lock)
                ui.mcp_status(rows)
                self._send(200, {"ok": ok, "servers": rows,
                                 **({"error": err} if err else {})})
            elif path == "/api/browser/show":
                # VS Code 'Open Browser for Sign-in': the visible GodGPT browser
                # window, where the user signs in for the browser tool
                from .tools.browser import open_signin_window
                ok, msg = open_signin_window(ctx.cfg, str(body.get("url") or ""))
                self._send(200 if ok else 400,
                           {"ok": ok, ("note" if ok else "error"): msg})
            elif path == "/api/chat/close":
                cid = str(body.get("id") or "").strip()
                # All the logic lives in module-level close_chat() so the
                # selftest covers every branch without an HTTP round trip.
                self._send(*close_chat(chats, chats_lock, cid,
                                       restart_pending=bool(restart_state["reason"])))
            elif path == "/api/agent/say":
                # Talk to one agent (main or a live worker) directly: the text
                # lands in its history before its next provider call.
                aid = body.get("id")
                text = str(body.get("text") or "").strip()
                # each chat owns a hub, so an agent id only means something
                # inside the chat that spawned it (default: main)
                c = self._chat(body.get("session"))
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                live = getattr(c["ctx"], "agent_index", None) or {}
                inst = live.get(str(aid))
                if inst is None:
                    try:
                        inst = live.get(int(aid))
                    except (TypeError, ValueError):
                        pass
                # A finished WORKER is throwaway: run_task built a one-shot
                # Agent nobody will run again, so its inbox never drains —
                # refuse instead of losing the text. Main persists across runs,
                # so say-to-main between turns still works.
                rec = next((r for r in (c["ctx"].hub.tree() if c["ctx"].hub else [])
                            if str(r.get("id")) == str(aid)), None)
                why = _say_refusal(text, inst, rec)
                if why == "empty":
                    self._send(400, {"ok": False, "text": "empty message"})
                elif why:
                    self._send(409, {"ok": False, "text": why})
                else:
                    inst.say(text)
                    c["ui"].info(f"say → #{aid}: {text[:80]}")
                    c["ui"].board_add("say", text, f"#{aid}", "delivered")
                    self._send(200, {"ok": True, "text": f"delivered to #{aid}"})
            elif path == "/api/agent/stop":
                c = self._chat(body.get("session"))
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                self._send(*stop_worker(c, body.get("id")))
            elif path == "/api/agent/rerun":
                c = self._chat(body.get("session"))
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                self._send(*rerun_worker(c, body.get("id"),
                                         restart_pending=bool(restart_state["reason"])))
            elif path == "/api/chat/cut":
                # conversation only; /rewind is the command that restores FILES
                c = self._chat(body.get("session"))
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                self._send(*cut_chat(c, body.get("turn"), str(body.get("key") or ""),
                                     restart_pending=bool(restart_state["reason"])))
            elif path == "/api/ask":
                # answer an ask_user question: {id, answer, session}
                try:
                    aid = int(body.get("id"))
                except (TypeError, ValueError):
                    self._send(400, {"ok": False, "error": "id must be an int"})
                    return
                if not str(body.get("session") or "").strip():
                    # ask/approval ids are PER-CHAT counters from 1, so a body
                    # with no session would fall through to main and let a stale
                    # or side-chat tab answer main's pending card (a wrong yes
                    # on another chat's tool call). The webview always sends it.
                    self._send(400, {"ok": False, "error": "session required"})
                    return
                c = self._chat(body.get("session"))
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                ok = c["ui"].answer_ask(aid, str(body.get("answer") or ""))
                self._send(200 if ok else 409,
                           {"ok": ok} if ok else
                           {"ok": False, "error": "question already closed"})
            elif path == "/api/approve":
                try:
                    aid = int(body.get("id"))
                except (TypeError, ValueError):
                    self._send(400, {"ok": False, "error": "id must be an int"})
                    return
                if not str(body.get("session") or "").strip():
                    # see /api/ask: ids only mean something inside one chat
                    self._send(400, {"ok": False, "error": "session required"})
                    return
                c = self._chat(body.get("session"))
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                ok = c["ui"].decide(aid, str(body.get("decision") or "no"))
                self._send(200 if ok else 409,
                           {"ok": True} if ok else
                           {"ok": False, "error": "approval already closed"})
            elif path == "/api/jobs/kill":
                # cancel a running background job (a terminal the agent left
                # running): its fn tears the process down and the registry
                # broadcasts the terminal 'job' event
                c = self._chat(body.get("session"))
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                from .jobs import kill_job
                try:
                    jid = int(body.get("id"))
                except (TypeError, ValueError):
                    self._send(400, {"ok": False, "error": "bad job id"})
                    return
                if kill_job(c["ctx"], jid):
                    self._send(200, {"ok": True, "id": jid})
                else:
                    self._send(409, {"ok": False, "error": "job is not running"})
            elif path == "/api/tool/bg":
                # "Background it": flag a FOREGROUND run_command or task already
                # running. shell.py's wait loop sees the id on its next poll and
                # hands the live process to the jobs registry; a call that
                # finished first simply never consumes the flag.
                tid = str(body.get("id") or "").strip()
                if not tid:
                    self._send(400, {"ok": False, "error": "missing tool call id"})
                    return
                c = self._chat(body.get("session"))
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                from .jobs import request_bg
                request_bg(c["ctx"], tid)
                self._send(200, {"ok": True, "id": tid})
            elif path == "/api/stop":
                # Same event Ctrl+C raises in the CLI: the loop checks it
                # between steps and provider.chat abandons a stream mid-read.
                c = self._chat(body.get("session"))
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                # Set the flag BEFORE answering, whatever busy says: a Stop that
                # lands in the window just after try_begin claimed the run (or
                # between final()'s busy=False and the next claim) used to be
                # answered "idle" and never interrupt anything. try_begin
                # clears the flag at claim time, so a set with no run behind it
                # cannot leak into the next one. per-chat: stopping one chat must
                # not stop the others.
                c["ctx"].interrupt.set()
                if not c["ui"].busy:
                    self._send(200, {"ok": True, "idle": True})
                    return
                c["ui"].info("stop requested — aborting the model call / killing the running command")
                self._send(200, {"ok": True})
            elif path == "/api/session/delete":
                # a past conversation only (the archive pool is shared by
                # every chat; the live one is never touched): no run slot
                c = self._chat(body.get("session"))
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                self._send(*delete_session(c["ctx"], body.get("name")))
            elif path == "/api/session/new":
                c = self._chat(body.get("session"))
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                # claim the run slot (like close_chat): a bare busy check
                # races /api/run — the worker could start a run on the agent
                # we are about to archive away
                if not c["ui"].try_begin():
                    self._send(409, {"ok": False, "error": "busy — stop the run first"})
                    return
                try:
                    from .agent import archive_session
                    # the Ctx carries session_name, so a side chat archives
                    # its own session-<id>.jsonl, never the main one
                    archived = archive_session(c["ctx"])
                    c["ui"].wlog_rotate(archived)   # worker log follows the archive
                    # Forget by dropping the agent: the next run builds a
                    # fresh one and finds nothing to resume (the file moved).
                    c["state"]["agent"] = None
                    _forget_run(c["ctx"])
                    c["ui"].note("new session started" +
                                 (f" — previous one archived to {archived}" if archived else ""))
                    self._send(200, {"ok": True, "archived": archived})
                except OSError as e:
                    self._send(500, {"ok": False, "error": f"could not archive: {e}"})
                finally:
                    # release the claimed slot AND hand on a steer/queued
                    # message that arrived meanwhile (bare busy=False stranded it)
                    _release_slot(c, restart_pending=bool(restart_state["reason"]))
            elif path == "/api/session/open":
                c = self._chat(body.get("session"))
                if c is None:
                    self._send(404, {"ok": False, "error": "no such chat"})
                    return
                # claim the run slot (like close_chat): a bare busy check
                # races /api/run, and open_session's file I/O widens the
                # window — the worker could run() while we hydrate() the
                # very agent it is executing on. The slot stays claimed
                # through the hydrate, released only at the very end.
                if not c["ui"].try_begin():
                    self._send(409, {"ok": False, "error": "busy — stop the run first"})
                    return
                try:
                    try:
                        from .agent import open_session
                        # archives of every chat live in the same .godgpt dir,
                        # and session_path(c["ctx"]) picks this chat's file
                        msgs, archived = open_session(c["ctx"], str(body.get("name") or ""))
                    except ValueError as e:
                        self._send(400, {"ok": False, "error": str(e)})
                        return
                    except OSError as e:
                        self._send(500, {"ok": False, "error": f"could not switch sessions: {e}"})
                        return
                    c["ui"].wlog_rotate(archived, adopt=str(body.get("name") or ""))
                    _forget_run(c["ctx"], keep_main=True)
                    a = c["state"]["agent"]
                    if a is None:
                        a = Agent(c["ctx"])    # nothing running yet: adopt the file
                        c["state"]["agent"] = a
                    a.hydrate(msgs)  # the live agent continues the reopened conversation
                    # A reopened chat is a different conversation: drop any run
                    # bookkeeping left over from a turn that never closed cleanly.
                    c["ui"].end_in_run()
                    c["ui"].note(f"session reopened: {len(msgs)} messages"
                                 + (f" — previous one archived to {archived}" if archived else ""))
                    self._send(200, {"ok": True, "messages": len(msgs), "archived": archived,
                                     "session": c["id"]})
                finally:
                    # release + hand on a steer/queued message (see session/new)
                    _release_slot(c, restart_pending=bool(restart_state["reason"]))
            elif path == "/api/config":
                # one writer at a time: two concurrent POSTs used to tear the
                # live endpoint (provider from one call, base_url from another)
                # and _persist_config's read-modify-write dropped a call's keys
                try:
                    with _CFG_LOCK:
                        scope = body.get("scope") or None
                        reset_keys = body.get("reset_keys") or []
                        if scope not in (None, "project", "user"):
                            raise ValueError("scope must be 'project' or 'user'")
                        if not isinstance(reset_keys, list):
                            raise ValueError("reset_keys must be a list of key names")
                        before = _managed_values(ctx.cfg, ctx.safety)
                        try:
                            touched = _apply_config(ctx, body)
                        except ValueError as e:
                            # a reset-only POST changes nothing live
                            if not (reset_keys and str(e) == "nothing to change"):
                                raise
                            touched = []
                        # Endpoint fields may have moved; providers are cached per
                        # endpoint and api_key isn't part of the cache key.
                        clear_provider_caches()
                        written, persist_err, info = "", "", {}
                        if body.get("persist", True):
                            try:
                                # layer-aware: scope/reset_keys pick the file and the
                                # live cfg is re-layered to the effective values
                                info = _persist_scoped(ctx, scope, before, reset_keys)
                                written = info.get("saved_to") or ""
                            except (OSError, ValueError) as e:
                                # _persist_scoped refuses with ValueError too (no
                                # layers/user file, malformed godgpt.json); the live
                                # config DID change above, so say so — not a 400
                                persist_err = (
                                    f"live settings changed ({', '.join(touched)}) but were NOT "
                                    f"saved: {e}" if touched else f"could not save config: {e}")
                            clear_provider_caches()   # re-layering may move the endpoint
                        _mnote = ""
                        if "mcp_servers" in touched:
                            # MCP servers changed: every live chat's registry
                            # gains the new tools and loses the removed ones,
                            # every open page hears about it, and the response
                            # carries the drop note (invalid entries). Read the
                            # note BEFORE _config_payload, which consumes it.
                            _mnote = mcp_refresh_note(ctx)
                            refresh_mcp_live(ctx, chats, chats_lock)
                            ui.mcp_status(mcp_status_rows(ctx))
                        out = _config_payload(ctx, ui)
                        out.update(info)
                        if "mcp_servers" in touched:
                            out["note"] = _mnote
                except (ValueError, OverflowError) as e:
                    # OverflowError: JSON Infinity/NaN passes through json.loads
                    # and dies inside int(num(...))
                    self._send(400, {"ok": False, "error": str(e)})
                    return
                if persist_err:
                    self._send(200, {"ok": True, "updated": touched, "written": "",
                                     "persist_error": persist_err, **out})
                    return
                out["updated"] = touched
                out["written"] = written
                self._send(200, out)
            elif path == "/api/profiles":
                # named settings (profiles.py): save the page under a name, set
                # this project up from one, delete one. Answers like /api/config.
                from . import profiles
                act, name = str(body.get("action") or ""), str(body.get("name") or "")
                try:
                    with _CFG_LOCK:
                        info = {}
                        if act == "save":
                            vals = body.get("values")
                            name = profiles.save(ctx, name, vals if isinstance(vals, dict) else None)
                        elif act == "use":
                            info = profiles.use(ctx, name)
                        elif act == "delete":
                            profiles.delete(ctx, name)
                        else:
                            raise ValueError("action must be save, use or delete")
                        out = _config_payload(ctx, ui)
                        out.update(info, name=name)
                        clear_provider_caches()   # side chats too, and chats using this profile
                except (ValueError, TypeError, OverflowError) as e:
                    self._send(400, {"ok": False, "error": str(e)})
                    return
                except OSError as e:
                    self._send(500, {"ok": False, "error": f"could not save: {e}"})
                    return
                self._send(200, out)
            elif path == "/api/models":
                # like GET /api/models, but the key is chosen by _models_key:
                # body key > preset env key (same origin) > configured key
                # (configured origin only)
                from .serve_cmds import _models_key
                if str(body.get("profile") or "").strip():
                    self._profile_models(body["profile"])
                    return
                base = str(body.get("base_url") or "").strip()
                key = _models_key(body, ctx.cfg.endpoint)
                self._send(200, _list_models(str(body.get("provider") or "openai"), base, key,
                                             cfg=ctx.cfg))
            elif path == "/api/providers/profiles":
                from .serve_cmds import _create_preset_profiles
                try:
                    with _CFG_LOCK:
                        out = _create_preset_profiles(body.get("items"))
                except (ValueError, TypeError) as e:
                    self._send(400, {"ok": False, "error": str(e)})
                    return
                except OSError as e:
                    self._send(500, {"ok": False, "error": f"could not save: {e}"})
                    return
                self._send(200, out)
            elif path == "/api/providers/custom":
                from . import providers
                try:
                    with _CFG_LOCK:
                        saved = providers.save_user(body.get("preset"))
                except (ValueError, TypeError) as e:
                    self._send(400, {"ok": False, "error": str(e)})
                    return
                except OSError as e:
                    self._send(500, {"ok": False, "error": f"could not save: {e}"})
                    return
                self._send(200, {"ok": True, "preset": providers.public(saved)})
            elif path == "/api/rag":
                # The RAG editor: sources live in rag.db, so edits never rewrite
                # the user's godgpt.json. Same actions as the CLI /rag command.
                action = str(body.get("action") or "status")
                try:
                    from .rag import get_rag
                    rag = get_rag(ctx)
                    if action == "rebuild":
                        self._send(200, {"ok": True, "result": rag.rebuild(),
                                         "status": rag.status()})
                    elif action == "add":
                        self._send(200, {"ok": True,
                                         "result": str(rag.add_source(
                                             str(body.get("path") or ""),
                                             str(body.get("glob") or ""))),
                                         "status": rag.status()})
                    elif action == "remove":
                        self._send(200, {"ok": True,
                                         "result": str(rag.remove_source(
                                             str(body.get("path") or ""))),
                                         "status": rag.status()})
                    elif action == "search":
                        self._send(200, {"ok": True,
                                         "hits": rag.search(str(body.get("query") or ""),
                                                            k=int(body.get("k") or 6))})
                    elif action == "embed_models":
                        from . import embeddings
                        self._send(200, embeddings.models(ctx.cfg, str(body.get("base_url") or "")))
                    elif action == "embed":     # choose the embedding model ('' = off)
                        from . import embeddings
                        self._send(200, {"ok": True,
                                         "result": embeddings.choose(
                                             ctx, body.get("model"), body.get("base_url"),
                                             body.get("api_key")),
                                         "status": rag.status()})
                    elif action == "embed_download":    # fetch it in the background, then use it
                        from . import embeddings
                        self._send(200, {"ok": True,
                                         "result": embeddings.download(
                                             ctx, body.get("model"), body.get("base_url"),
                                             body.get("api_key")),
                                         "status": rag.status()})
                    else:
                        self._send(400, {"ok": False, "error": f"unknown action: {action}"})
                except Exception as e:
                    self._send(200, {"ok": False, "error": f"{type(e).__name__}: {e}"})
            elif path == "/api/memory":
                # Memory editor: add / remove / search the project memory the
                # agent learns from. Same store the remember/recall tools use.
                action = str(body.get("action") or "list")
                try:
                    from .memory import get_memory
                    mem = get_memory(ctx)
                    if action == "add":
                        ent = mem.add(str(body.get("text") or ""),
                                      str(body.get("kind") or "fact"),
                                      body.get("tags") or [])
                        self._send(200, {"ok": True, "entry": ent,
                                         "entries": mem.all()})
                    elif action == "remove":
                        ok = mem.remove(body.get("id"))
                        self._send(200, {"ok": ok, "entries": mem.all()})
                    elif action == "search":
                        self._send(200, {"ok": True,
                                         "hits": mem.search(
                                             str(body.get("query") or ""),
                                             k=int(body.get("k") or 20))})
                    else:  # list
                        self._send(200, {"ok": True, "entries": mem.all(),
                                         "inject": mem.inject_block()})
                except Exception as e:
                    self._send(200, {"ok": False,
                                     "error": f"{type(e).__name__}: {e}"})
            else:
                self._send(404, {"ok": False, "error": f"no such path: {path}"})

    def _start_folder(root: str, fwd: dict) -> tuple:
        """Phone hub: start `godgpt --serve` in `root` on a free port of the
        extension's window (a VS Code window opening that folder later finds
        it), then attach once it answers for that root. -> (status, body)."""
        p = spawned.get(root)
        if p is not None and p.poll() is None:
            return 202, {"ok": True, "root": root, "mode": "starting"}   # already on its way
        free = free_serve_port()
        if not free:
            return 409, {"ok": False, "error": "no free port in 8712-8719: close a GodGPT window"}
        try:
            spawned[root] = proc = spawn_folder_server(root, free)
        except OSError as e:
            return 500, {"ok": False, "error": f"could not start GodGPT there: {e}"}

        def _wait():
            for _ in range(90):
                if proc.poll() is not None:
                    return   # it died: ~/.godgpt/phone-servers.log says why
                for r in local_servers(ports=(free,)):
                    if os.path.normcase(r["root"]) == os.path.normcase(root):
                        fwd.update(port=free, root=r["root"], gen=fwd["gen"] + 1)
                        return
                time.sleep(0.5)
        threading.Thread(target=_wait, daemon=True, name="godgpt-folder-start").start()
        return 202, {"ok": True, "root": root, "mode": "starting", "port": free}

    class _HubServer(ThreadingHTTPServer):
        # SO_REUSEADDR on Windows lets a second process bind a port that is in
        # use: two windows would both "own" 8720. Exclusive bind instead.
        allow_reuse_address = False

        def server_bind(self):
            import socket as _so
            if hasattr(_so, "SO_EXCLUSIVEADDRUSE"):
                self.socket.setsockopt(_so.SOL_SOCKET, _so.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    hub = {"srv": None}
    hub_stop = threading.Event()

    def _hub_loop():
        # try now, then every 15s: the window hosting it may close later
        while not hub_stop.is_set():
            if hub["srv"] is None:
                try:
                    hs = _HubServer(("127.0.0.1", hub_port), H)
                except OSError:
                    hs = None   # another window hosts it (or something else owns the port)
                if hs is not None:
                    hs.daemon_threads = True
                    hs.phone_facing = True
                    hs.spawns = True
                    hub["srv"] = hs
                    allow_origin_port(hub_port)
                    threading.Thread(target=hs.serve_forever, daemon=True,
                                     name="godgpt-phone-hub").start()
                    print(f"phone page: hosted by this server on http://127.0.0.1:{hub_port}/m "
                          "(godgpt --phone-link prints the link for the phone)", flush=True)
            hub_stop.wait(15)

    srv = ThreadingHTTPServer((host, port), H)
    srv.daemon_threads = True  # SSE connections must not hold the process open
    srv.phone_facing = not hub_port   # with a hub, only the hub follows the phone
    # HTTPS with a self-signed cert (cli --phone-https / cfg.phone_https): a
    # phone on http://<lan-ip> is not a secure context, so Chrome refuses the
    # microphone there. The loopback hub stays plain http (localhost IS secure).
    tls_scheme = "http"
    if use_tls and not local_only:
        tls_ctx = phone_ssl_context(lan_hosts(host))
        if tls_ctx is not None:
            srv.socket = tls_ctx.wrap_socket(srv.socket, server_side=True)
            tls_scheme = "https"
        else:
            print("phone https: TLS unavailable (install the cryptography package?); "
                  "serving plain http", flush=True)
    elif use_tls:
        # The extension's own loopback server: the webview talks plain http
        # here and localhost is a secure context anyway — TLS would only
        # break it (cfg phone_https=true is safe because of this guard).
        print("phone https: skipped on the loopback bind (localhost is already "
              "a secure context; a phone cannot reach it anyway)", flush=True)
    if hub_port:
        threading.Thread(target=_hub_loop, daemon=True, name="godgpt-phone-hub-bind").start()
    set_serve_port(srv.server_address[1])   # origin allowlist: pin the exact bound port
    ui.info(f"serving on {tls_scheme}://{host}:{port} (Ctrl+C to stop)")
    if public_url and remote_tok:
        print("phone chat: open this link on your phone (it holds the access token, "
              "keep it private):", flush=True)
        print(f"  {public_url}/m?t={remote_tok}", flush=True)
    elif not local_only:
        # the console only (ui.info would broadcast the token to every page)
        if remote_tok:
            links = remote_urls(host, srv.server_address[1], remote_tok, tls_scheme)
            print("phone chat: open this link on your phone (it holds the access token, "
                  "keep it private):", flush=True)
            for u in links or [f"{tls_scheme}://<this-pc>:{srv.server_address[1]}/m?t={remote_tok}"]:
                print("  " + u, flush=True)
            if tls_scheme == "https":
                print("  (self-signed certificate: the browser warns once - tap "
                      "Advanced -> continue; the microphone needs https)", flush=True)
        else:
            print("remote access: no token could be saved under ~/.godgpt — every "
                  "request from another machine will be refused", flush=True)
    pair_lan = {"srv": None, "beacon": None, "closed": False}
    pair_lan_lock = threading.Lock()   # start (maybe on the install thread) vs shutdown

    def _pair_off(why, installing=False):
        # also in GET /api/pair/pending, so VS Code can say why no phone finds this PC
        pair_store.off, pair_store.installing = why, installing
        print(f"phone pairing: OFF - {why}", flush=True)

    def _pair_host() -> str:
        """Root of another GodGPT on this PC whose pairing is on, or ''."""
        import urllib.request as _ur
        for r in local_servers(skip_port=srv.server_address[1]):
            try:
                with _ur.urlopen(f"http://127.0.0.1:{r['port']}/api/pair/pending", timeout=2) as a:
                    if not json.loads(a.read() or b"{}").get("off"):
                        return r["root"]
            except (OSError, ValueError):   # 404: pairing is off there
                continue
        return ""

    def _pair_wait(why):
        """The port is taken. By another GodGPT window: fine, it serves the
        phones for all folders. Retry, because that window may close."""
        last = None
        while True:
            holder = _pair_host()
            if holder != last:
                last = holder
                if holder:
                    pair_store.off, pair_store.installing = "", False
                    print(f"phone pairing: served by the GodGPT for {holder}", flush=True)
                else:
                    _pair_off(why)
            if hub_stop.wait(15):
                return
            why = _start_pair_lan()
            if not why:
                return

    def _pair_up():
        why = _start_pair_lan()
        if why:
            threading.Thread(target=_pair_wait, args=(why,), daemon=True,
                             name="godgpt-pair-wait").start()

    def _start_pair_lan() -> str:
        """'' = done (up, stopped or reported), else why the port is not ours."""
        # v1.1: phones talk to a SECOND listener on 0.0.0.0:<pair_port>, always
        # TLS with the self-signed phone cert (made if missing). The main bind
        # stays what it is, so the extension's plain-http loopback keeps working
        # even with phone_https on. Its requests are never trusted as this PC.
        if pair_port is None:
            pport = int(getattr(ctx.cfg, "phone_pair_port", 8723) or 8723)
        else:
            pport = int(pair_port)
        with pair_lan_lock:
            if pair_lan["closed"]:
                return ""   # the server stopped meanwhile
            # no hosts: the phone pins the fingerprint, so the cert is not renewed
            # just because this PC got another LAN address
            lan_ctx = phone_ssl_context(())
            lan_fp = _pairing.cert_fingerprint() if lan_ctx is not None else ""
            if lan_ctx is None or not lan_fp:
                _pair_off("TLS unavailable for the pairing listener (no certificate could be "
                          "made under ~/.godgpt/phone_tls)")
                return ""
            try:
                lan_srv = _HubServer(("0.0.0.0", pport), H)
            except OSError as e:
                return f"port TCP {pport} unavailable ({e}); set phone_pair_port or --pair-port"
            lan_srv.daemon_threads = True
            lan_srv.phone_facing = True    # follows its own folder (lan_attach)
            lan_srv.spawns = True          # a folder not open: start a server, never restart this one
            lan_srv.pair_lan = True
            lan_srv.handle_error = lambda *_a: None   # TLS junk from LAN scanners: no tracebacks
            # handshake in the request thread, so a silent client cannot stall accept()
            lan_srv.socket = lan_ctx.wrap_socket(lan_srv.socket, server_side=True,
                                                 do_handshake_on_connect=False)
            pair_store.fp = lan_fp
            pair_store.off, pair_store.installing = "", False
            threading.Thread(target=lan_srv.serve_forever, daemon=True,
                             name="godgpt-pair-lan").start()
            beacon = _discovery.Beacon(_discovery.beacon_payload(
                lan_srv.server_address[1], "https", lan_fp))
            beacon.start()   # a taken UDP port is logged, never fatal
            pair_lan["srv"], pair_lan["beacon"] = lan_srv, beacon
            print(f"phone pairing: ON - phones on this network can find this PC (UDP {beacon.port}) "
                  f"and pair over https on TCP {lan_srv.server_address[1]} (cert sha256 "
                  f"{lan_fp[:16]}...); each request prints a 6-digit code here to compare",
                  flush=True)
            return ""

    def _install_then_pair():
        import sys
        from . import optdeps
        try:
            err = optdeps.install("cryptography>=42", "cryptography.x509")
            if err:
                _pair_off(f"could not install the cryptography package ({err}). Install it for "
                          f"{sys.executable} and restart the server")
                return
            _pair_up()
        except Exception as e:   # a daemon thread: report it, or pairing dies silently
            _pair_off(f"{type(e).__name__}: {e}")

    if pair_on:
        from . import optdeps as _optdeps
        if _optdeps.importable("cryptography.x509"):
            _pair_up()
        else:
            # turning pairing on is the opt-in; in the background, because
            # /health must answer while pip downloads
            _pair_off("installing the cryptography package (first time only)", installing=True)
            threading.Thread(target=_install_then_pair, daemon=True,
                             name="godgpt-pair-install").start()
    # dev mode: restart onto new code automatically when godgpt/*.py changes
    # (cfg auto_restart; the full preflight/idle/resume safety machinery applies)
    if getattr(ctx.cfg, "auto_restart", False):
        threading.Thread(target=_code_watcher, args=(ctx, request_restart),
                         daemon=True).start()
        ui.info("auto-restart is ON: edits under godgpt/*.py restart the server when idle")
    # A folder server the phone hub started (no window owns it): stop once
    # nobody uses it, sooner when the hub's server is gone (serve_cmds).
    _ppid = os.environ.get("GODGPT_PHONE_PARENT", "")
    if _ppid.isdigit():
        from .serve_cmds import start_idle_exit

        def _idle_activity():
            with chats_lock:
                uis = [ui] + [c["ui"] for c in chats.values() if c.get("ui") is not None]
            busy = any(getattr(u, "busy", False) or getattr(u, "unattended_active", False)
                       for u in uis)
            clients = sum(len(getattr(u, "_clients", ()) or ()) for u in set(uis))
            return time.time() - last_hit["t"], busy, clients

        def _idle_exit(why):
            print(f"phone folder server: stopping ({why})", flush=True)
            try:
                from . import mcp as _mcp
                _mcp.shutdown_all()
            except Exception:
                pass
            os._exit(0)

        start_idle_exit(_idle_activity, _idle_exit, int(_ppid))
    try:
        # A restart that paused an unattended run: pick it up on the new code.
        resumed: set = set()
        resume = rs.take_resume(ctx.root, keep=True)
        if resume and not ui.try_begin():
            # slot already taken (a manual run raced us): don't swallow the
            # budget take_resume just consumed — put it back for the next start
            rs.save_resume(ctx.root, resume)
        elif resume:
            resumed.add("main")
            chats["main"]["carry"] = ("resume", "main", resume.get("at"))   # cleared when the carried run ends
            from . import prompt as _prompt
            text = (f"(system) The server restarted onto the new code ({resume.get('reason') or 'restart'}). "
                    "Check that your change works, then continue. " + _prompt.UNATTENDED_RESUME)
            run_q.put((text, None, {"unattended": True, "max_turns": resume.get("max_turns") or 0,
                                    "max_minutes": resume.get("max_minutes") or 60}))
        # side chats: resume their own paused autopilots; orphaned files (the
        # chat was closed meanwhile) are dropped instead of replayed forever
        for rcid, rc in [(k, v) for k, v in list(chats.items()) if k != "main"]:
            r = rs.take_resume(ctx.root, cid=rcid, keep=True)
            if r and not rc["ui"].try_begin():
                rs.save_resume(ctx.root, r, cid=rcid)   # same reason as main
            elif r:
                resumed.add(rcid)
                rc["carry"] = ("resume", rcid, r.get("at"))
                from . import prompt as _prompt
                rtext = (f"(system) The server restarted onto the new code "
                         f"({r.get('reason') or 'restart'}). Check that your change works, "
                         "then continue. " + _prompt.UNATTENDED_RESUME)
                rc["run_q"].put((rtext, None, {"unattended": True,
                                               "max_turns": r.get("max_turns") or 0,
                                               "max_minutes": r.get("max_minutes") or 60}))
        # Chats whose AGENT asked for this restart continue on the new code
        # even when the run was attended — attended runs write no resume file,
        # so without this marker the restart silently ended the work the agent
        # had just promised to carry over.
        for ccid, cc in list(chats.items()):
            if ccid in resumed:
                continue   # the unattended resume already continues this chat
            m = rs.take_continue(ctx.root, cid=ccid, keep=True)
            if not m:
                continue
            if not cc["ui"].try_begin():
                rs.save_continue(ctx.root, m, cid=ccid)   # slot busy: retry next start
                continue
            cc["carry"] = ("continue", ccid, m.get("at"))
            cc["ui"].note("continuing after the restart this chat requested")
            cc["run_q"].put((f"(system) The server restarted onto the new code "
                             f"({m.get('reason') or 'restart'}), as this chat requested. "
                             "Your previous turn ended when the restart fired. Check that "
                             "the change works, then continue where you left off.", None, {}))
        try:
            from pathlib import Path as _RP
            for pat, pre in ((".godgpt/resume-p*.json", 7), (".godgpt/continue-p*.json", 9),
                             (".godgpt/inbox-p*.json", 6),
                             (".godgpt/pending-run-p*.json", 12)):
                for orphan in _RP(ctx.root).glob(pat):
                    if orphan.name[pre:-5] not in chats:
                        orphan.unlink(missing_ok=True)
        except OSError:
            pass
        # A claimed-but-never-run image-only message (empty text + media: the
        # text inbox cannot carry attachments, run_q died with os._exit):
        # replay it into the queue it was heading for. Claim the slot first —
        # a run must never sit in run_q with busy=False; if the slot is taken
        # (a restore raced us), put the file back for the next start.
        for pcid, pc in list(chats.items()):
            try:
                pr = rs.take_pending_run(ctx.root, cid=pcid)
            except Exception:
                continue
            if not pr:
                continue
            pit = pr.get("item")
            if (not isinstance(pit, list) or len(pit) < 3
                    or not (pit[0] or pit[1]) or not isinstance(pit[1], list)):
                continue                 # malformed marker: consumed, skip
            if not pc["ui"].try_begin():
                try:
                    rs.save_pending_run(ctx.root, pr, cid=pcid)
                except OSError:
                    pass
                continue
            pc["ui"].info("image-only message restored across the restart")
            pc["run_q"].put((pit[0] or "", pit[1], pit[2] if isinstance(pit[2], dict) else {}))
        # Messages the user queued mid-run before the old process exited
        # ("don't restart!"): replay them — idle chats get a follow-up run,
        # busy ones keep them parked for that run's between-turns drain.
        try:
            _restore_inboxes(ctx.root, chats)
        except Exception:
            pass
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            from . import winspeech
            winspeech.shutdown()   # the mic never outlives the server
        except Exception:
            pass
        srv.server_close()
        hub_stop.set()
        with pair_lan_lock:
            pair_lan["closed"] = True
        if pair_lan["beacon"] is not None:
            pair_lan["beacon"].stop()
        if pair_lan["srv"] is not None:
            try:
                pair_lan["srv"].shutdown()
                pair_lan["srv"].server_close()
            except Exception:
                pass
        if hub["srv"] is not None:
            try:
                hub["srv"].shutdown()
                hub["srv"].server_close()
            except Exception:
                pass
    if switch_state["root"]:
        # hand the CLI the next folder: retire this server's chat workers and
        # its MCP servers (the next server starts its own for the new root)
        with chats_lock:
            every = list(chats.values())
        for c in every:
            try:
                c["run_q"].put(None)
            except Exception:
                pass
        try:
            from . import mcp as _mcp
            _mcp.shutdown_all()
        except Exception:
            pass
        return {"switch_root": switch_state["root"]}
    return None
