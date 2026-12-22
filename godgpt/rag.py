"""RAG: knowledge the USER chooses, retrieved into every prompt.

Anything you add here is chunked, indexed and searchable: docs, notes, API
references, style guides, even whole folders of code. Storage is one SQLite
file (<root>/.godgpt/rag.db) with FTS5 BM25 ranking; if you also choose an
embedding model (embeddings.py: a small built-in one, or any OpenAI-style
/v1/embeddings server, e.g. Ollama/vLLM/llama.cpp) chunks get vectors and search becomes hybrid (BM25 +
cosine, rank-fused; large indexes are clustered, see vecindex.py). Embeddings
are strictly optional — BM25 alone needs no model.

The source list lives in the database (survives config churn); godgpt.json's
"rag_sources" only seeds it on first sight, so the /rag command and the
extension's RAG tab can edit sources without rewriting your config file.

Public API (cli, serve and the rag_search tool all use these):
    get_rag(ctx) -> Rag
    rag.status() / rebuild() / add_source() / remove_source() / sources()
    rag.search(query, k=4) -> [{path,start,end,score,snippet}]
    rag.preface(text)      -> text with a [Project knowledge] block prepended
"""
from __future__ import annotations

import hashlib
import heapq
import json
import os
import re
import sqlite3
import threading
import time
from fnmatch import fnmatch
from pathlib import Path

from . import embeddings, vecindex

SKIP_DIRS = {".git", "node_modules", "dist", "build", "__pycache__", ".venv", "venv",
             ".next", "out", "target", ".idea", ".tox", ".mypy_cache", ".pytest_cache",
             ".godgpt", ".svelte-kit", "coverage", ".nyc_output", ".cache"}

_TEXT_EXT = {".py", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".md", ".markdown",
             ".txt", ".rst", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".env.example",
             ".html", ".htm", ".css", ".scss", ".sql", ".sh", ".bash", ".ps1", ".bat", ".cmd",
             ".c", ".h", ".cpp", ".hpp", ".cc", ".cs", ".go", ".rs", ".java", ".kt", ".rb",
             ".php", ".swift", ".vue", ".svelte", ".xml", ".gradle", ".make", ".mk", ".cmake"}
_MAX_FILE = 400_000          # bytes: bigger files are indexed section-wise? no — skipped
_CHUNK_LINES = 80            # target lines per chunk
_CHUNK_OVERLAP = 14
_CHUNK_CHARS = 4000
_QUERY_WORDS = 12

_STOP = {"the", "and", "for", "with", "that", "this", "from", "how", "what", "when",
         "where", "which", "your", "you", "are", "was", "were", "does", "can", "into",
         "not", "but", "all", "use", "used", "using", "about", "have", "has", "its"}


def _toks(q: str) -> list[str]:
    words = re.findall(r"[\w\-]{3,}", q.lower())
    keep = [w for w in words if w not in _STOP] or words
    out = []
    for w in keep[:_QUERY_WORDS]:
        if w not in out:
            out.append(w)
    return out


def _is_indexable(p: Path) -> bool:
    if p.name in (".gitignore", ".env.example") or p.name.lower() == "makefile":
        return True
    return p.suffix.lower() in _TEXT_EXT


def _read(p: Path) -> str | None:
    try:
        if p.stat().st_size > _MAX_FILE:
            return None
        b = p.read_bytes()
    except OSError:
        return None
    if b"\x00" in b[:4096]:
        return None
    return b.decode("utf-8", "replace")


