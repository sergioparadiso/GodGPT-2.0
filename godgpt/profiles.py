"""Settings profiles: named copies of the Settings page, picked per project.

They live in ~/.godgpt/profiles.json, next to the user config, because a
profile may hold API keys:

    {"profiles": {"Local": {"model": ..., "base_url": ..., ...}},
     "used":     {"<project folder>": "Local"}}

Using a profile COPIES it into the project: every value is written to the
project's godgpt.json (so a later change of the global settings does not move
the project), its keys go to the user file under project_secrets. Changing the
profile afterwards does not touch the projects that were set up from it.
"""
from __future__ import annotations

import copy
import os
import types

from .config import MANAGED_KEYS, trust_key, user_file

# not on the Settings page: the rules of one project, its own departments, and
# the twin of num_ctx
# free_*: the free pool's keys/order belong to the user, not to a profile (using
# a profile never touches them)
KEYS = tuple(k for k in MANAGED_KEYS if k not in ("allowed_tools", "worker_roles", "context",
                                                  "free_keys", "free_accounts", "free_order",
                                                  "free_exclude"))
_FORCED = ("env", "cli")

# built in, never stored in profiles.json: the free hosted pool (free_router.py)
FREE_NAME = "Free (auto-switch)"
FREE_PROFILE = {"provider": "free", "base_url": "", "model": "auto", "tool_mode": "auto", "vision": False}


def _is_free(name) -> bool:
    return " ".join(str(name or "").split()).lower() == FREE_NAME.lower()


def _with_builtin(d: dict) -> dict:
    """d with the built-in profile in front (a stored one of that name is ignored)."""
    prof = {FREE_NAME: dict(FREE_PROFILE)}
    prof.update({n: p for n, p in d["profiles"].items() if not _is_free(n)})
    return dict(d, profiles=prof)


def _path() -> str:
    uf = user_file()
    if uf is None:
        raise ValueError("no home directory: profiles cannot be stored")
    return str(uf.parent / "profiles.json")


def _read(strict: bool = True, errors: list | None = None) -> dict:
    """strict: a damaged file raises (it is set aside as .corrupt.bak).
    Not strict (GET /api/config): the file is never moved; a damage message
    goes to `errors` and the profiles read as empty."""
    from .serve_cmds import _load_config_for_merge
    path = None
    try:
        path = _path()
        d = _load_config_for_merge(path, quarantine=strict)
    except ValueError as e:
        if strict:
            raise
        if errors is not None and path is not None:
            errors.append(str(e))
        d = {}
    prof = d.get("profiles") if isinstance(d.get("profiles"), dict) else {}
    used = d.get("used") if isinstance(d.get("used"), dict) else {}
    return dict(d, profiles={str(n): p for n, p in prof.items() if isinstance(p, dict)},
                used=dict(used))


def _write(d: dict) -> None:
    from .serve_cmds import _write_json
    _write_json(_path(), d)


def _find(d: dict, name: str) -> str:
    """The stored spelling of a name ('' = no such profile)."""
    low = str(name or "").strip().lower()
    return next((n for n in d["profiles"] if n.lower() == low), "")


_LAST = (None, None)     # ((path, mtime_ns, size), profiles.json as read): endpoint() runs every step


def _peek() -> dict:
    """profiles.json for a read-only lookup: re-read only when the file changed,
    never moved. While it cannot be read, the last good copy of it counts."""
    global _LAST
    try:
        path = _path()
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
    except (OSError, ValueError):
        return {"profiles": {}, "used": {}}
    last_key, last = _LAST
    if last_key == key:
        return last
    errs: list = []
    try:
        d = _read(strict=False, errors=errs)
    except OSError as e:
        d, errs = {"profiles": {}, "used": {}}, [str(e)]
    if errs:
        return last if last_key and last_key[0] == path else d
    _LAST = (key, d)
    return d


def stored_name(name) -> str:
    """The stored spelling of a profile name, built-in included ('' = none)."""
    return _find(_with_builtin(_peek()), name)


def endpoint(name, cfg):
    """The Endpoint profile `name` describes, its own api_key included, or None
    when there is no such profile. Read only: neither the project nor the
    profile changes. context 0 = the profile does not set one."""
    from .config import _coerce_ep, origin_of
    d = _with_builtin(_peek())
    p = d["profiles"].get(_find(d, name))
    if p is None:
        return None
    ep = cfg.endpoint_for("default")
    proj_url, proj_key = ep.base_url, ep.api_key
    vals = {"tool_mode": "auto", "vision": False}
    vals.update({k: p[k] for k in ("provider", "base_url", "model", "tool_mode", "vision")
                 if p.get(k) is not None})
    vals["context"] = p.get("num_ctx") or 0
    for k, v in _coerce_ep(vals).items():
        setattr(ep, k, v)
    ep.api_key = str(p.get("api_key") or "")
    # save() leaves out a key that came from the environment: it is still the
    # project's live key, and may go to the project's own server only
    if "api_key" not in p and ep.base_url and proj_url and origin_of(ep.base_url) == origin_of(proj_url):
        ep.api_key = proj_key
    return ep


