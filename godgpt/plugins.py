"""Tool plugins: third-party tools in the same registry (the roadmap's
"MCP-style tool plugins", kept dependency-free).

Drop a Python file in <root>/.godgpt/plugins/ (or ~/.godgpt/plugins/ for every
project) that exposes a TOOLS list:

    # .godgpt/plugins/weather.py
    def weather(args, ctx):
        return f"sunny in {args.get('city', 'here')}"

    TOOLS = [Tool("weather", "Get the weather",
                  {"type": "object",
                   "properties": {"city": {"type": "string"}},
                   "required": []}, weather, "read")]

`Tool` is injected into the module namespace, so the import above is optional.
Levels work as everywhere: "read" runs free, "write"/"shell"/"media" go through
the approval policy — a plugin cannot smuggle itself past the gate.

TRUST: a plugin is arbitrary Python and runs at import time. The ones in
~/.godgpt/plugins/ are yours; the ones a project folder brings are not even
imported until you trust that folder (/trust, see config.folder_trusted).
Set "plugins": false in godgpt.json to disable the loader entirely.

A plugin that raises on import is skipped with a note; it can never break a run.
Parsed modules are cached by (path, mtime, size) so worker forks cost nothing.
"""
from __future__ import annotations

import importlib.util
import sys
import threading
from pathlib import Path

_LOCK = threading.Lock()
_CACHE: dict[str, tuple[tuple, list]] = {}   # path -> (stamp, [Tool])
# errors keyed by plugin FILE, not a global list: parallel chats each call
# load_into and a reset-on-load used to erase another chat's diagnostics
_ERRORS: dict[str, list[str]] = {}


def _dirs(root) -> list[Path]:
    """The plugin folders that may be loaded."""
    from .config import folder_trusted
    out = []
    try:
        out.append(Path.home() / ".godgpt" / "plugins")
    except Exception:
        pass
    mine = Path(root) / ".godgpt" / "plugins"
    if mine not in out and folder_trusted(root):
        out.append(mine)
    return [d for d in out if d.is_dir()]


def _load_file(path: Path) -> list:
    """Import one plugin file and return its Tool list (cached by mtime)."""
    try:
        st = path.stat()
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        return []
    key = str(path)
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and hit[0] == stamp:
            return hit[1]
    from .tools import Tool
    tools: list = []
    errs_local: list[str] = []
    modname = f"godgpt_plugin_{path.stem}".replace("-", "_")
    try:
        spec = importlib.util.spec_from_file_location(modname, path)
        mod = importlib.util.module_from_spec(spec)
        mod.Tool = Tool                      # convenience: no import needed
        # register before exec: @dataclass (and typing.get_type_hints) resolve
        # string annotations via sys.modules[cls.__module__]
        sys.modules[modname] = mod
        spec.loader.exec_module(mod)         # arbitrary code runs here (by design)
        raw = getattr(mod, "TOOLS", None) or []
        if isinstance(raw, Tool):
            raw = [raw]
        for t in raw:
            # validate the shape, not just the name: a Tool with params=None
            # or a non-str description lands in registry.schemas() and makes
            # EVERY later provider request 400 — one bad plugin would poison
            # the whole run instead of just losing its own tool
            if not isinstance(t, Tool) or not str(t.name or "").strip():
                continue
            if not isinstance(t.params, dict) or t.params.get("type") != "object":
                errs_local.append(f"{path.name}: tool {t.name!r} has an invalid "
                                  f"params schema (need a dict with type:'object') — skipped")
                continue
            if not isinstance(t.description, str) or not callable(t.fn):
                errs_local.append(f"{path.name}: tool {t.name!r} needs a str "
                                  f"description and a callable fn — skipped")
                continue
            tools.append(t)
    except Exception as e:
        sys.modules.pop(modname, None)
        errs_local.append(f"{path.name}: {type(e).__name__}: {e}")
        tools = []
    with _LOCK:
        _CACHE[key] = (stamp, tools)
        _ERRORS[key] = errs_local     # replace, never reset globally: a
    return tools                      # parallel chat must not erase ours


def load_into(registry, root) -> list[str]:
    """Register every plugin tool that does not shadow a built-in. Returns the
    names added; problems land in last_errors(root)."""
    try:
        if getattr(registry, "_plugins_done", False):
            return []
        registry._plugins_done = True
    except Exception:
        pass
    added: list[str] = []
    seen: set[str] = set()
    for d in _dirs(root):
        try:
            files = sorted(d.glob("*.py"))
        except OSError:
            continue
        for fp in files:
            for t in _load_file(fp):
                if t.name in registry.tools or t.name in seen:
                    with _LOCK:
                        _ERRORS.setdefault(str(fp), []).append(
                            f"{fp.name}: tool {t.name!r} ignored (name already taken)")
                    continue
                seen.add(t.name)
                registry.tools[t.name] = t
                added.append(t.name)
    return added


def last_errors(root=None) -> list[str]:
    """Diagnostics for the plugin files under root (all files when root is
    None). Per-file store, so parallel chats never erase each other's."""
    with _LOCK:
        if root is None:
            return [e for errs in _ERRORS.values() for e in errs]
        keys = {str(fp) for d in _dirs(root) for fp in sorted(d.glob("*.py"))}
        return [e for k, errs in _ERRORS.items() if k in keys for e in errs]


def status(root) -> dict:
    """For /plugins: what is on disk and whether it loaded."""
    files = []
    for d in _dirs(root):
        try:
            files += sorted(d.glob("*.py"))
        except OSError:
            pass
    return {"dirs": [str(d) for d in _dirs(root)],
            "files": [f.name for f in files],
            "loaded": len(_CACHE),
            "errors": last_errors(root)}
