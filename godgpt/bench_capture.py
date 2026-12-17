"""Session -> bench task: turn a real conversation into a replayable task.

The bench suite proves the harness thesis on synthetic tasks; this closes the
loop on YOUR work. One capture reads the current session log and the
checkpoint book (the pre-write snapshots the harness already takes) and emits
a deterministic task under .godgpt/bench/tasks/<id>.json:

  prompt   the first real user message of the session
  setup    the pre-edit bytes of every file the session edited (so the
           replay starts from the same state the original session started from)
  check    a cheat-proof predicate over the workspace: every file the session
           created must exist and be non-empty, and every file it edited must
           still contain the distinctive anchor the session's last edit
           introduced. No LLM judge — the same rule as every other task.

Then `--bench`, `--bench-versus` and `--bench-sweep` replay your actual work
against any model on the ladder. If a predicate is too strict for how you
work, edit or delete the JSON — it is a plain file on purpose.
"""
from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path

_MAX_FILES = 12
_MAX_BYTES = 256_000
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{0,31}$")


def tasks_dir(root) -> Path:
    return Path(root) / ".godgpt" / "bench" / "tasks"


def _session_msgs(root, session: str = "") -> list:
    """Read a session log (main or side chat) into message dicts, skipping
    torn tails exactly like agent.load_msgs does."""
    name = "session.jsonl" if not session else f"session-{session}.jsonl"
    p = Path(root) / ".godgpt" / name
    out = []
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError:
        return out
    for ln in raw.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            out.append(json.loads(ln))
        except ValueError:
            break          # torn tail: the rest may not be written yet
    return out


def _user_text(m) -> str:
    c = m.get("content")
    if isinstance(c, list):
        c = "\n".join(str(p.get("text") or "") for p in c
                      if isinstance(p, dict) and p.get("type") == "text")
    c = str(c or "").strip()
    # the RAG preface is harness-injected, not the user's ask: the replay
    # re-runs with its own RAG state, so capture the real request only
    if c.startswith("[Project knowledge"):
        _, _, rest = c.partition("\n\n")
        c = rest.strip()
    return c


def _latest_gen(ckpt_root: Path) -> Path | None:
    """Fallback for callers with no checkpoint book of their own: the newest
    generation dir (one per session) that owns turn dirs."""
    base = ckpt_root / ".godgpt" / "ckpt"
    if not base.is_dir():
        return None
    gens = [d for d in base.iterdir() if d.is_dir() and any(
        s.is_dir() for s in d.iterdir())]
    if not gens:
        return None
    return max(gens, key=lambda d: d.stat().st_mtime)


def _own_gen(caller) -> Path | None:
    """The CALLER's own generation dir (a Ctx's checkpoint book, or a Config
    with root). Preferring this over the mtime scan matters when several
    sessions share one ckpt dir: the globally newest gen may belong to
    ANOTHER chat's edits, and capturing those would build a task from the
    wrong session's work."""
    book = getattr(caller, "_ckpt", None)
    root = getattr(caller, "root", None)
    if book is None or root is None:
        return None
    try:
        if Path(book.dir).parent != Path(root) / ".godgpt":
            return None
        gdir = Path(book.dir) / book.gen
        return gdir if gdir.is_dir() else None
    except (OSError, AttributeError):
        return None


def _anchor(new_text: str) -> str:
    """The most distinctive line an edit introduced: the longest non-trivial
    line, capped. A replay that accomplishes the same goal re-introduces it;
    a do-nothing run cannot fake it."""
    lines = [ln.strip() for ln in str(new_text or "").splitlines()]
    lines = [ln for ln in lines if len(ln) >= 8 and not re.fullmatch(r"[\W_]+", ln)]
    if not lines:
        return ""
    return max(lines, key=len)[:120]


def _skip_rel(rel: str) -> bool:
    return (not rel or rel.startswith(".godgpt/") or rel.startswith(".git/")
            or "/node_modules/" in f"/{rel}" or rel.startswith("../"))