def _snapshot(cfg, safety) -> dict:
    from .serve_cmds import _managed_values
    v = _managed_values(cfg, safety)
    out = {k: v[k] for k in KEYS if k in v}
    if (getattr(cfg, "_layers", None) or {}).get("api_key") in _FORCED:
        out.pop("api_key", None)        # a key from the environment stays there
    out["roles"] = {n: r for n, r in (out.get("roles") or {}).items() if isinstance(r, dict)}
    return out


def _norm(d: dict, keys) -> dict:
    """Comparable form: what the values mean, not how they are written."""
    top = str(d.get("api_key") or "")
    out = {}
    for k in keys:
        v = d.get(k)
        if k == "api_key":
            v = top
        elif k == "roles":
            v = {n: dict({f: str(x) for f, x in r.items()}, api_key=str(r.get("api_key", top) or ""))
                 for n, r in (v or {}).items() if isinstance(r, dict)}
        elif k == "mcp_servers":
            v = {n: (e.get("command"), list(e.get("args") or []), dict(e.get("env") or {}),
                     bool(e.get("enabled", True)))
                 for n, e in (v or {}).items() if isinstance(e, dict)}
        out[k] = v
    return out


def _matches(cfg, safety, prof: dict) -> bool:
    lay = getattr(cfg, "_layers", None) or {}
    keys = [k for k in KEYS if (k in prof or k == "api_key") and lay.get(k) not in _FORCED]
    return _norm(_snapshot(cfg, safety), keys) == _norm(prof, keys)


def _own_keys(cfg, errors: list | None = None) -> list:
    """Settings this project decides itself (file or stored keys). A read
    only: a damaged project file is never moved (quarantine=False); its
    message goes to `errors` when given."""
    lay = getattr(cfg, "_layers", None) or {}
    where = "project" if getattr(cfg, "_project_file", "") else "config"
    own = [k for k in KEYS if lay.get(k) == where]
    from .serve_cmds import _load_config_for_merge
    pf = str(getattr(cfg, "_project_file", "") or "")
    if pf and os.path.isfile(pf):       # also what env/CLI or the trust rules hide
        try:
            p = _load_config_for_merge(pf, quarantine=False)
            own += [k for k in KEYS if k in p and k not in own]
        except ValueError as e:
            if errors is not None:
                errors.append(str(e))
    return own


def payload(ctx) -> dict:
    """For GET /api/config: the list (never a key), which one this project uses,
    whether it was changed since, and whether the project has settings that no
    profile holds (using another profile would lose them)."""
    errs: list = []
    d = _read(strict=False, errors=errs)
    rows = [{"name": n, "model": str(p.get("model") or ""), "base_url": str(p.get("base_url") or ""),
             "provider": str(p.get("provider") or ""), "safety": str(p.get("safety") or "")}
            for n, p in sorted(d["profiles"].items(), key=lambda t: t[0].lower()) if not _is_free(n)]
    rows.insert(0, {"name": FREE_NAME, "model": "auto", "base_url": "", "provider": "free",
                    "safety": "", "builtin": True})
    d = _with_builtin(d)
    own = bool(_own_keys(ctx.cfg, errors=errs))
    used = _find(d, d["used"].get(trust_key(ctx.root), "")) if own else ""
    same = [n for n, p in d["profiles"].items() if own and _matches(ctx.cfg, ctx.safety, p)]
    name = used if used in same or not same else same[0]
    out = {"profiles": rows, "profile": name, "profile_modified": bool(name) and name not in same,
           "profile_unsaved": own and not same}
    if errs:    # damaged godgpt.json / profiles.json: say so, never move it
        out["config_error"] = "; ".join(errs)
    return out


def save(ctx, name: str, values: dict | None = None) -> str:
    """Store the current settings, with the page's unsaved edits (`values`, a
    POST /api/config body) on top, as profile `name`. The live config stays."""
    from .serve_cmds import _apply_config
    name = " ".join(str(name or "").split())
    if not name or len(name) > 60 or not name.isprintable():
        raise ValueError("give the profile a name of up to 60 characters")
    if _is_free(name):
        raise ValueError(f"{FREE_NAME!r} is built in: save under another name")
    d = _read()
    tmp = types.SimpleNamespace(cfg=copy.deepcopy(ctx.cfg), safety=ctx.safety)
    values = {k: v for k, v in (values or {}).items() if k in KEYS}
    if values:
        _apply_config(tmp, values)      # same checks as Save & apply
    prof = _snapshot(tmp.cfg, tmp.safety)
    if values.get("api_key"):
        prof["api_key"] = str(values["api_key"])
    name = _find(d, name) or name
    d["profiles"][name] = prof
    if not values and _own_keys(ctx.cfg):
        d["used"][trust_key(ctx.root)] = name
    _write(d)
    return name