def _chunk_lines(lines: list[str]) -> list[tuple[int, int, str]]:
    """(start_line, end_line, text) 1-based inclusive; overlap keeps context."""
    chunks = []
    i, n = 0, len(lines)
    while i < n:
        j = min(n, i + _CHUNK_LINES)
        if j < n:  # prefer breaking on a blank line near the end
            for k in range(j, max(i + _CHUNK_LINES // 2, j - 12), -1):
                if k < n and not lines[k].strip():
                    j = k + 1
                    break
        block = lines[i:j]
        while sum(len(x) + 1 for x in block) > _CHUNK_CHARS and len(block) > 8:
            block = block[:-4]
            j -= 4
        txt = "\n".join(block).strip()
        if txt:
            chunks.append((i + 1, j, txt))
        if j >= n:
            break
        i = max(j - _CHUNK_OVERLAP, i + 4)
    return chunks


class Rag:
    """One instance per Ctx (get_rag caches it)."""

    def __init__(self, root: Path, cfg):
        self.root = Path(root)
        self.cfg = cfg
        self.dir = self.root / ".godgpt"
        self.db_path = self.dir / "rag.db"
        # RLock: read paths (search/status/sources) also take it, and they nest
        # (status -> sources, search -> _load/_fuse). It guards the one shared
        # connection, so it is held for database work ONLY — never while files
        # are read or an embeddings server is asked, or every prompt would wait
        # for a whole rebuild. _build_lock is what keeps rebuilds apart
        # (always taken before _lock).
        self._lock = threading.RLock()
        self._build_lock = threading.Lock()
        self._last_qhash = set()          # don't re-inject the same query's facts
        self._embed_err = ""
        self._embedding = False           # a rebuild is computing vectors right now
        self.db = None
        self.fts = False
        self.fts_error = ""
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(str(self.db_path), check_same_thread=False,
                                      timeout=5.0)
            self.db.execute("PRAGMA journal_mode=WAL")
            self._schema()
            self._seed_sources()
        except (sqlite3.Error, OSError):
            # Windows file-sharing violations (another process holds rag.db)
            # surface as bare OSError, not sqlite3.Error — RAG must degrade to
            # disabled, never crash the caller or leave fts undefined.
            self.db = None                # status() will explain; search() returns []
            self.fts_error = "database unavailable (locked or unreadable) — RAG disabled"

    @property
    def rag_cfg(self) -> dict:
        return dict(getattr(self.cfg, "rag", None) or {})     # live: the model can be switched

    # -- schema / sources -------------------------------------------------------
    def _schema(self):
        d = self.db
        d.executescript(
            """CREATE TABLE IF NOT EXISTS sources(id INTEGER PRIMARY KEY, path TEXT UNIQUE,
                                                  glob TEXT DEFAULT '', added REAL);
               CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, sha TEXT,
                                                mtime REAL, size INTEGER);
               CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, path TEXT,
                                                 start INTEGER, end INTEGER, text TEXT, vec TEXT);
               CREATE INDEX IF NOT EXISTS chunks_path ON chunks(path);
               CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
               CREATE TABLE IF NOT EXISTS vecs(id INTEGER PRIMARY KEY, cell INTEGER, vec BLOB);
               CREATE INDEX IF NOT EXISTS vecs_cell ON vecs(cell);
               CREATE TABLE IF NOT EXISTS centroids(id INTEGER PRIMARY KEY, vec BLOB);
               CREATE TRIGGER IF NOT EXISTS chunks_gone AFTER DELETE ON chunks
                   BEGIN DELETE FROM vecs WHERE id=old.id; END;""")
        if d.execute("PRAGMA user_version").fetchone()[0] < 1:
            # chunks.vec is the old place (JSON text, and nobody noted which model)
            d.execute("UPDATE chunks SET vec=NULL WHERE vec IS NOT NULL")
            d.execute("PRAGMA user_version=1")
        try:
            d.execute("CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5("
                      "text, content='chunks', content_rowid='id', tokenize='porter unicode61')")
            self.fts = True
            self.fts_error = ""
        except sqlite3.Error as e:
            self.fts = False
            self.fts_error = f"fts5 unavailable ({e}) — using LIKE ranking"
        d.commit()

    def md_source_alive(self) -> bool:
        """True when the derived memory.md twin exists and the user has not
        opted out (removing it as a source sets memory_source='off')."""
        return (self._get_setting("memory_source", "") != "off"
                and (self.root / ".godgpt" / "memory.md").is_file())

    def _get_setting(self, k: str, default: str = "") -> str:
        try:
            with self._lock:
                row = self.db.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
        except sqlite3.Error:
            return default
        return str(row[0]) if row and row[0] is not None else default

    def _set_setting(self, k: str, v: str):
        try:
            self.db.execute("INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)", (k, str(v)))
            self.db.commit()
        except sqlite3.Error:
            pass

    def _seed_sources(self):
        for s in (getattr(self.cfg, "rag_sources", None) or []):
            if isinstance(s, str):
                s = {"path": s}
            if isinstance(s, dict) and s.get("path"):
                try:
                    self.db.execute("INSERT OR IGNORE INTO sources(path,glob,added) VALUES(?,?,?)",
                                    (str(s["path"]), str(s.get("glob") or ""), time.time()))
                except sqlite3.Error:
                    pass
        # auto-RAG: nothing configured yet → index the obvious knowledge so the
        # agent is smart from its very first run. Normal sources: the user can
        # remove them in the RAG tab and auto-seeding never comes back.
        seeded = False
        if getattr(self.cfg, "auto_rag", True) and self.count_sources() == 0:
            for rel, glob in self._auto_candidates():
                try:
                    self.db.execute("INSERT OR IGNORE INTO sources(path,glob,added) VALUES(?,?,?)",
                                    (rel, glob, time.time()))
                except sqlite3.Error:
                    pass
            seeded = self.count_sources() > 0
        # project memory becomes searchable knowledge: memory.md is a derived
        # file (see memory.render_markdown); re-register it on every startup
        # unless the user removed it (that sets memory_source='off').
        if self._get_setting("memory_source", "") != "off" \
                and (self.root / ".godgpt" / "memory.md").is_file():
            try:
                cur = self.db.execute(
                    "INSERT OR IGNORE INTO sources(path,glob,added) VALUES(?,?,?)",
                    (".godgpt/memory.md", "", time.time()))
                if cur.rowcount:
                    seeded = True     # first registration: index it in the background
            except sqlite3.Error:
                pass
        self.db.commit()
        if seeded or self._vectors_missing():
            # index in the background: the first run must not wait on a big docs/
            threading.Thread(target=self._seed_rebuild, daemon=True,
                             name="godgpt-rag-seed").start()

    def _seed_rebuild(self):
        """Seed-thread wrapper: a rebuild failure (e.g. 'database is locked'
        from a second Ctx sharing the same rag.db) must never kill the thread
        silently — record a note and drop it; the next trigger retries."""
        try:
            self.rebuild()
        except Exception as e:
            self._embed_err = f"rag seed rebuild failed: {e}"

    def _auto_candidates(self) -> list:
        """Docs-like paths that exist in this project (capped, cheap to check)."""
        out = []
        for name in ("docs", "doc", "documentation", "wiki", "notes"):
            p = self.root / name
            if p.is_dir():
                out.append((name, ""))
        for name in ("README.md", "README", "README.rst", "ARCHITECTURE.md",
                     "CONTRIBUTING.md", "CHANGELOG.md"):
            if (self.root / name).is_file():
                out.append((name, ""))
        return out[:6]

    @property
    def enabled(self) -> bool:
        return self.db is not None and self.count_sources() > 0

    def count_sources(self) -> int:
        if self.db is None:
            return 0
        try:
            with self._lock:
                return int(self.db.execute("SELECT COUNT(*) FROM sources").fetchone()[0])
        except (sqlite3.Error, AttributeError):
            return 0

    def add_source(self, path: str, glob: str = "") -> str:
        """Register a file/folder (relative to root, jailed there) and index it now."""
        if self.db is None:
            raise RuntimeError("rag database unavailable (locked or unreadable)")
        p = self._resolve(path)
        rel = p.relative_to(self.root).as_posix() if p != self.root else "."
        with self._lock:
            try:
                self.db.execute("INSERT OR REPLACE INTO sources(path,glob,added) VALUES(?,?,?)",
                                (rel, glob or "", time.time()))
                if rel == ".godgpt/memory.md":
                    self._set_setting("memory_source", "on")
                self.db.commit()
            except sqlite3.Error:
                self.db.rollback()
                raise
        return self.rebuild()

    def remove_source(self, path: str) -> str:
        if self.db is None:
            raise RuntimeError("rag database unavailable (locked or unreadable)")
        rel = str(path).replace("\\", "/").strip("/") or "."

        def _like(prefix: str) -> str:
            # escape LIKE wildcards: my_docs must not match myXdocs
            esc = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            return esc + "/%"

        like = _like(rel)
        with self._lock:
            cur = self.db.execute("DELETE FROM sources WHERE path=?", (rel,))
            if cur.rowcount == 0:
                cur = self.db.execute("DELETE FROM sources WHERE path=?", (path,))
            # drop the chunks that belonged to it
            for f in [r[0] for r in self.db.execute(
                    "SELECT path FROM files WHERE path=? OR path LIKE ? ESCAPE '\\'",
                    (rel, like))]:
                self._drop_file(f)
            self.db.execute("DELETE FROM files WHERE path=? OR path LIKE ? ESCAPE '\\'",
                            (rel, like))
            if rel == ".godgpt/memory.md":
                self._set_setting("memory_source", "off")   # the user's removal sticks
            self.db.commit()
            self._sync_fts()
        return f"removed source {rel}" + ("" if cur.rowcount else " (was not in the list)")

    def sources(self) -> list[dict]:
        if self.db is None:
            return []
        with self._lock:   # one shared connection (see __init__)
            out = []
            for path, glob in self.db.execute("SELECT path,glob FROM sources ORDER BY added"):
                n_files = self.db.execute(
                    "SELECT COUNT(*) FROM files WHERE path=? OR path LIKE ?", (path, path + "/%")).fetchone()[0]
                n_chunks = self.db.execute(
                    "SELECT COUNT(*) FROM chunks WHERE path=? OR path LIKE ?", (path, path + "/%")).fetchone()[0]
                p = self.root / path
                out.append({"path": path, "glob": glob or "", "files": n_files,
                            "chunks": n_chunks, "exists": p.exists(),
                            "kind": "dir" if p.is_dir() else "file" if p.is_file() else "?"})
            return out

    def status(self) -> dict:
        chunks = files = vectors = cells = 0
        ec = self._embed_cfg() or {}
        if self.db is not None:
            with self._lock:   # one shared connection (see __init__)
                try:
                    chunks = self.db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
                    files = self.db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
                    if ec and self._get_setting("vec_model") == ec["stamp"]:
                        vectors = self.db.execute("SELECT COUNT(*) FROM vecs").fetchone()[0]
                        cells = self.db.execute("SELECT COUNT(*) FROM centroids").fetchone()[0]
                except sqlite3.Error:
                    pass
        return {"enabled": self.db is not None, "has_sources": self.enabled,
                "db": str(self.db_path), "fts5": bool(getattr(self, "fts", False)),
                "fts_error": getattr(self, "fts_error", ""),
                "memory_source": ("absent" if not (self.root / ".godgpt" / "memory.md").is_file()
                                  else self._get_setting("memory_source", "on")),
                "chunks": chunks, "files": files, "sources": self.sources(),
                "embed": bool(ec), "embed_error": self._embed_err,
                "embed_model": ec.get("model", ""), "embed_base_url": ec.get("base_url", ""),
                "embedding": self._embedding, "vectors": vectors, "cells": cells,
                "embed_builtin": embeddings.builtin(), "embed_download": embeddings.downloading(),
                "auto": bool(self.rag_cfg.get("auto", True))}

    # -- indexing ------------------------------------------------------------------
    def _resolve(self, path: str) -> Path:
        p = (self.root / str(path)).resolve()
        if p != self.root and self.root not in p.parents:
            raise ValueError(f"'{path}' is outside the project root ({self.root})")
        if not p.exists():
            raise ValueError(f"not found: {path}")
        return p

    def _source_rows(self) -> list[tuple]:
        with self._lock:
            return [tuple(r) for r in
                    self.db.execute("SELECT path,glob FROM sources ORDER BY id")]

    def _iter_files(self, rows=None) -> list[Path]:
        out = []
        for s in (self._source_rows() if rows is None else rows):
            path, glob = s[0], (s[1] or "").strip()
            p = self.root / path
            if not p.exists():
                continue
            if p.is_file():
                out.append(p)
                continue
            for f in sorted(p.rglob("*")):
                # match skip tokens against components BELOW the source dir only:
                # f.parts is absolute, so a project living under e.g. I:\build\ or
                # ~/.cache/ would otherwise have every file skipped
                if not f.is_file() or any(part in SKIP_DIRS
                                          for part in f.relative_to(p).parts[:-1]):
                    continue
                if glob and not (fnmatch(f.name, glob) or fnmatch(f.as_posix(), glob)):
                    continue
                if _is_indexable(f):
                    out.append(f)
        # dedupe, keep order
        seen, uniq = set(), []
        for f in out:
            key = str(f).lower()
            if key not in seen:
                seen.add(key)
                uniq.append(f)
        return uniq

    def _drop_file(self, rel: str):
        # the FTS index is external-content: _sync_fts('rebuild') resyncs after
        self.db.execute("DELETE FROM chunks WHERE path=?", (rel,))

    def _maybe_vacuum(self):
        """Reclaim free pages left by deletes, at most once an hour and only
        when the freelist is big enough to be worth the rewrite. Best-effort:
        a locked db just skips it (VACUUM needs a little headroom)."""
        global _vacuum_last
        if time.time() - _vacuum_last < 3600.0:
            return
        try:
            free = int(self.db.execute("PRAGMA freelist_count").fetchone()[0])
            size = int(self.db.execute("PRAGMA page_count").fetchone()[0])
        except sqlite3.Error:
            return
        if free < _VACUUM_MIN_FREE:
            return
        if _VACUUM_MIN_FRAC and free * _VACUUM_MIN_FRAC < size:
            return
        _vacuum_last = time.time()          # even on failure: don't retry per rebuild
        try:
            self.db.execute("VACUUM")
        except sqlite3.Error:
            pass

    def _rebuild_once(self) -> str | None:
        """One rebuild pass; caller holds self._build_lock. Reads and chunks the
        files without self._lock, then writes in one short transaction. None =
        the source list changed meanwhile, so nothing was written: run again."""
        rows = self._source_rows()
        with self._lock:
            known = dict(self.db.execute("SELECT path,sha FROM files"))
        alive, fresh = {}, []
        for f in self._iter_files(rows):
            text = _read(f)
            if text is None:
                continue
            rel = f.relative_to(self.root).as_posix()
            sha = hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()
            alive[rel] = sha
            if known.get(rel) == sha:
                continue
            try:
                st = f.stat()
                mtime, size = st.st_mtime, st.st_size
            except OSError:                 # vanished after the read: index what we got
                mtime, size = time.time(), len(text)
            fresh.append((rel, sha, mtime, size, _chunk_lines(text.splitlines())))
        added = changed = removed = 0
        # a failure in here must not leave a half-built transaction open: the
        # NEXT unrelated commit would persist it (and skip _sync_fts)
        with self._lock:
            try:
                if [tuple(x) for x in self.db.execute(
                        "SELECT path,glob FROM sources ORDER BY id")] != rows:
                    return None
                for rel, sha, mtime, size, chunks in fresh:
                    self._drop_file(rel)
                    self.db.executemany(
                        "INSERT INTO chunks(path,start,end,text,vec) VALUES(?,?,?,?,NULL)",
                        [(rel, a, b, txt) for (a, b, txt) in chunks])
                    self.db.execute("INSERT OR REPLACE INTO files(path,sha,mtime,size) VALUES(?,?,?,?)",
                                    (rel, sha, mtime, size))
                    if rel in known:
                        changed += 1
                    else:
                        added += 1
                for rel in [r for r in known if r not in alive]:
                    self._drop_file(rel)
                    self.db.execute("DELETE FROM files WHERE path=?", (rel,))
                    removed += 1
                # auto-prune: a source whose path no longer exists contributes
                # nothing and used to linger in the list forever (the picker kept
                # showing a dead entry); its files went with the pass above
                for rel, _ in rows:
                    if not (self.root / rel).exists():
                        self.db.execute("DELETE FROM sources WHERE path=?", (rel,))
                        removed += 1
                nchunks = self.db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
            self._sync_fts()
            self._maybe_vacuum()    # deletes above left free pages; reclaim rarely
        emb = self._maybe_embed_missing()
        return (f"rag index: {nchunks} chunks / {len(alive)} files "
                f"(+{added} new, ~{changed} changed, -{removed} removed)"
                + (f"; {emb}" if emb else ""))

    def rebuild(self) -> str:
        """Incremental: files whose sha changed (or are new) are re-chunked;
        gone files dropped; FTS index resynced. Returns a one-line summary."""
        if self.db is None:
            return "rag database unavailable (locked or unreadable) — nothing rebuilt"
        # get_rag caches one Rag per Ctx, so two Ctxs pointing at the same
        # project open two connections to the same rag.db and a concurrent
        # rebuild can raise 'database is locked' despite the 5s busy timeout.
        # Retry a few times; if it still fails, degrade to a message instead of
        # killing the caller (e.g. the godgpt-rag-seed thread).
        for attempt in range(3):
            try:
                with self._build_lock:
                    while True:
                        out = self._rebuild_once()
                        if out is not None:
                            return out
            except sqlite3.OperationalError as e:
                if "locked" not in str(e).lower() or attempt == 2:
                    self._embed_err = f"rag rebuild skipped: {e}"
                    return f"rag rebuild deferred: {e} (will retry on next trigger)"
                time.sleep(0.5)
        return "rag rebuild deferred: database locked"   # unreachable; keeps linters calm

    def _sync_fts(self):
        if not self.fts:
            return
        try:  # rebuild is the supported way to resync an external-content index
            self.db.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
            self.db.commit()
        except sqlite3.Error as e:
            self.fts = False
            self.fts_error = f"fts5 sync failed ({e}) — using LIKE ranking"

    # -- embeddings (optional) --------------------------------------------------------
    def _embed_cfg(self) -> dict | None:
        return embeddings.current(self.cfg)

    def _embed(self, texts: list[str], ec: dict, timeout: float) -> list | None:
        try:
            out = embeddings.fetch(ec, texts, timeout)
        except ValueError as e:
            self._embed_err = f"embeddings failed: {e} — falling back to BM25 only"
            return None
        self._embed_err = ""
        return out

    def _vectors_missing(self) -> bool:
        ec = self._embed_cfg()
        if not ec:
            return False
        return self.db.execute("SELECT 1 FROM chunks WHERE ? OR id NOT IN (SELECT id FROM vecs) LIMIT 1",
                               (self._get_setting("vec_model") != ec["stamp"],)).fetchone() is not None

    def _maybe_embed_missing(self) -> str:
        """Vectors for every chunk that has none. Vectors of two models cannot
        be compared, so settings.vec_model says whose they are (and after which
        prefix): another model chosen = start over. Caller holds self._build_lock."""
        ec = self._embed_cfg()
        if not ec or not self.db:
            return ""
        self._embedding = True
        try:
            with self._lock:
                if self._get_setting("vec_model") != ec["stamp"]:
                    try:
                        self.db.execute("DELETE FROM vecs")
                        self.db.execute("DELETE FROM centroids")
                        self.db.execute("INSERT OR REPLACE INTO settings(k,v) VALUES('vec_model',?)",
                                        (ec["stamp"],))
                        self.db.commit()
                    except Exception:
                        self.db.rollback()
                        raise
            done = last = 0
            while True:
                with self._lock:
                    batch = self.db.execute(
                        "SELECT c.id,c.text FROM chunks c LEFT JOIN vecs v ON v.id=c.id "
                        "WHERE c.id>? AND v.id IS NULL ORDER BY c.id LIMIT 64", (last,)).fetchall()
                if not batch:
                    break
                vecs = self._embed([ec["doc_prefix"] + t for _, t in batch], ec,
                                   self.cfg.request_timeout)      # network: no lock held
                if vecs is None:
                    return self._embed_err
                with self._lock:
                    if not self._still(ec):
                        return "embedding model changed meanwhile"   # its own rebuild follows
                    try:        # AND text=?: a removed source may have freed this id
                        self.db.executemany(
                            "INSERT OR REPLACE INTO vecs(id,vec) SELECT id,? FROM chunks "
                            "WHERE id=? AND text=?",
                            [(vecindex.pack(v), cid, t) for (cid, t), v in zip(batch, vecs)])
                        self.db.commit()
                    except Exception:
                        self.db.rollback()
                        raise
                done, last = done + len(batch), batch[-1][0]
            self._cluster(ec)
        finally:
            self._embedding = False
        return f"embedded {done} chunks with {ec['model']}" if done else "vectors up to date"

    def _still(self, ec: dict) -> bool:
        return self._embed_cfg() == ec and self._get_setting("vec_model") == ec["stamp"]

    def _cluster(self, ec: dict):
        """Keep the cells of a large index current: built from IVF_MIN vectors
        on, rebuilt when the index grew or shrank by half, otherwise only the
        new vectors are sorted in. A vector without a cell is always searched."""
        if vecindex.numpy() is None:
            return
        with self._lock:
            n = self.db.execute("SELECT COUNT(*) FROM vecs").fetchone()[0]
            cents = [r[0] for r in self.db.execute("SELECT vec FROM centroids ORDER BY id")]
            stamp = self._get_setting("ivf")                  # "<vectors then>:<when>"
            was = int(stamp.partition(":")[0] or 0)
            fresh = n >= vecindex.IVF_MIN and not (cents and was / 1.5 < n < was * 1.5)
            if n < vecindex.IVF_MIN:
                if cents:
                    self.db.execute("DELETE FROM centroids")
                    self.db.execute("UPDATE vecs SET cell=NULL")
                    self.db.commit()
                return
            rows = self.db.execute("SELECT id,vec FROM vecs"
                                   + ("" if fresh else " WHERE cell IS NULL")).fetchall()
        size = len(rows[0][1]) if rows else 0
        rows = [r for r in rows if len(r[1]) == size]
        if not rows or not (fresh or len(cents[0]) == size):
            return
        blobs = [b for _, b in rows]
        if fresh:
            cents, cells = vecindex.build(blobs)              # seconds: no lock held
        else:
            cells = vecindex.assign(blobs, cents)
        with self._lock:
            if not self._still(ec) or self._get_setting("ivf") != stamp:
                return                                        # another process was faster
            try:
                if fresh:
                    self.db.execute("DELETE FROM centroids")
                    self.db.executemany("INSERT INTO centroids(id,vec) VALUES(?,?)",
                                        list(enumerate(cents)))
                    self.db.execute("INSERT OR REPLACE INTO settings(k,v) VALUES('ivf',?)",
                                    (f"{n}:{time.time()}",))
                self.db.executemany("UPDATE vecs SET cell=? WHERE id=?",
                                    [(c, cid) for (cid, _), c in zip(rows, cells)])
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise

    # -- search ----------------------------------------------------------------------
    def search(self, query: str, k: int = 4) -> list[dict]:
        """Hybrid rank when embeddings are on, BM25 otherwise. Never raises."""
        if self.db is None or not str(query).strip():
            return []
        k = max(1, min(int(k or 4), 20))
        ec = self._embed_cfg()
        # no lock held; a server that hangs must not hold up the user's message
        vecs = (self._embed([ec["query_prefix"] + query], ec, min(20.0, self.cfg.request_timeout))
                if ec and self._get_setting("vec_model") == ec["stamp"] else None)
        try:
            with self._lock:
                try:
                    bm25 = self._search_bm25(query, k * 3)
                except sqlite3.Error:
                    bm25 = []
                cos = self._search_cosine(vecs[0], k * 3, ec["stamp"]) if vecs else []
                if not cos:
                    return self._load(bm25[:k], rank_mode="bm25")
                return self._fuse(bm25, cos, k)
        except sqlite3.Error:
            return []

    def _search_bm25(self, query: str, limit: int) -> list[tuple]:
        """[(chunk_id, score, snippet)] best first (bm25: smaller = better).
        Caller holds self._lock."""
        toks = _toks(query)
        if not toks:
            return []
        if self.fts:
            # quoted: a bare re-index or near is FTS5 syntax, and one such word
            # used to make the whole query an error
            try:
                rows = self.db.execute(
                    "SELECT rowid, bm25(chunks_fts), "
                    "snippet(chunks_fts,0,'','',' … ',24) FROM chunks_fts "
                    "WHERE chunks_fts MATCH ? ORDER BY 2 LIMIT ?",
                    (" OR ".join(f'"{t}"' for t in toks), limit)).fetchall()
            except sqlite3.Error:
                rows = []
            if rows:
                return rows
        like_hits, seen = [], set()
        for w in toks:
            for cid, in self.db.execute(
                    "SELECT id FROM chunks WHERE text LIKE ? LIMIT ?", (f"%{w}%", limit)):
                if cid not in seen:
                    seen.add(cid)
                    like_hits.append((cid, 0.0, ""))
        return like_hits[:limit]

    def _search_cosine(self, qvec, limit: int, stamp: str) -> list[tuple]:
        """[(chunk_id, cosine, '')] best first. Caller holds self._lock."""
        if self._get_setting("vec_model") != stamp:
            return []                       # switched while the query was embedded
        q = vecindex.pack(qvec)
        cents = self.db.execute("SELECT id,vec FROM centroids").fetchall()
        sql, near = "SELECT id,vec FROM vecs", []
        if cents:
            sims = zip(vecindex.dots([b for _, b in cents], q), (c for c, _ in cents))
            near = [c for _, c in heapq.nlargest(vecindex.probes(len(cents)), sims)]
            sql += f" WHERE cell IN ({','.join('?' * len(near))}) OR cell IS NULL"
        rows = self.db.execute(sql, near).fetchall()
        scored = zip(vecindex.dots([b for _, b in rows], q), (r[0] for r in rows))
        return [(cid, s, "") for s, cid in heapq.nlargest(limit, scored)]

    def _load(self, rows, rank_mode="bm25") -> list[dict]:
        res = []
        with self._lock:   # one shared connection (see __init__)
            for rank, r in enumerate(rows, 1):
                cid, score, snip = r[0], r[1], (r[2] or "")
                row = self.db.execute("SELECT path,start,end,text FROM chunks WHERE id=?", (cid,)).fetchone()
                if not row:
                    continue
                path, a, b, text = row
                if not snip:
                    snip = " ".join(text.split())[:240]
                res.append({"path": path, "start": a, "end": b, "score": round(float(score), 4),
                            "snippet": " ".join(snip.split())[:400], "rank": rank, "how": rank_mode})
        return res

    def _fuse(self, bm25_rows, cos_rows, k: int) -> list[dict]:
        scores: dict = {}
        for rank, r in enumerate(bm25_rows, 1):
            scores[r[0]] = scores.get(r[0], 0.0) + 1.0 / (60 + rank)
        for rank, r in enumerate(cos_rows, 1):
            scores[r[0]] = scores.get(r[0], 0.0) + 1.0 / (60 + rank)
        top = sorted(scores.items(), key=lambda kv: -kv[1])[:k]
        snips = {r[0]: r[2] for r in bm25_rows}
        return self._load([(cid, sc, snips.get(cid, "")) for cid, sc in top], rank_mode="hybrid")

    # -- prompt preface -----------------------------------------------------------
    def preface(self, text: str, k: int | None = None) -> str:
        """Prepend what we know about this request. Cheap enough to call on
        every message: skips when off, when the source list is empty, or when
        this request is a near-repeat of one we just prefaced."""
        try:
            if not self.enabled or not self.rag_cfg.get("auto", True):
                return text
            t = str(text).strip()
            if len(t) < 12:
                return text
            qh = hashlib.sha1(" ".join(_toks(t)[:6]).encode()).hexdigest()[:12]
            if qh in self._last_qhash:
                return text
            self._last_qhash.add(qh)
            if len(self._last_qhash) > 64:
                self._last_qhash = set(list(self._last_qhash)[-48:])
            k = int(k or self.rag_cfg.get("k") or 3)
            hits = self.search(t, k=k)
            if self.fts and hits:
                # Drop weak coincidental matches — but fts5 bm25 is NOT corpus-
                # size normalized (a perfect hit in a tiny corpus scores ~0), so
                # an absolute threshold would delete exactly the small curated
                # doc sets RAG is for. Compare against the best hit instead.
                scores = [h["score"] for h in hits if h["how"] == "bm25"]
                best = min(scores) if scores else 0.0     # bm25: more negative = better
                if best < -0.5:                           # real spread exists
                    hits = [h for h in hits
                            if h["how"] != "bm25" or h["score"] <= best * 0.25]
            if not hits:
                return text
            lines = ["[Project knowledge — from the user's RAG sources; cite path:lines, "
                     "verify against the code before editing]"]
            for h in hits:
                lines.append(f"- {h['path']}:{h['start']}-{h['end']}: {h['snippet'][:300]}")
            return "\n".join(lines) + "\n\n" + text
        except Exception:
            return text


def get_rag(ctx) -> Rag:
    """One Rag per Ctx; forks reuse the parent's (same database, same cache)."""
    r = getattr(ctx, "_rag", None)
    if r is None:
        r = Rag(Path(ctx.root), ctx.cfg)
        ctx._rag = r
    return r


# --------------------------------------------------------------------------
# Chat archive: when compaction drops the middle of a conversation, the full
# detail goes here instead of into the bit bucket — one markdown file per
# compaction, registered as a RAG source so it stays searchable.


def _md_part(part) -> str:
    """One content part as markdown text. Image payloads become [image] —
    same rule as agent._scrub_part: raw bytes are useless in a text index."""
    if isinstance(part, dict):
        if isinstance(part.get("data_url"), str) and part["data_url"].startswith("data:"):
            return "[image]"
        if part.get("type") == "text" or "text" in part:
            return str(part.get("text") or "")
        return ""
    return str(part)


def render_transcript_md(msgs) -> str:
    """Messages (agent canonical form) -> markdown: role headers, tool calls
    as fenced json blocks, image parts stubbed."""
    out = ["# Archived conversation"]
    for m in msgs or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "?")
        name = m.get("name")
        out.append(f"## {role}" + (f" ({name})" if name else ""))
        c = m.get("content")
        if isinstance(c, list):
            body = "\n".join(_md_part(p) for p in c)
        else:
            body = "" if c is None else str(c)
        body = body.strip()
        if body:
            out.append(body)
        for tc in (m.get("tool_calls") or []):
            if not isinstance(tc, dict):
                continue
            try:
                arg_txt = json.dumps(tc.get("args") or {}, ensure_ascii=False, indent=1)
            except (TypeError, ValueError):
                arg_txt = str(tc.get("args"))
            out.append(f"tool call: {tc.get('name') or '?'}\n```json\n{arg_txt}\n```")
    return "\n\n".join(out).strip() + "\n"


_ARCHIVE_CAP = 400_000          # chars of rendered markdown per archive file
_ARCHIVE_KEEP = 40              # newest archive files kept; older ones are purged
                                # (override per project with cfg rag.archive_keep; <=0 disables)
_archive_sync_last = 0.0
_vacuum_last = 0.0              # debounce for the opportunistic rag.db VACUUM
_VACUUM_MIN_FREE = 1024         # only VACUUM past ~4 MB of free pages ...
_VACUUM_MIN_FRAC = 4            # ... that are at least 1/N of the whole db


def _rotate_archives(d: Path, keep: int = _ARCHIVE_KEEP) -> int:
    """Delete chat-archive files beyond the newest `keep`, so the folder
    cannot grow forever. keep <= 0 disables rotation. Their rag.db rows are
    cleaned by rebuild()'s dead-source pass on the next index. Returns how
    many files went."""
    if keep <= 0:
        return 0
    try:
        files = sorted((f for f in d.glob("*.md") if f.is_file()),
                       key=lambda f: (f.stat().st_mtime, f.name), reverse=True)
    except OSError:
        return 0
    gone = 0
    for f in files[keep:]:
        # Windows: the background RAG rebuild thread may hold the file open for
        # a moment — retry briefly instead of silently skipping (a skipped
        # delete here is what made the rotation self-test flaky).
        for _try in range(3):
            try:
                f.unlink()
                gone += 1
                break
            except OSError:
                time.sleep(0.05)
    return gone


def archive_transcript(ctx_or_root, session_name: str, msgs):
    """Write compaction-dropped messages to .godgpt/chat-archive/<session>-<UTCts>.md
    and, when RAG is live in this process, register the file as a source and
    rebuild on a background thread (memory.py's _sync pattern, rate-limited).
    Explicit file sources bypass SKIP_DIRS in _iter_files, so .godgpt being a
    skipped dir is fine. NEVER raises — compaction must not break because RAG
    is off or broken. Returns the root-relative archive path, or None."""
    try:
        cfg = getattr(ctx_or_root, "cfg", None)
        # NB: a bare Path HAS .root (the drive letter) - never getattr it
        root = Path(ctx_or_root.root) if cfg is not None else Path(ctx_or_root)
        if cfg is not None and not dict(getattr(cfg, "rag", None) or {}).get("enabled", True):
            return None                     # RAG explicitly disabled in config
        name = re.sub(r"[^a-z0-9\-]+", "-", str(session_name or "session").lower())
        name = name.strip("-") or "session"
        ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        from .redact import mask
        md = mask(render_transcript_md(msgs), ctx_or_root)
        if len(md) > _ARCHIVE_CAP:          # cap the file: keep the newest part
            md = "[earlier part truncated]\n" + md[-_ARCHIVE_CAP:]
        d = root / ".godgpt" / "chat-archive"
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{name}-{ts}.md"
        f.write_text(md, encoding="utf-8")
        # rotation length is the user's call: rag.archive_keep (default 40, <=0 = keep all)
        keep = _ARCHIVE_KEEP
        if cfg is not None:
            try:
                keep = int(dict(getattr(cfg, "rag", None) or {})
                           .get("archive_keep", _ARCHIVE_KEEP))
            except (TypeError, ValueError):
                pass
        _rotate_archives(d, keep)
        rel = f.relative_to(root).as_posix()
        if cfg is None:
            return rel                      # bare root: file only, no index
        # Only touch RAG when it is actually live in this process (or was used
        # before): a RAG-less run must not get a rag.db behind its back.
        if getattr(ctx_or_root, "_rag", None) is None and \
                not (root / ".godgpt" / "rag.db").is_file():
            return rel
        rag = get_rag(ctx_or_root)
        if rag.db is None:
            return rel
        with rag._lock:
            rag.db.execute("INSERT OR REPLACE INTO sources(path,glob,added) VALUES(?,?,?)",
                           (rel, "", time.time()))
            rag.db.commit()

        def _sync():
            global _archive_sync_last
            try:
                wait = 5.0 - (time.time() - _archive_sync_last)   # rate limit
                if wait > 0:
                    time.sleep(wait)
                _archive_sync_last = time.time()
                rag.rebuild()
            except Exception:
                pass

        threading.Thread(target=_sync, daemon=True, name="godgpt-archive-rag").start()
        return rel
    except Exception:
        return None
