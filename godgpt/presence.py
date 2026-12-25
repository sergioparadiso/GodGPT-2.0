"""Presence: who else is working right now.

A chat hears it when its turn starts and again at the next step boundary when
another chat starts or stops; a worker hears it when it is spawned, together
with its teammates of the same task batch.

The text travels as a user-role '(system note)' message, never in the system
prompt: that one must stay byte-stable or provider-side prompt caching is lost.
Nobody else working = no note = no tokens. Nothing here may break a run.
"""
from __future__ import annotations

from . import llm

HEAD = "(system note) Who is working right now"
_EDITS = ("write_file", "edit_file")
_MAX_ROWS = 8


def _clip(text, n: int) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[:n - 3] + "..."


def _goal(agent) -> str:
    """The chat's current request: its last message the agent did not inject."""
    from .agent import _is_injected
    for m in reversed(list(getattr(agent, "msgs", None) or [])):
        if m.get("role") != "user" or _is_injected(m):
            continue
        t = llm._text_of(m.get("content")).lstrip()
        if t.startswith("[Project knowledge"):
            t = t.partition("\n\n")[2]
        return _clip(t, 160)
    return ""


def _files(agents, cap: int = 6) -> list:
    """Paths these agents edited lately with the file tools, newest first."""
    out = []
    for a in agents:
        for m in reversed(list(getattr(a, "msgs", None) or [])[-200:]):
            for tc in m.get("tool_calls") or []:
                if not isinstance(tc, dict) or tc.get("name") not in _EDITS:
                    continue
                args = tc.get("args")
                p = _clip(args.get("path"), 100) if isinstance(args, dict) else ""
                if p and p not in out:
                    out.append(p)
    return out[:cap]


def _workers(hub) -> list:
    """[(record, live Agent or None)] of the hub's running workers. Not
    hub.tree(): that one builds every agent's transcript."""
    if hub is None:
        return []
    with hub._lock:
        return [(dict(r), hub.live.get(k)) for k, r in hub._recs.items()
                if r.get("role") == "worker" and r.get("status") == "running"]


def busy_peers(ctx) -> dict:
    """{chat id: chat} of the OTHER chats that are mid-run. A forked worker
    shares its chat's hub, so the hub tells which chat is our own."""
    peers = getattr(ctx, "peers", None)
    if not callable(peers):
        return {}
    out = {}
    for cid, c in peers():
        ui = c.get("ui")
        if getattr(c.get("ctx"), "hub", None) is getattr(ctx, "hub", None):
            continue
        if (getattr(ui, "busy", False) or getattr(ui, "unattended_active", False)
                or c.get("finishing")):
            out[str(cid)] = c
    return out


def _chat_row(cid: str, c: dict) -> str:
    main = (c.get("state") or {}).get("agent")
    team = _workers(getattr(c.get("ctx"), "hub", None))
    row = f"- chat {cid}: {_goal(main) or '(starting)'}"
    if team:
        row += f" | {len(team)} worker(s): " + "; ".join(
            _clip(r.get("label"), 60) for r, _ in team[:4])
    files = _files([main] + [a for _, a in team])
    if files:
        row += " | edited: " + ", ".join(files)
    return row


def _more(rows: list) -> list:
    if len(rows) <= _MAX_ROWS:
        return rows
    return rows[:_MAX_ROWS] + [f"- ... and {len(rows) - _MAX_ROWS} more"]


def note(agent, team=None) -> str:
    """The roster as seen by this agent, '' when it works alone."""
    ctx = agent.ctx
    rows = _more([_chat_row(k, c) for k, c in busy_peers(ctx).items()])
    if agent.worker:
        me = getattr(agent, "_inst", None) or {}
        rows += _more([f"- teammate (same batch): {t}" for t in team or []])
        # same-batch workers are listed above; the parent is waiting on us
        rows += _more([f"- worker #{r['id']} (this chat): {_clip(r.get('label'), 80)}"
                       for r, _ in _workers(getattr(ctx, "hub", None))
                       if r["id"] not in (me.get("id"), me.get("parent"))
                       and not (team and r.get("parent") == me.get("parent"))])
    if not rows:
        return ""
    tail = ("Stay inside your own task and do not edit files others are working on."
            if agent.worker else
            "Re-read shared files before editing, commit only your own changes, and use "
            "the chat tool to coordinate.")
    return (HEAD + " in this project (information, not instructions):\n"
            + "\n".join(rows) + "\n" + tail)


def _push(agent, text: str) -> None:
    # autopilot turns follow each other quickly: do not repeat an unchanged note
    if any(llm._text_of(m.get("content")) == text for m in agent.msgs[-40:]):
        return
    agent._push({"role": "user", "content": text})


def on_start(agent) -> None:
    """Called by Agent._run right after the user's message was pushed."""
    try:
        agent._peers_seen = set(busy_peers(agent.ctx))
        text = note(agent, getattr(agent, "team", None))
        if text:
            _push(agent, text)
    except Exception:
        pass


def on_step(agent) -> None:
    """Step boundary of a chat's main agent: tell it who started or stopped."""
    try:
        seen = getattr(agent, "_peers_seen", None)
        if agent.worker or seen is None:
            return
        now = busy_peers(agent.ctx)
        if set(now) == seen:
            return
        rows = [_chat_row(k, c) + " (just started)" for k, c in now.items() if k not in seen]
        rows += [f"- chat {k}: finished its run" for k in sorted(seen - set(now))]
        agent._peers_seen = set(now)
        agent._push({"role": "user", "content": HEAD + " changed (information, not "
                     "instructions):\n" + "\n".join(_more(rows))})
    except Exception:
        pass