def create_from_preset(name: str, prof: dict) -> str:
    """A new profile from a provider preset (providers.to_profile), stored the
    way save() stores one, key included. A taken name gets ' 2', ' 3', ..."""
    base = " ".join(str(name or "").split())
    if not base or len(base) > 56 or not base.isprintable():
        raise ValueError("give the profile a name of up to 56 characters")
    d = _read()
    name, n = base, 2
    while _find(d, name) or _is_free(name):
        name, n = f"{base} {n}", n + 1
    d["profiles"][name] = {k: v for k, v in (prof or {}).items()
                           if k in KEYS and not (k == "num_ctx" and not v)}
    _write(d)
    return name


def delete(ctx, name: str) -> str:
    if _is_free(name):
        raise ValueError(f"{FREE_NAME!r} is built in and cannot be deleted")
    d = _read()
    found = _find(d, name)
    if not found:
        raise ValueError(f"no profile named {name!r}")
    d["profiles"].pop(found)
    d["used"] = {k: v for k, v in d["used"].items() if v != found}
    _write(d)
    return found


def use(ctx, name: str) -> dict:
    """Set this project up from a profile; name '' = follow the global settings
    again. Returns the save report (serve_cmds._persist_scoped)."""
    from .serve_cmds import _apply_config, _managed_values, _persist_scoped, _relayer
    cfg = ctx.cfg
    d = _with_builtin(_read())           # the built-in Free profile resolves too
    found = _find(d, name) if name else ""
    if name and not found:
        raise ValueError(f"no profile named {name!r}")
    layered = bool(getattr(cfg, "_project_file", "")) and hasattr(cfg, "_layers")
    if not layered and not getattr(cfg, "_config_file", ""):
        raise ValueError("this server was started without config files: nowhere to save to")
    if not found and not layered:
        raise ValueError("started with --config: there are no global settings to go back to")
    prof = copy.deepcopy(d["profiles"][found]) if found else {}
    body = {k: v for k, v in prof.items() if k in KEYS and k != "api_key"}
    if found:       # refuse a hand-edited, broken profile before anything changes
        _apply_config(types.SimpleNamespace(cfg=copy.deepcopy(cfg), safety=ctx.safety), dict(body))
    _relayer(ctx, safety=True)          # from what the files say, not a session's /model or /yes
    before = _managed_values(cfg, ctx.safety)
    try:
        if found:
            _apply_config(ctx, body)
            cfg.endpoint.api_key = key = str(prof.get("api_key") or "")
            if "roles" in body:
                # exactly the profile's keys: "absent = keep" is for the page. A role
                # without one uses the profile's main key (or none), never the global role's
                cfg.roles = {n: dict({k: str(v) for k, v in r.items()},
                                     api_key=str(r.get("api_key", key) or ""))
                             for n, r in body["roles"].items()}
            rep = _persist_scoped(ctx, "project" if layered else None, before, [],
                                  pin=set(body) | {"api_key"} | ({"context"} if "num_ctx" in body else set()))
        else:
            rep = _persist_scoped(ctx, "project", before, _own_keys(cfg) + ["context", "api_key"])
    except Exception:
        _relayer(ctx, safety=True)      # nothing half-applied stays live
        raise
    if getattr(ctx, "clear_provider_cache", None):
        ctx.clear_provider_cache()
    tk = trust_key(ctx.root)
    if d["used"].get(tk, "") != found:
        d = _read()
        d["used"].pop(tk, None)
        if found:
            d["used"][tk] = found
        _write(d)
    return rep


def command(ctx, rest: str) -> str:
    """/profile in the chat and the REPL."""
    word, _, name = rest.strip().partition(" ")
    word, name = word.lower(), name.strip()
    info = payload(ctx)
    if not word or word == "list":
        rows = [f"{'*' if p['name'] == info['profile'] else ' '} {p['name']}: "
                + ("free hosted models, auto-switching (built-in)" if p.get("builtin")
                   else f"{p['model'] or 'server default model'} @ {p['base_url']}")
                + (" (changed since)" if p["name"] == info["profile"] and info["profile_modified"] else "")
                for p in info["profiles"]]
        return ("\n".join(rows) or "no profiles yet") + \
            "\n/profile save <name> · /profile use <name> · /profile global · /profile delete <name>"
    if word == "save" and name:
        return f"saved profile {save(ctx, name)!r}"
    if word == "delete" and name:
        return f"deleted profile {delete(ctx, name)!r}"
    force = word.endswith("!")
    if word.rstrip("!") == "global" or (word.rstrip("!") == "use" and name):
        name = "" if word.startswith("global") else name
        if name and not any(p["name"].lower() == name.lower() for p in info["profiles"]):
            return f"no profile named {name!r} (/profile lists them)"
        if info["profile_unsaved"] and not force:
            return ("this project's settings are not saved in any profile and would be replaced. "
                    "Keep them with /profile save <name>, or go ahead with /profile "
                    + (f"use! {name}" if name else "global!"))
        use(ctx, name)
        ep = ctx.cfg.endpoint
        return ((f"this project now uses profile {name!r}" if name
                 else "this project now follows the global settings")
                + f": {ep.model or 'server default model'} @ {ep.base_url}, safety {ctx.safety}")
    return "usage: /profile [save|use|delete <name>] · /profile global"
