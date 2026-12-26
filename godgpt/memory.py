"""Persistent project memory + the self-review reflector (auto-improvement).

Two ideas, one file:

1. Memory — a small JSON store at <root>/.godgpt/memory.json. The agent writes
   lessons ("the test suite needs X", "user prefers Y") with the remember tool
   and reads them back two ways: explicitly with recall, and automatically —
   the top entries are injected into the main system prompt every run, so the
   agent starts each session smarter than the last.

2. Reflector — after a run that struggled (tool failures, step limit, crash),
   a background agent with a cheap model reads the tail of the transcript and
   writes at most two durable lessons via remember. The next session inherits
   them. It never blocks the user: one daemon thread, tiny step budget, and a
   global lock so only one reflection runs at a time.

Thread-safe: every store instance is guarded by a lock and writes atomically
(tmp + replace). One store per project root, shared by the whole agent tree.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import time
from pathlib import Path

_MAX_ENTRIES = 200          # hard cap; oldest low-value entries are dropped
_INJECT_CHARS = 1400        # budget for the block injected into the system prompt
_reflect_lock = threading.Lock()   # one reflection at a time, process-wide
_stores: dict[str, "Memory"] = {}
_stores_lock = threading.Lock()

KINDS = ("lesson", "fact", "pref", "skill")
_MD_KINDS = ("lesson", "skill", "pref", "fact")   # order used in memory.md

_rag_sync_lock = threading.Lock()
_RAG_SYNC_GAP = 5.0                 # seconds between two syncs of one project
_rag_syncs: dict[str, dict] = {}    # root -> {running, dirty, last, ctx}

_HITS_SAVE_AT = [0.0]        # last time search() persisted hit counters


def _slug_kind(k) -> str:
    k = str(k or "").strip().lower()
    return k if k in KINDS else "lesson"


def render_markdown(entries) -> str:
    """memory.json entries -> memory.md text. The markdown twin exists so the
    RAG index can search memories with BM25/embeddings instead of them only
    living in the small always-injected block."""
    ents = [e for e in (entries or [])
            if isinstance(e, dict) and str(e.get("text", "")).strip()]
    lines = ["# Project memory (auto-generated from memory.json — edit "
             "memory.json or use the remember tool, not this file)"]
    for kind in _MD_KINDS:
        group = [e for e in ents if _slug_kind(e.get("kind")) == kind]
        if not group:
            continue
        lines.append("")
        lines.append(f"## {kind}s")
        for e in sorted(group, key=lambda e: (float(e.get("created") or 0),
                                              int(e.get("id") or 0))):  # newest last
            row = f"- [#{e.get('id')}] {' '.join(str(e.get('text')).split())}"
            tags = [str(t) for t in (e.get("tags") or []) if str(t).strip()]
            if tags:
                row += f" _(tags: {', '.join(tags)})_"
            lines.append(row)
    return "\n".join(lines) + "\n"


def schedule_rag_sync(ctx) -> bool:
    """Debounced background RAG rebuild so fresh memories become searchable
    knowledge. One worker thread per project: a memory saved while it runs (or
    inside the gap) marks the project dirty and the same thread syncs again, so
    the LAST memory of a burst is always indexed. Never raises; returns True
    only if a sync thread was started."""
    try:
        root = Path(ctx.root)
        # Only touch RAG when it is actually live in this process (or was used
        # before): a plain remember must not create rag.db — an open sqlite
        # handle would lock temp dirs on Windows and surprise RAG-less runs.
        if not _rag_live(ctx):
            return False
        with _rag_sync_lock:
            st = _rag_syncs.setdefault(str(root), {"running": False, "last": 0.0})
            st["dirty"], st["ctx"] = True, ctx
            if st["running"]:
                return False
            st["running"] = True
        try:
            threading.Thread(target=_rag_sync_loop, args=(st,), daemon=True,
                             name="godgpt-mem-rag").start()
        except Exception:
            st["running"] = False
            return False
        return True
    except Exception:
        return False


def _rag_live(ctx) -> bool:
    return getattr(ctx, "_rag", None) is not None or \
        (Path(ctx.root) / ".godgpt" / "rag.db").is_file()


def _rag_sync_loop(st: dict) -> None:
    while True:
        wait = st["last"] + _RAG_SYNC_GAP - time.monotonic() if st["last"] else 0.0
        if wait > 0:
            time.sleep(wait)
        with _rag_sync_lock:
            if not st["dirty"]:
                st["running"] = False
                st["ctx"] = None            # don't keep a closed chat alive
                return
            st["dirty"] = False             # before the sync reads memory.md
            ctx = st["ctx"]
        st["last"] = time.monotonic()
        try:
            if not Path(ctx.root).is_dir() or not _rag_live(ctx):
                continue
            from .rag import get_rag
            rag = get_rag(ctx)
            srcs = [s["path"] for s in rag.sources()]
            if ".godgpt/memory.md" not in srcs and \
                    rag._get_setting("memory_source", "") != "off" and \
                    rag.md_source_alive():
                rag.add_source(".godgpt/memory.md")   # registers + rebuilds
            else:
                rag.rebuild()
        except Exception:
            pass
        with _rag_sync_lock:                # nothing new: leave without the gap
            if not st["dirty"]:
                st["running"] = False
                st["ctx"] = None
                return


class MemorySaveError(OSError, ValueError):
    # memory.json could not be written. Also a ValueError (io.UnsupportedOperation
    # does the same) so callers that turn ValueError into 'ERROR: ...' surface it.
    pass


class Memory:
    """JSON-backed list of {id, kind, text, tags, created, hits} for one root."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.md_path = self.path.parent / "memory.md"
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self._lock = threading.Lock()
        self._file_held = False         # this thread is inside _file_lock()
        self._entries: list[dict] = []
        self._next = 1
        self._synced: set = set()       # keys on disk when we last looked
        self._stamp = None              # (mtime, size) of memory.json then
        self._load()

    # -- persistence ---------------------------------------------------------
    def _load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for e in data.get("entries") or []:
                    if isinstance(e, dict) and str(e.get("text", "")).strip():
                        self._entries.append(self._norm(e))
                self._next = int(data.get("next", len(self._entries) + 1))
        except (OSError, ValueError):
            self._entries = []
        # entries that shipped without an id all got _next from _norm — give
        # duplicates fresh ids so remove()/recall can address each one
        seen: set = set()
        for e in self._entries:
            if e["id"] in seen or not e["id"]:
                e["id"] = self._next
                self._next += 1
            seen.add(e["id"])
        self._synced = {self._key(e) for e in self._entries}
        self._stamp = self._stat()
        if self._entries:
            self._next = max(self._next, max(e["id"] for e in self._entries) + 1)
            try:
                # upgrade path: stores created before the md twin get one now,
                # so existing memories become RAG-searchable without a new write
                if not self.md_path.exists():
                    self._write_md()
            except Exception:
                pass

    @staticmethod
    def _key(e: dict) -> tuple:
        return str(e["text"]).lower(), e["id"]

    def _stat(self):
        try:
            st = self.path.stat()
            return st.st_mtime_ns, st.st_size
        except OSError:
            return None

    def _disk_entries(self):
        """{(text_lower, id): entry} currently on disk, None when unreadable."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        out: dict = {}
        for e in data.get("entries") or []:
            if isinstance(e, dict) and str(e.get("text", "")).strip():
                ee = self._norm(e)
                out[self._key(ee)] = ee
        self._next = max(self._next, int(data.get("next") or 0))
        return out

    def _merge_disk(self) -> None:
        """Fold in what other processes did to memory.json: their new entries
        appear, and an entry we once saw on disk that is gone now was deleted
        there, so our cached copy goes too (it used to be written back). Call
        with self._lock held. An unreadable file changes nothing."""
        stamp = self._stat()            # before the read: a later write re-reads
        disk = self._disk_entries()
        if disk is None:
            return
        mine = {self._key(e): e for e in self._entries
                if self._key(e) in disk or self._key(e) not in self._synced}
        for k, e in disk.items():
            mine.setdefault(k, e)
        self._entries = sorted(mine.values(), key=lambda e: (e["id"], e["created"]))
        self._synced = set(disk)
        self._stamp = stamp

    def _refresh(self) -> None:
        """Readers: pick up another process's changes (one stat when none)."""
        if self._stat() != self._stamp:
            self._merge_disk()

    def _save(self, merge=True, strict=False) -> bool:
        # Returns True once memory.json is written. A failure lands in
        # self.save_error; strict=True raises it as MemorySaveError so add()
        # cannot report "remembered" for an entry that never reached disk.
        # cross-process guard for read->merge->replace (add/remove/prune hold it already)
        with self._file_lock():
            return self._save_locked(merge, strict)

    def _save_locked(self, merge, strict) -> bool:
        tmp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Merge with what is on disk FIRST: the CLI and the serve process
            # each cache their own snapshot, and a blind rewrite used to drop
            # the other process's entries (last writer won). add/remove/prune
            # merged already, under the same file lock: merge=False.
            if merge:
                self._merge_disk()
            entries = sorted(self._entries, key=lambda e: (e["id"], e["created"]))
            # dedupe: two processes caching _next can both assign the same id;
            # reassign duplicates from the recomputed _next (inside the lock,
            # so the fix itself cannot race)
            seen_ids: set = set()
            for e in entries:
                if e["id"] in seen_ids:
                    e["id"] = self._next
                    self._next += 1
                seen_ids.add(e["id"])
            entries.sort(key=lambda e: (e["id"], e["created"]))
            self._next = max([self._next] + [e["id"] + 1 for e in entries])
            # unique tmp name: two processes replacing the same shared tmp file
            # could interleave and persist a torn JSON (which _load then read
            # as EMPTY — a silent total memory wipe on the next add)
            tmp = self.path.with_suffix(f".json.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps({"next": self._next, "entries": entries},
                                      ensure_ascii=False, indent=1), encoding="utf-8")
            # Windows: AV/indexer can hold memory.json for a moment and
            # os.replace raises PermissionError — retry briefly (_write_md idiom)
            err = None
            for _try in range(3):
                try:
                    os.replace(tmp, self.path)
                    err = None
                    break
                except OSError as e:
                    err = e
                    time.sleep(0.05)
            if err is not None:
                # persistent lock: keep a .bak of the previous file, then surface
                try:
                    if self.path.is_file():
                        import shutil
                        shutil.copy2(self.path, self.path.with_suffix(".json.bak"))
                except OSError:
                    pass
                raise err
            tmp = None
            self._entries = entries
            self._synced = {self._key(e) for e in entries}
            self._stamp = self._stat()
            self.save_error = ""
            return True
        except OSError as e:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)     # don't litter on a failed save
                except OSError:
                    pass
            self.save_error = f"memory not saved to {self.path}: {e.strerror or e}"
            if strict:
                raise MemorySaveError(self.save_error) from e
            return False    # memory is a bonus: hits/prune on a read-only disk must not break a run

    @contextlib.contextmanager
    def _file_lock(self):
        """Hold memory.json.lock. add/remove/prune take it BEFORE they read the
        disk: what another process adds between their read and their save would
        otherwise be wiped by the merge=False rewrite. Call with self._lock
        held; nests (the save inside a held lock does not lock again)."""
        if self._file_held:
            yield
            return
        locked = self._acquire_lock()
        self._file_held = True
        try:
            yield
        finally:
            self._file_held = False
            if locked:
                for _try in range(5):       # AV/indexer may hold it for a moment
                    try:
                        os.unlink(self.lock_path)
                        break
                    except FileNotFoundError:
                        break
                    except OSError:
                        time.sleep(0.02)

    def _acquire_lock(self) -> bool:
        """Cross-process guard around the read-disk -> merge -> replace
        window: create memory.json.lock exclusively, retry ~50x100ms, steal a
        lock older than 10 s (a crashed holder). Returns False if the lock
        could not be taken — _save then proceeds unguarded (old behaviour)
        rather than hard-failing, so memory never blocks a run."""
        deadline = time.time() + 5.0
        denied = 0
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False
        while time.time() < deadline:
            try:
                fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(self.lock_path) > 10.0:
                        os.unlink(self.lock_path)   # stale lock: steal it
                        continue
                except OSError:
                    continue
                time.sleep(0.1)
                continue
            except PermissionError:
                # Windows answers this for a lock that is just being deleted by
                # its holder; only a lasting refusal is a read-only folder
                denied += 1
                if denied > 20:
                    return False
                time.sleep(0.02)
                continue
            except OSError:
                return False    # odd filesystem etc: proceed unguarded
            else:
                try:
                    os.write(fd, str(os.getpid()).encode())
                finally:
                    os.close(fd)
                return True
        return False

    def _write_md(self):
        """Refresh the RAG-indexable markdown twin (memory.md). Best effort.
        Call with self._lock held (add/remove already hold it)."""
        try:
            text = render_markdown(self._entries)
            self.md_path.parent.mkdir(parents=True, exist_ok=True)
            # unique tmp name (same idiom as _save): the CLI and the serve
            # process both call add() -> _write_md on the same root, and
            # interleaved writes into one shared .md.tmp could os.replace a
            # torn memory.md into place — which then gets RAG-indexed
            tmp = self.md_path.with_suffix(
                f".md.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(text, encoding="utf-8")
            # Windows: the background RAG rebuild thread may hold memory.md
            # open for a moment — retry briefly (rag.py's rotation idiom)
            for _try in range(3):
                try:
                    os.replace(tmp, self.md_path)
                    break
                except OSError:
                    time.sleep(0.05)
            else:
                tmp.unlink(missing_ok=True)   # don't litter on a persistent lock
        except OSError:
            pass

    def _norm(self, e: dict) -> dict:
        return {"id": int(e.get("id") or 0) or self._next,
                "kind": _slug_kind(e.get("kind")),
                "text": " ".join(str(e.get("text", "")).split())[:600],
                "tags": [str(t)[:32] for t in (e.get("tags") or [])][:6],
                "created": float(e.get("created") or time.time()),
                "hits": int(e.get("hits") or 0)}

    # -- operations ----------------------------------------------------------
    def add(self, text: str, kind: str = "lesson", tags=None) -> dict:
        text = " ".join(str(text or "").split())
        if not text:
            raise ValueError("text is empty")
        with self._lock, self._file_lock():
            self._merge_disk()
            # near-duplicate: refresh instead of growing the file
            low = text.lower()
            for e in self._entries:
                if e["text"].lower() == low:
                    e["kind"], e["tags"] = _slug_kind(kind), [str(t)[:32] for t in (tags or [])][:6]
                    self._save(merge=False, strict=True)
                    self._write_md()
                    return e
            ent = self._norm({"text": text, "kind": kind, "tags": tags or [],
                              "created": time.time()})
            ent["id"] = self._next
            self._next += 1
            self._entries.append(ent)
            if len(self._entries) > _MAX_ENTRIES:
                # drop the oldest, least-used entry
                self._entries.sort(key=lambda e: (e["hits"], e["created"]))
                self._entries.pop(0)
                self._entries.sort(key=lambda e: e["id"])
            try:
                self._save(merge=False, strict=True)
            except MemorySaveError:
                # never reached disk: don't keep serving (or report) the lost entry
                self._entries = [x for x in self._entries if x is not ent]
                raise
            self._write_md()
            return ent

    def prune(self, cap: int = _MAX_ENTRIES, grace_days: float = 3.0) -> dict:
        """Auto-prune: drop near-duplicates and low-value stale entries so the
        store (and its RAG twin) cannot grow without bound.

        Operates on the MERGED view (memory + disk) and saves with merge=False,
        otherwise _save's cross-process merge would silently resurrect every
        entry it just dropped. Entries younger than grace_days are never
        touched, and anything with hits > 0 needs to be strictly worse than the
        field median to go. Returns {"removed": n, "deduped": n}."""
        cutoff = time.time() - grace_days * 86400
        if not self.path.parent.is_dir():
            return {"removed": 0, "deduped": 0}     # nothing stored: create nothing
        with self._lock, self._file_lock():
            self._merge_disk()
            before = len(self._entries)
            # 1) near-duplicates: same text (case/space-insensitive) — keep the
            #    copy with the most hits, tie-break newest
            best: dict[str, dict] = {}
            for e in self._entries:
                key = " ".join(str(e["text"]).lower().split())
                cur = best.get(key)
                if cur is None or (e["hits"], e["created"]) > (cur["hits"], cur["created"]):
                    best[key] = e
            deduped = before - len(best)
            ents = list(best.values())
            # 2) value-based eviction down to the cap
            if len(ents) > cap:
                used = sorted(e["hits"] for e in ents)
                median = used[len(used) // 2]
                def score(e):
                    return (e["hits"], e["created"])
                stale = [e for e in ents if e["created"] < cutoff]
                # never evict the better-than-median half while worse exist
                keep_hot = {id(e) for e in ents if e["hits"] > median}
                drop = sorted((e for e in stale if id(e) not in keep_hot), key=score)
                room = len(ents) - cap
                for e in drop[:room]:
                    ents.remove(e)
            removed = before - len(ents)
            self._entries = sorted(ents, key=lambda e: e["id"])
            if removed:
                self._save(merge=False)
                self._write_md()
            return {"removed": removed, "deduped": deduped}

    def remove(self, entry_id) -> bool:
        if not self.path.parent.is_dir():
            return False
        with self._lock, self._file_lock():
            # fold in anything another process added, so saving the filtered
            # list cannot clobber their entry — then drop the target
            self._merge_disk()
            before = len(self._entries)
            self._entries = [e for e in self._entries if str(e["id"]) != str(entry_id)]
            if len(self._entries) != before:
                self._save(merge=False)
                self._write_md()
                return True
            return False

    def all(self) -> list:
        with self._lock:
            self._refresh()
            return [dict(e) for e in self._entries]

    def search(self, query: str, k: int = 8) -> list:
        q = str(query or "").lower().strip()
        words = [w for w in re.split(r"[^\w]+", q) if len(w) > 2]
        with self._lock:
            self._refresh()
            scored = []
            for e in self._entries:
                hay = (e["text"] + " " + " ".join(e["tags"])).lower()
                if not q:
                    scored.append((1, e))
                    continue
                s = 3 if q in hay else 0
                s += sum(1 for w in words if w in hay)
                if s:
                    scored.append((s, e))
            scored.sort(key=lambda t: (-t[0], -t[1]["hits"]))
            out = []
            for _, e in scored[:max(1, int(k))]:
                e["hits"] += 1
                out.append(dict(e))
            # hits are a ranking hint, not data worth a rewrite per recall:
            # persist at most once every 30 s (add/remove save unconditionally)
            if out and time.time() - _HITS_SAVE_AT[0] > 30.0:
                _HITS_SAVE_AT[0] = time.time()
                self._save()
            return out

    # -- prompt injection ------------------------------------------------------
    def rows(self) -> set:
        """Every entry as inject_block writes it (Agent._sync_memory compares them)."""
        with self._lock:
            self._refresh()
            return {f"- [{e['kind']}] {e['text']}" for e in self._entries}

    def inject_block(self) -> str:
        """The block prepended to the main system prompt: lessons first (they
        are earned), then skills, preferences and facts, newest wins inside a kind."""
        with self._lock:
            self._refresh()
            ents = list(self._entries)
        if not ents:
            return ""
        order = {"lesson": 0, "skill": 1, "pref": 2, "fact": 3}
        ents.sort(key=lambda e: (order.get(e["kind"], 4), -e["hits"], -e["created"]))
        lines, used = [], 0
        counts = {"lesson": 8, "skill": 6, "pref": 6, "fact": 8}
        seen = dict.fromkeys(counts, 0)
        for e in ents:
            if seen[e["kind"]] >= counts[e["kind"]]:
                continue
            row = f"- [{e['kind']}] {e['text']}"
            if used + len(row) > _INJECT_CHARS:
                continue    # a shorter entry may still fit the budget
            lines.append(row)
            seen[e["kind"]] += 1
            used += len(row)
        if not lines:
            return ""
        return ("Project memory — earned from past sessions; follow it unless the "
                "user says otherwise:\n" + "\n".join(lines))


_prune_lock = threading.Lock()
_prune_last = [0.0]


def get_memory(ctx) -> Memory:
    """One store per project root, shared by main agent and workers. Access
    also triggers a debounced auto-prune (once per hour per process): the
    store and its RAG twin shrink on their own without a manual forget."""
    key = str(Path(ctx.root).resolve())
    with _stores_lock:
        m = _stores.get(key)
        if m is None:
            m = _stores[key] = Memory(Path(key) / ".godgpt" / "memory.json")
    if time.time() - _prune_last[0] > 3600.0:
        with _prune_lock:
            if time.time() - _prune_last[0] > 3600.0:
                _prune_last[0] = time.time()
                try:
                    m.prune()
                except Exception:
                    pass    # pruning is a bonus; never break a run
    return m


# ---------------------------------------------------------------------------
# self-review reflector
# ---------------------------------------------------------------------------

REFLECT_SYSTEM = (
    "You are the self-review reflector of the GodGPT agent. You read the tail "
    "of a finished run's transcript and write at most TWO memories with the "
    "remember tool — durable, reusable knowledge that would have made this run "
    "cheaper or the outcome better.\n"
    "Kinds, pick what fits:\n"
    "- lesson: a gotcha that cost time ('tests need GODGPT_OFFLINE=1', "
    "'edit_file needs CRLF-copied text').\n"
    "- skill: a WORKING PROCEDURE worth repeating, written as steps "
    "('screenshot the webview: start the mock server, then run the shot script "
    "— headless Edge needs --timeout because SSE never idles'). Prefer a skill "
    "over a lesson when the run discovered HOW, not just WHAT went wrong.\n"
    "- fact: a stable project truth; pref: a stated user preference.\n"
    "Rules:\n"
    "- Never store task-specific progress, file contents, or secrets.\n"
    "- Check recall first; if an existing memory already covers it, do not "
    "duplicate it.\n"
    "- If nothing durable was learned, write nothing and answer 'NOTHING'.\n"
    "- Finish with one line: 'REFLECTED: <n> memories' or 'NOTHING'."
)


def _transcript_tail(agent, limit=26) -> str:
    try:
        rows = agent.transcript()[-limit:]
    except Exception:
        return ""
    out = []
    for r in rows:
        role = r.get("role")
        if role == "tool":
            out.append(f"tool {r.get('name')}({_jarg(r.get('args'))}) -> "
                       f"{str(r.get('result', ''))[:160]}")
        elif r.get("text"):
            out.append(f"{role}: {str(r['text'])[:220]}")
    return "\n".join(out)


def _jarg(args) -> str:
    try:
        s = json.dumps(args or {}, ensure_ascii=False)
    except (TypeError, ValueError):
        s = str(args)
    return s[:100]


def maybe_reflect(ctx, ui, outcome: str, run_stats: dict | None) -> bool:
    """Kick off a background reflection when the run showed friction.
    Returns True if a reflection thread was started. Never raises."""
    try:
        if not getattr(ctx.cfg, "self_improve", True):
            return False
        if ctx.interrupt.is_set():
            return False
        # a steer cuts the run short on purpose ('[stopped by user]' would read
        # as friction): the user redirected it, there is nothing to learn
        _sev = getattr(ctx, "steer_event", None)
        if _sev is not None and _sev.is_set():
            return False
        st = run_stats or {}
        fails = int(st.get("fails") or 0)
        tools = int(st.get("tools") or 0)
        troubled = (fails >= 2 or tools >= 18 or outcome.startswith("[")
                    or "DONE (partial)" in outcome[:40])
        # auto-memory: a clean but substantial run is also worth mining — it
        # probably discovered procedures (skills) worth keeping, not just bugs.
        if not troubled and not (tools >= 8 and len(outcome) > 200):
            return False
        if not _reflect_writes(ctx):
            return False        # nothing could be saved: don't spend the tokens
        agent = getattr(ctx, "last_main_agent", None)
        tail = _transcript_tail(agent) if agent is not None else ""
        if not tail:
            return False
        if not _reflect_lock.acquire(blocking=False):
            return False        # another reflection is already running
        try:
            threading.Thread(target=_reflect, args=(ctx, ui, tail, fails, tools),
                             daemon=True, name="godgpt-reflect").start()
        except Exception:
            _reflect_lock.release()
            return False
        return True
    except Exception:
        return False


def force_reflect(ctx, ui) -> bool:
    """Run the self-review reflector now, synchronously, skipping the friction
    heuristics — this is what `--review` uses. Returns True if it ran."""
    agent = getattr(ctx, "last_main_agent", None)
    tail = _transcript_tail(agent) if agent is not None else ""
    if not tail or not _reflect_lock.acquire(blocking=False):
        return False
    _reflect(ctx, ui, tail, 0, 0)       # releases the lock itself
    return True


def _reflect_writes(ctx) -> list:
    """The write tools the reflector may use. It never prompts from the
    background, so: only what auto/yolo lets through or the user already
    allowed (/allow remember, "always" on an approval card)."""
    return [n for n in ("remember", "skill_save") if ctx.registry.get(n) is not None
            and (ctx.safety in ("auto", "yolo") or n in ctx.session_allow)]


def wait_for_reflection(timeout: float = 90.0) -> bool:
    """Block until a running reflection finishes. One-shot/unattended modes
    exit right after the run, and the reflector is a daemon thread — without
    this the mined memories would die with the process."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _reflect_lock.locked():
            return True
        time.sleep(0.2)
    return False


def _reflect(ctx, ui, tail: str, fails: int, tools: int):
    try:
        from .agent import Agent
        writes = _reflect_writes(ctx)
        if not writes:
            cb = getattr(ui, "info", None)
            if cb:
                cb("self-review skipped: it may not save anything while safety is "
                   f"'{ctx.safety}' — /allow remember, or use safety auto")
            return
        names = [n for n in ("recall",) if ctx.registry.get(n) is not None] + writes
        before = len(get_memory(ctx).all())
        w = Agent(ctx.fork_worker(), role="summarizer", tool_names=names,
                  worker=True, extra_system=REFLECT_SYSTEM, label="self-review")
        w.max_steps = 6
        # a worker identity on the shared UI, like task workers: without it
        # its thinking, tool rows and final ('done') landed in the main chat
        # and its hub card never ended
        from .subagent import _run_marked, _stamp
        _stamp(w)
        prompt = (f"This run made {tools} tool calls, {fails} failed. "
                  f"Outcome tail:\n\n{tail}\n\n"
                  "What 1-2 memories would prevent repeating this friction? "
                  "If the run discovered a working step-by-step procedure, save it "
                  "with skill_save instead of (or beside) a memory.")
        _run_marked(w, prompt)
        n = max(0, len(get_memory(ctx).all()) - before)
        if n:
            try:
                schedule_rag_sync(ctx)   # remember already syncs; this is a cheap safety net
            except Exception:
                pass
        try:
            cb = getattr(ui, "info", None)
            if cb:
                cb(f"self-review: {n} new memor{'y' if n == 1 else 'ies'}"
                   if n else "self-review: nothing durable this run")
        except Exception:
            pass
    except Exception:
        pass
    finally:
        try:
            _reflect_lock.release()
        except RuntimeError:
            pass
