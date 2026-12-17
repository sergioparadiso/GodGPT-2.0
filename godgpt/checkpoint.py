"""Checkpoints: rewind the file edits of the last turn.

Claude Code's /rewind, scoped down to what a local harness can do honestly:
before every write_file/edit_file the previous bytes of that file are copied
to <root>/.godgpt/ckpt/<turn>/<relpath>. One turn = one directory, so /undo
restores exactly the files one agent turn touched — no shadow git repo, no
background daemons.

Turn boundaries come from the agent loop (ctx.ckpt.begin_turn(n)); when no
agent is driving (tests, tools called directly) snapshots land in a shared
"default" turn instead of being lost. The last _KEEP turns are kept; older
directories are pruned. Everything is best-effort: a failed snapshot must
never fail the write itself.
"""
from __future__ import annotations

import os
import shutil
import threading
import time as _t
import weakref as _weakref
from pathlib import Path

_KEEP = 10
_EDIT_SLACK_S = 2.0     # live mtime this far past the agent's last write = someone else edited it
_ORPHAN_S = 86400.0     # a generation without a .live is dropped once this old
_LOCK = threading.Lock()
_LIVE_GENS: set[str] = set()   # generations owned by a live Turnbook (parallel
                               # chats share the ckpt dir — prune must not eat
                               # another chat's checkpoints)


def _pid_alive(pid: int) -> bool:
    """Is this pid still running (any process, not just ours)?"""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if h:
            ctypes.windll.kernel32.CloseHandle(h)
            return True
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False

# ctx-keyed (id(ctx)) would leak; store the counter on the Ctx itself.