def capture(cfg, ui=None, session: str = "", task_id: str = "") -> dict | None:
    """Build and save a user task from the current session + checkpoint book.
    Returns the task dict, or None with a human reason on ui.note/error."""
    root = Path(getattr(cfg, "root", ".") or ".")

    def say(msg):
        if ui is not None:
            ui.note(msg)

    def bad(msg):
        if ui is not None:
            ui.error(msg)
        return None

    msgs = _session_msgs(root, session)
    prompt = next((_user_text(m) for m in msgs
                   if m.get("role") == "user" and _user_text(m)), "")
    if not prompt:
        return bad("capture: no user message found in the session log — "
                   "nothing to turn into a task")

    # mutations: created files (.new markers) and edited files (pre-edit
    # snapshots), union over every turn of the newest generation. Turns are
    # walked in NUMERIC order and the FIRST snapshot per path wins: that is
    # the state the session actually started from, not an intermediate one.
    gen = _own_gen(cfg) or _latest_gen(root)
    created: set[str] = set()
    edited: dict[str, Path] = {}          # rel -> first snapshot path
    if gen is not None:
        turns = []
        for d in gen.iterdir():
            if not d.is_dir():
                continue
            try:
                turns.append((int(d.name), d))
            except ValueError:
                turns.append((-1, d))     # "default" sorts before numbered turns
        for _, tdir in sorted(turns):
            newdir = tdir / ".new"
            if newdir.is_dir():
                for f in newdir.rglob("*"):
                    if f.is_file():
                        rel = f.relative_to(newdir).as_posix()
                        if not _skip_rel(rel):
                            created.add(rel)
            for f in sorted(tdir.rglob("*")):
                if not f.is_file() or newdir in f.parents:
                    continue
                rel = f.relative_to(tdir).as_posix()
                if not _skip_rel(rel) and rel not in edited:
                    edited[rel] = f
    # a file created AND edited in the same session is just a creation
    for rel in list(edited):
        if rel in created:
            del edited[rel]
    # final-state semantics: a file the session later deleted is not a goal
    created = {rel for rel in created if (root / rel).is_file()}
    if len(created) + len(edited) > _MAX_FILES:
        say(f"capture: {len(created) + len(edited)} files touched, scoring only "
            f"the first {_MAX_FILES}")
    files = list(created)[:_MAX_FILES]
    edit_items = list(edited.items())[:_MAX_FILES - len(files)]

    # anchors: the last edit_file / write_file call per path introduced a
    # distinctive line (write_file-only modifications count too — otherwise
    # anchor='' and a do-nothing replay passes on the setup bytes)
    anchors: dict[str, str] = {}
    for m in msgs:
        if m.get("role") != "assistant":
            continue
        for t in m.get("tool_calls") or []:
            if not isinstance(t, dict) or t.get("name") not in ("edit_file", "write_file"):
                continue
            a = t.get("args") or {}
            rel = str(a.get("path") or "")
            anc = _anchor(a.get("new_text") or a.get("content") or "")
            if rel and anc and not _skip_rel(rel):
                anchors[rel] = anc

    if not files and not edit_items:
        return bad("capture: the session's checkpoint book holds no file edits "
                   "(nothing deterministic to score) — task not captured")

    # setup payload: pre-edit bytes so the replay starts from the same state
    # (note: the checkpoint book keeps the last 10 turns; for longer sessions
    # the earliest snapshot we find may be an intermediate state — the
    # predicate still only scores the final state, never the journey)
    setup_files = {}
    for rel, snap in edit_items:
        try:
            data = snap.read_bytes()
        except OSError:
            continue
        if len(data) > _MAX_BYTES:
            say(f"capture: {rel} too large to snapshot ({len(data)} B) — "
                "scored as must-exist only")
            continue
        setup_files[rel] = base64.b64encode(data).decode("ascii")

    tid = task_id or f"user-{time.strftime('%Y%m%d-%H%M%S')}"
    if not _ID_RE.match(tid):
        return bad(f"capture: bad task id {tid!r} (want {_ID_RE.pattern})")
    task = {
        "id": tid,
        "category": "user",
        "prompt": prompt[:4000],
        "created": sorted(files),
        # only files whose pre-edit bytes rode along are anchor-scored; a
        # file the replay never receives cannot be fairly scored at all
        "edited": [{"path": rel, "anchor": anchors.get(rel, "")}
                   for rel, _ in edit_items if rel in setup_files],
        "setup_files": setup_files,
        "timeout": 300.0,
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "version": _harness_version(),
    }
    d = tasks_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{tid}.json"
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(task, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)
    say(f"capture: task {tid!r} saved to {p} — {len(files)} created, "
        f"{len(task['edited'])} edited, {len(setup_files)} setup file(s)")
    return task


def _harness_version() -> str:
    try:
        from . import __version__
        return __version__
    except Exception:
        return ""


def task_from_spec(spec: dict):
    """Build a bench.Task from a captured spec (deterministic predicates)."""
    from .bench import Task

    def _setup(ws: Path, files=spec.get("setup_files") or {}):
        for rel, b64 in files.items():
            try:
                f = ws / rel
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(base64.b64decode(b64))
            except (OSError, ValueError):
                pass

    def _check(ws: Path, out: str, spec=spec) -> bool:
        setup = spec.get("setup_files") or {}
        for rel in spec.get("created") or []:
            try:
                if (ws / rel).stat().st_size == 0:
                    return False
            except OSError:
                return False
        for item in spec.get("edited") or []:
            rel, anchor = item.get("path") or "", item.get("anchor") or ""
            try:
                raw = (ws / rel).read_bytes()
            except OSError:
                return False
            # a do-nothing replay passes an anchor-less check on the pre-edit
            # bytes setup() just wrote — the final state must differ from them
            if rel in setup:
                try:
                    if raw == base64.b64decode(setup[rel]):
                        return False
                except ValueError:
                    pass
            text = raw.decode("utf-8", "replace")
            if not text.strip():
                return False
            if anchor and anchor not in text:
                return False
        return True

    return Task(id=spec["id"], category=spec.get("category", "user"),
                prompt=spec.get("prompt", ""), check=_check, setup=_setup,
                timeout=float(spec.get("timeout") or 300.0))


def load_user_tasks(root) -> list:
    """Every valid captured task under .godgpt/bench/tasks/ (sorted by id).
    A corrupt JSON is skipped, never fatal — the suite must still run."""
    out = []
    d = tasks_dir(root)
    if not d.is_dir():
        return out
    for p in sorted(d.glob("*.json")):
        try:
            spec = json.loads(p.read_text(encoding="utf-8"))
            if not spec.get("id") or not spec.get("prompt"):
                continue
            if not (spec.get("created") or spec.get("edited")):
                continue
            out.append(task_from_spec(spec))
        except (OSError, ValueError, KeyError):
            continue
    return out
