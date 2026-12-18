"""Per-agent stamping of UI events (worker identity on the SSE stream).

Workers forked by the task tool share the chat's one UI object. StampUI wraps
that UI for one worker: every method called through it runs with _EMIT.agent
set (thread-local, on the CALLING thread, so tool thread pools and shell
reader threads are stamped too) to the worker's identity
{"id", "uid", "role", "label", "parent"}. ServeUI._broadcast adds it to the payload
as "agent"; ServeUI.final turns a worker's final into "agent_final" instead
of the chat's "done". Other UIs never read _EMIT, so the CLI is unaffected.

Chat-wide STATUS frames are the exception: ServeUI._broadcast never stamps the
swarm 'batch' frame (it describes the whole fan-out, not one worker) nor the
'mcp' frame (it describes the server process). A worker calling
ui.batch_progress() through this proxy therefore gets no "agent" key.
"""
from __future__ import annotations

import threading

_EMIT = threading.local()


def result_line(text, limit: int = 300) -> str:
    """First meaningful line of a final report / error text (hub 'result')."""
    for ln in str(text or "").splitlines():
        s = ln.strip().strip("#*>-=` ").strip()
        if s:
            return s[:limit]
    return ""


def hub_mark(agent, **fields) -> None:
    """hub.update(agent.id, **fields) when the agent has a hub record.
    Timing/outcome bookkeeping (started/ended/result) must never break a run."""
    try:
        hub = getattr(getattr(agent, "ctx", None), "hub", None)
        aid = getattr(agent, "id", None)
        if hub is not None and aid is not None:
            hub.update(aid, **fields)
    except Exception:
        pass


def current_agent():
    """Identity dict of the worker whose UI call is running on this thread,
    or None (main agent / no stamped call in progress)."""
    return getattr(_EMIT, "agent", None)


class StampUI:
    """Transparent proxy over a UI: attribute reads and writes go to the
    wrapped UI; callables come back wrapped so the call runs stamped."""

    __slots__ = ("_inner", "_agent", "_told")

    def __init__(self, ui, agent: dict):
        # unwrap first: a manager's grand-workers carry THEIR id, never nested
        object.__setattr__(self, "_inner", getattr(ui, "_inner", ui))
        object.__setattr__(self, "_agent", dict(agent))
        # did this worker deliver its final? (subagent._run_marked)
        object.__setattr__(self, "_told", False)

    def __getattr__(self, name):
        val = getattr(self._inner, name)
        if not callable(val):
            return val
        agent = self._agent

        def stamped(*args, **kwargs):
            if name == "final":
                self._told = True
            prev = getattr(_EMIT, "agent", None)
            _EMIT.agent = agent
            try:
                return val(*args, **kwargs)
            finally:
                _EMIT.agent = prev
        stamped.__name__ = getattr(val, "__name__", name)
        stamped.__wrapped__ = val
        return stamped

    def __setattr__(self, name, value):
        if name in StampUI.__slots__:
            object.__setattr__(self, name, value)
        else:
            setattr(self._inner, name, value)

    def __delattr__(self, name):
        delattr(self._inner, name)

    def __repr__(self):
        return f"StampUI({self._inner!r}, agent={self._agent.get('id')!r})"