def _gen_pid(gdir: Path) -> int:
    """The pid recorded in a generation dir's .live file (-1 = unreadable)."""
    try:
        return int((gdir / ".live").read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return -1


def _mark_dead(gdir: Path) -> None:
    """Tell any process's prune() that this generation is finished with:
    .live := 'dead' is the explicit dead-by-owner marker ('-1' would be
    ambiguous with the unreadable sentinel). Best-effort only; never creates
    the directory — a project folder deleted meanwhile must stay deleted."""
    try:
        (gdir / ".live").write_text("dead", encoding="ascii")
    except OSError:
        pass


def _gen_dead(gdir: Path) -> bool:
    """True ONLY when the gen's .live explicitly says 'dead' (unambiguous —
    unreadable/garbage .live must never be treated as dead)."""
    try:
        return (gdir / ".live").read_text(encoding="ascii").strip() == "dead"
    except (OSError, ValueError):       # ValueError: non-ascii garbage
        return False


def _gen_orphan(gdir: Path) -> bool:
    """True for a generation with NO .live at all that has been quiet for a day
    (made before .live existed, or its claim never got written). Missing only:
    an unreadable .live still means 'owner unknown — assume alive'."""
    try:
        (gdir / ".live").stat()
        return False
    except FileNotFoundError:
        pass
    except OSError:
        return False
    try:
        newest = max([gdir.stat().st_mtime]
                     + [d.stat().st_mtime for d in gdir.iterdir()])
    except OSError:
        return False
    return _t.time() - newest > _ORPHAN_S


def _finalize_book(gen: str, gdir: Path) -> None:
    """weakref finalizer for a dropped Turnbook: free the in-process claim and
    mark the generation dead on disk so prune() can delete it."""
    _LIVE_GENS.discard(gen)
    _mark_dead(gdir)


class Turnbook:
    """Per-session checkpoint bookkeeping (one per Ctx)."""

    def __init__(self, root: Path):
        self.dir = Path(root) / ".godgpt" / "ckpt"
        # One session gets one generation directory. Turn numbers restart at
        # 1 every session, so without this a new session's turn 3 would write
        # into the OLD session's ckpt/3/ — and /undo would then delete or
        # restore files that session never touched (data loss).
        with _LOCK:
            while True:
                self.gen = f"g{int(_t.time() * 1000) % 10**15}"
                if self.gen not in _LIVE_GENS:
                    _LIVE_GENS.add(self.gen)
                    break
                _t.sleep(0.001)
        # a rebuilt book (root change) must not keep its gen reserved forever.
        # The on-disk .live holds the SERVE process's pid, which stays alive
        # long after this chat's book is gone — so also mark the gen dead on
        # disk; prune() deletes dead-marked gens instead of skipping them.
        # (plain values, NOT a bound method: that would keep self alive)
        _weakref.finalize(self, _finalize_book, self.gen, self.dir / self.gen)
        try:   # cross-process claim: prune() reads this pid before deleting
            gdir = self.dir / self.gen
            gdir.mkdir(parents=True, exist_ok=True)
            try:
                (gdir / ".live").write_text(str(os.getpid()), encoding="ascii")
            except OSError:
                # a missing .live makes prune() treat this gen as ownerless and
                # rmtree a live session's turns — one retry before giving up
                _t.sleep(0.05)
                (gdir / ".live").write_text(str(os.getpid()), encoding="ascii")
        except OSError:
            pass
        self.turn = "default"
        self.turn_n = 0
        self.touched: dict[str, bool] = {}   # rel path -> existed before this turn
        # rel path -> wall time of the agent's LAST write to it (snapshot() runs
        # right before every write): a live mtime well past it means the user or
        # another program edited the file afterwards — rewind must not clobber it
        self.last_write: dict[str, float] = {}
        self._warned: set = set()            # (turn, rel) already reported as kept

    def begin_turn(self):
        with _LOCK:
            self.turn_n += 1
            self.turn = str(self.turn_n)
            self.touched = {}
        self.prune()

    def _tdir(self, turn) -> Path:
        return self.dir / self.gen / str(turn)

    def snapshot(self, path: Path, root: Path) -> None:
        """Copy the pre-edit bytes of `path` into this turn's directory."""
        try:
            root = Path(root)
            rel = path.resolve().relative_to(root).as_posix()
            if not rel or rel.startswith(".."):
                return
            with _LOCK:
                self.last_write[rel] = _t.time()
                turn = self.turn
                first = rel not in self.touched
                existed = path.is_file()
                if first:
                    self.touched[rel] = existed
            if not first:
                return              # already saved this turn
            marker = dst = None
            try:
                if not existed:
                    # file CREATED this turn: a .new marker records that /undo
                    # must delete it (markers live on disk so a turn reset
                    # can't forget)
                    marker = self._tdir(turn) / ".new" / rel
                    marker.parent.mkdir(parents=True, exist_ok=True)
                    marker.touch()
                    return
                dst = self._tdir(turn) / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, dst)
            except Exception:
                # a failed snapshot must not be recorded as done: roll the
                # touched entry (and any half-written copy or .new marker) back
                # so the next edit retries, and /undo can never restore a
                # truncated copy over the real file
                with _LOCK:
                    self.touched.pop(rel, None)
                for half in (marker, dst):
                    if half is not None:
                        try:
                            half.unlink(missing_ok=True)
                        except OSError:
                            pass
        except Exception:
            pass                    # a missing checkpoint must never block a write

    def undo(self, root: Path) -> str:
        """Restore the last non-empty turn: overwrite files with the saved
        bytes, delete files the turn created (.new markers). Returns a summary."""
        with _LOCK:
            turns = self._turn_dirs()
            if not turns:
                return "nothing to undo (no checkpoints)"
            return self._rewind_locked(root, turns, turns[-1][0])

    def rewind(self, root: Path, turn: str) -> str:
        """Rewind the workspace to the START of turn N: every turn from the
        newest down to N is restored (snapshots applied newest-first, so a
        file edited in several turns lands on its pre-turn-N bytes). Turns
        older than N keep their checkpoints; N and newer are consumed."""
        with _LOCK:
            turns = self._turn_dirs()
            try:
                target = int(turn)
            except ValueError:
                return f"usage: /rewind <turn number> (see /rewind with no argument)"
            names = [name for name, _ in turns if name.isdigit()]
            if str(target) not in names:
                have = ", ".join(names) or "(none left)"
                return f"no checkpoint for turn {turn} — kept turns: {have}"
            return self._rewind_locked(root, turns, str(target))

    def turns_summary(self) -> str:
        """What /rewind can go back to: one line per kept turn."""
        with _LOCK:
            turns = self._turn_dirs()
        if not turns:
            return "no checkpoints (nothing to rewind to)"
        lines = []
        for name, tdir in turns:
            newdir = tdir / ".new"
            created = len([f for f in newdir.rglob("*")
                           if f.is_file()]) if newdir.is_dir() else 0
            edited = len([f for f in tdir.rglob("*")
                          if f.is_file() and newdir not in f.parents])
            lines.append(f"turn {name}: {edited} edited, {created} created")
        return "\n".join(lines)

    def _rewind_locked(self, root: Path, turns: list, target: str) -> str:
        """Shared body of undo/rewind: restore every turn from the newest
        down to `target` inclusive, newest first (the caller holds _LOCK)."""
        idx = next((i for i, (name, _) in enumerate(turns) if name == target), None)
        if idx is None:
            return f"nothing to undo (turn {target} has no file snapshots)"
        restored, deleted, failed, undone, kept = [], [], [], [], []
        skip: set = set()   # rel paths changed after the agent's last write
        for name, tdir in reversed(turns[idx:]):
            newdir = tdir / ".new"
            created = [f.relative_to(newdir).as_posix()
                       for f in newdir.rglob("*") if f.is_file()] if newdir.is_dir() else []
            files = [f for f in sorted(tdir.rglob("*"))
                     if f.is_file() and newdir not in f.parents]
            if not files and not created:
                continue
            turn_kept = False
            consumed = []       # snapshot files/markers this turn actually applied
            for rel in created:
                victim = Path(root) / rel
                if rel in skip or self._edited_after(rel, victim, name):
                    skip.add(rel)
                    kept.append(rel)
                    turn_kept = True
                    continue
                try:
                    if victim.is_file():
                        victim.unlink()
                        deleted.append(rel)
                    consumed.append(newdir / rel)
                except OSError:
                    pass
            for f in files:
                rel = f.relative_to(tdir).as_posix()
                target_p = Path(root) / rel
                if rel in skip or self._edited_after(rel, target_p, name):
                    # edited after the agent's last write: copying the stale
                    # snapshot back would silently lose that edit (and so would
                    # every older snapshot of it), so keep it and say so
                    skip.add(rel)
                    kept.append(rel)
                    turn_kept = True
                    continue
                try:
                    # Windows: a file locked by the editor/AV must not abort
                    # the whole rewind after earlier files were already restored
                    target_p.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(f, target_p)
                    restored.append(rel)
                    consumed.append(f)
                except OSError as e:
                    failed.append(f"{rel} ({e.strerror or e})")
            if failed:
                pass                # keep it if restores failed, so retry works
            elif not turn_kept:
                shutil.rmtree(tdir, ignore_errors=True)
            else:
                # keep only the kept files' snapshots: repeating the undo then
                # offers exactly those (and overwrites them, as the result warns)
                for p in consumed:
                    try:
                        p.unlink()
                    except OSError:
                        pass
            undone.append(name)
        self.touched = {}
        if not undone:
            return f"nothing to undo (turn {target} has no file snapshots)"
        out = (f"rewound turns {', '.join(undone)}: restored {len(restored)} file(s)"
               if len(undone) > 1 else
               f"undid turn {undone[0]}: restored {len(restored)} file(s)")
        if deleted:
            out += f", deleted {len(deleted)} created file(s)"
        if failed:
            out += f"; COULD NOT restore: {', '.join(failed[:6])}"
        if kept:
            ks = sorted(set(kept))
            out += (f"; KEPT {len(ks)} file(s) changed after the agent's last edit "
                    f"(undo again to overwrite them): {', '.join(ks[:6])}")
        return out + ": " + ", ".join((restored + deleted)[:12])

    def _edited_after(self, rel: str, p: Path, turn: str) -> bool:
        # True when the live file changed after the agent's last write to it.
        # Reported once per (turn, rel): repeating the undo overwrites it.
        when = self.last_write.get(rel)
        if when is None or (turn, rel) in self._warned:
            return False
        try:
            mtime = p.stat().st_mtime
        except OSError:
            return False
        if mtime <= when + _EDIT_SLACK_S:
            return False
        self._warned.add((turn, rel))
        return True

    def _turn_dirs(self) -> list:
        gdir = self.dir / self.gen
        if not gdir.is_dir():
            return []
        out = []
        for d in gdir.iterdir():
            if not d.is_dir():
                continue
            try:
                key = int(d.name)
            except ValueError:
                key = -1            # "default" sorts before numbered turns
            out.append((d.name, d, key, d.stat().st_mtime))
        out.sort(key=lambda t: (t[2], t[3]))
        return [(name, d) for name, d, _, _ in out]

    def prune(self):
        try:
            # enumeration AND deletion under _LOCK: undo/rewind hold the same
            # lock while copying from these dirs, so a turn dir can never be
            # rmtree'd out from under a concurrent /undo.
            with _LOCK:
                turns = self._turn_dirs()
                for name, d in turns[:-_KEEP]:
                    shutil.rmtree(d, ignore_errors=True)
                # old sessions' generation dirs: /undo can never reach them, and
                # they may hold stale .new markers — delete on sight, but never a
                # generation a live chat owns. _LIVE_GENS only covers THIS process,
                # so each gen also carries a .live file with its writer's pid: a
                # CLI session must not rmtree the serve process's in-flight turns.
                # A gen whose .live says 'dead' was finalized by its own owner
                # (weakref) — delete it even though the writer pid may still be
                # alive (e.g. the serve process hosting a closed side chat).
                live = set(_LIVE_GENS) | {self.gen}
                for d in self.dir.iterdir() if self.dir.is_dir() else []:
                    if not d.is_dir() or d.name in live:
                        continue
                    if _gen_dead(d) or _gen_orphan(d):
                        shutil.rmtree(d, ignore_errors=True)
                        continue
                    pid = _gen_pid(d)
                    if pid == -1:
                        continue        # .live unreadable: owner unknown — assume alive
                    if _pid_alive(pid):
                        continue        # another PROCESS is writing here
                    shutil.rmtree(d, ignore_errors=True)
        except Exception:
            pass


def get_book(ctx) -> Turnbook:
    book = getattr(ctx, "_ckpt", None)
    if book is None or Path(book.dir).parent != Path(ctx.root) / ".godgpt":
        book = Turnbook(Path(ctx.root))
        ctx._ckpt = book
    return book
