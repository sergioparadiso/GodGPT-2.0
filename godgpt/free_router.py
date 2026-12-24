"""The 'free' provider: one model id that rides the free hosted presets.

Each request goes to the first usable preset of godgpt/providers.py (catalog
order, cfg.free_order first). A rate limit, spent quota, rejected key, outage
or unknown model sends the SAME request to the next preset, as long as nothing
was streamed yet; after a partial stream the error goes up unchanged so the
agent's own mid-stream retry keeps the history consistent. Cooldowns are
process-wide (module dict + lock): every chat and worker thread shares them.

Config (all optional):
  free_keys     {preset_id: api_key}     secret (user file / project_secrets)
  free_accounts {preset_id: account_id}  plain (cloudflare's {account_id})
  free_order    [preset_id, ...]         tried first, in this order
  free_exclude  [preset_id, ...]         never used in rotation

Model argument: '' | 'auto' | 'free' = whole pool; '<id>' or 'free:<id>' =
that preset first; '<id>/<model>' (optionally 'free:'-prefixed) = that model
on that preset first. Then fail over through the rest of the pool.
"""
from __future__ import annotations

import copy
import re
import threading
import time

from . import llm
from . import providers as _pv

PROVIDER = "free"
PROFILE_NAME = "Free (auto-switch)"
DEFAULT_WINDOW = 32768       # nothing usable yet: a size every free model holds
MAX_WINDOW = 131072
RATE_MAX = 900               # a 429's Retry-After is trusted up to 15 min
COOL_MAX = 21600             # no cooldown outlives 6 h (a bogus header once gave OVH 18 days)
STICKY_MAX = 64              # per-thread sticky picks one router keeps
_INF = float("inf")

# a spent allowance (retrying in a minute cannot help). A plain "rate limit
# exceeded" 429 is NOT one: it clears. Same idea as claude_cli._QUOTA_RE.
_QUOTA_RE = re.compile(
    r"quota|usage limit|hit your [\w\- ]*limit|out of (?:extra )?(?:usage|credits)"
    r"|credit balance is too low|insufficient (?:credits|balance|funds)"
    r"|(?:daily|monthly|weekly) (?:token |request )?limit|(?<!rate )limit (?:exceeded|reached)", re.I)
_MODEL_RE = re.compile(
    r"model[^.\n]{0,60}(?:not (?:found|exist|available|supported)|does not exist)"
    r"|(?:unknown|invalid|unsupported) model|no such model", re.I)

# a 429 is a rate limit (it clears) unless it clearly says a daily/monthly
# allowance or the credits are spent: Gemini's per-minute 429 reads "Quota
# exceeded for metric ... PerMinute" and must not cost the preset an hour
_SPENT_429 = re.compile(r"daily|monthly|weekly|per[ _-]?(?:day|month|week)|\b(?:rpd|tpd)\b", re.I)
_RATE_429 = re.compile(r"per[ _-]?(?:minute|second)|per[ _-]?(?:min|sec)\b|\b(?:rpm|tpm|rps|tps)\b", re.I)
_CREDIT_429 = re.compile(
    r"credit|insufficient (?:balance|funds)|insufficient_quota|current quota"
    r"|out of (?:extra )?usage|billing|usage limit"
    r"|hit your [\w\- ]*limit", re.I)
# a real CDN block (Cloudflare refusing the client, not the key): its 1xxx
# error code/page, a cf-ray dump, the 'Attention Required' HTML page. A plain
# 'Access denied: invalid API key' 403 is the key and disables the preset.
_CF_BLOCK_RE = re.compile(
    r"error[ _-]?(?:code:? ?)?10\d\d\b|cloudflare[\w./-]*1xxx-errors|cf-ray|cf-error-details"
    r"|<title>\s*Attention Required", re.I)

_LOCK = threading.Lock()
_COOL: dict = {}        # 'id' or 'id/model' -> (until_monotonic, reason, status, kind)
_DISABLED: dict = {}    # preset id -> (note, status): 401/403, for this process


def reset() -> None:
    """Forget every cooldown and disabled preset (tests)."""
    with _LOCK:
        _COOL.clear()
        _DISABLED.clear()
        _LIVE.clear()


def _cool(key, secs, reason, status, kind) -> float:
    secs = min(max(1.0, float(secs)), COOL_MAX)
    until = time.monotonic() + secs
    with _LOCK:
        old = _COOL.get(key)
        if not old or old[0] < until:
            _COOL[key] = (until, reason, status, kind)
    return secs


def _cooling(pid, model=""):
    """(remaining_s, reason, status, kind) of the cooldown on this preset (or
    preset/model), else None. A disabled preset: remaining = inf."""
    now = time.monotonic()
    with _LOCK:
        if pid in _DISABLED:
            note, st = _DISABLED[pid]
            return (_INF, note, st, "auth")
        best = None
        for k in (pid, f"{pid}/{model}" if model else None):
            c = _COOL.get(k) if k else None
            if c and c[0] > now and (best is None or c[0] > best[0]):
                best = c
    if best is None:
        return None
    return (best[0] - now, best[1], best[2], best[3])


# ---------------------------------------------------------------------------
# pool
# ---------------------------------------------------------------------------

def _ids(cfg, name) -> list:
    v = getattr(cfg, name, None)
    if not isinstance(v, (list, tuple)):
        return []
    return [str(x).strip().lower() for x in v if str(x or "").strip()]


def _map(cfg, name) -> dict:
    v = getattr(cfg, name, None)
    if not isinstance(v, dict):
        return {}
    return {str(k).strip().lower(): str(x or "").strip() for k, x in v.items() if isinstance(x, (str, type(None)))}


def clean_models(v, cap: int = 12) -> list:
    """Model ids as the user may order them: strings, no whitespace, <=120
    chars, deduped, at most `cap`. Anything else is dropped."""
    if not isinstance(v, (list, tuple)):
        return []
    out = []
    for a in v:
        a = a.strip() if isinstance(a, str) else ""
        if a and len(a) <= 120 and not any(c.isspace() for c in a) and a not in out:
            out.append(a)
    return out[:cap]


def default_order(p) -> list:
    """The built-in priority: the preset's model, then its alts."""
    return clean_models([p.get("model") or ""] + list(p.get("alts") or []))


def model_order(p, cfg) -> list:
    """The preset's effective model priority: cfg.free_models[id] when the
    user set one, else default_order. First = the main model."""
    v = getattr(cfg, "free_models", None)
    if isinstance(v, dict):
        mine = {str(k).strip().lower(): x for k, x in v.items()}.get(p["id"])
        mine = clean_models(mine)
        if mine:
            return mine
    return default_order(p)


def _entry(p, cfg, model="", keys=None, accts=None, excl=()):
    """(entry, '') when preset p can be called now, else (None, reason)."""
    keys = _map(cfg, "free_keys") if keys is None else keys
    accts = _map(cfg, "free_accounts") if accts is None else accts
    pid = p["id"]
    if pid in excl:
        return None, "excluded (free_exclude)"
    key = keys.get(pid) or _pv.env_key(p)
    if not key and not (p.get("keyless") and p.get("curated")):
        return None, (f"needs a key: free_keys.{pid}"
                      + (f" or ${p['key_env']}" if p.get("key_env") else ""))
    if p.get("needs"):
        if not accts.get(pid):
            return None, f"needs free_accounts.{pid} ({', '.join(p['needs'])})"
        try:
            f = _pv.fill(p, accts[pid])
        except ValueError as e:
            return None, str(e)
    else:
        f = dict(p)
    m = str(model or (model_order(p, cfg) or [""])[0]).strip()
    if not m:
        return None, f"no default model (pin free:{pid}/<model>)"
    return ({"id": pid, "label": p.get("label") or pid, "base_url": f["base_url"], "model": m,
             "key": key, "context": int(f.get("context") or 0) or DEFAULT_WINDOW,
             "vision": bool(f.get("vision"))}, "")


def _ordered(cfg) -> list:
    rank = {pid: i for i, pid in enumerate(_ids(cfg, "free_order"))}
    return sorted(_pv.catalog(), key=lambda p: (0, rank[p["id"]]) if p["id"] in rank else (1, 0))


def _alt_entries(p, e, cfg=None) -> list:
    """The preset's fallback models (p['alts']) on the same endpoint and key:
    its best model is tried first; an unknown model or a tool refusal falls
    back to these before the pool moves on to the next preset."""
    seen, out = {e["model"]}, []
    for a in (model_order(p, cfg) if cfg is not None else default_order(p)):
        a = str(a or "").strip()
        if a and a not in seen:
            seen.add(a)
            out.append(dict(e, model=a))
    return out


def pool(cfg) -> list:
    """The presets usable right now (key/account present), in try order."""
    keys, accts = _map(cfg, "free_keys"), _map(cfg, "free_accounts")
    excl = set(_ids(cfg, "free_exclude"))
    out = []
    for p in _ordered(cfg):
        e, _ = _entry(p, cfg, "", keys, accts, excl)
        if e:
            out.append(e)
            out += _alt_entries(p, e, cfg)
    return out


def ready_ids(cfg) -> list:
    """Pool ids not disabled for this process (a cooling one still counts)."""
    return list(dict.fromkeys(e["id"] for e in pool(cfg) if (_cooling(e["id"]) or (0,))[0] != _INF))


def pool_window(cfg) -> int:
    ctx = [e["context"] for e in pool(cfg)]
    return min(min(ctx), MAX_WINDOW) if ctx else DEFAULT_WINDOW


def status(cfg) -> list:
    """[{id, label, ready, reason, cooling_s}] for every catalog preset."""
    keys, accts = _map(cfg, "free_keys"), _map(cfg, "free_accounts")
    excl = set(_ids(cfg, "free_exclude"))
    out = []
    for p in _ordered(cfg):
        e, why = _entry(p, cfg, "", keys, accts, excl)
        c = _cooling(p["id"], e["model"] if e else "")
        ready = e is not None and not (c and c[0] == _INF)
        if e and c:
            why = c[1]
        out.append({"id": p["id"], "label": p.get("label") or p["id"], "ready": ready,
                    "models": model_order(p, cfg),
                    "reason": why, "cooling_s": int(c[0] + 0.999) if c and c[0] != _INF else 0})
    return out


def parse_model(model):
    """('<preset id>' or '', '<model>' or '') of a free model argument."""
    m = str(model or "").strip()
    if m.lower().startswith("free:"):
        m = m[5:].strip()
    if m.lower() in ("", "auto", "free"):
        return "", ""
    pid, _, mod = m.partition("/")
    if _pv.get(pid) is not None:
        return pid.strip().lower(), mod.strip()
    return "", ""


def is_free_model(model) -> bool:
    """'free' or 'free:<id>[/<model>]': what routes a role/task to this provider."""
    m = str(model or "").strip().lower()
    return m == "free" or m.startswith("free:")


def _new_provider(ep, cfg):
    """One preset's client (tests replace this with a fake). It gets the chat's
    thinking level like any OpenAI-compatible server (FreeRouter.chat stamps
    it; auto sends nothing). A preset that 400s on the think fields is retried
    without them inside OpenAIProvider._request, so that refusal never reaches
    _failed() (no cooldown/disable) and the preset is not sent them again."""
    return llm.OpenAIProvider(ep, cfg)


def _with_level(sub, level):
    """A shallow copy of a cached sub carrying this call's think level (the
    cached object itself is never stamped: concurrent chats share it)."""
    try:
        c = copy.copy(sub)
        c.think_level = level
        return c
    except Exception:
        return sub                    # a test fake that cannot be copied/stamped


def _spent_429(err, msg) -> bool:
    """A 429 that means a spent allowance: explicit daily/monthly wording wins,
    per-minute/second/RPM/TPM wording is a rate limit, else credits/billing."""
    if _SPENT_429.search(msg):
        return True
    if _RATE_429.search(msg):
        return False
    return bool(getattr(err, "quota", False)) or bool(_CREDIT_429.search(msg))


def _failed(e, err) -> dict:
    """Classify one candidate's error, start its cooldown, describe it."""
    pid, st, msg = e["id"], getattr(err, "status", None), str(err)
    f = {"id": pid, "status": st, "fresh": True, "wait": None}
    if st == 403 and _CF_BLOCK_RE.search(msg):
        # the CDN refused the client, not the key: cool down, never disable
        w = _cool(pid, 600, "blocked by Cloudflare (403)", st, "down")
        return dict(f, text=f"{pid} 403 blocked by Cloudflare", kind="down", wait=w)
    if st in (401, 403):
        with _LOCK:
            _DISABLED[pid] = (f"disabled (HTTP {st}: key rejected)", st)
        return dict(f, text=f"{pid} {st} (disabled)", kind="auth")
    if st == 429 and not _spent_429(err, msg):
        try:
            ra = float(getattr(err, "retry_after", None) or 0)
        except (TypeError, ValueError):
            ra = 0
        w = _cool(pid, min(ra, RATE_MAX) if ra > 0 else 60, "429", 429, "rate")
        return dict(f, text=f"{pid} 429", kind="rate", wait=w)
    if st in (402, 429) or getattr(err, "quota", False) or _QUOTA_RE.search(msg):
        w = _cool(pid, 3600, "quota spent", st, "quota")
        return dict(f, text=f"{pid} quota", kind="quota", wait=w)
    if st == 404 or _MODEL_RE.search(msg):
        w = _cool(f"{pid}/{e['model']}", 3600, f"unknown model {e['model']}", st, "model")
        return dict(f, text=f"{pid} unknown model {e['model']}", kind="model", wait=w)
    if (st or 0) >= 500 or getattr(err, "transient", False) or getattr(err, "timed_out", False):
        word = "timeout" if getattr(err, "timed_out", False) else (str(st) if st else "unreachable")
        w = _cool(pid, 30, word, st, "down")
        return dict(f, text=f"{pid} {word}", kind="down", wait=w)
    return dict(f, text=f"{pid} {st or 'error'}: {msg[:80]}", kind="other")


_LIVE: dict = {}        # preset id -> (monotonic, [model ids]): successful listings only
LIVE_TTL = 300


def _fetch_models(base_url, key) -> list:
    """GET <api root>/models of one preset (tests replace this)."""
    import json
    import urllib.request
    h = {"Accept": "application/json", "User-Agent": llm.USER_AGENT}
    if key:
        h["Authorization"] = "Bearer " + key
    with urllib.request.urlopen(urllib.request.Request(_pv.api_url(base_url, "models"), headers=h),
                                timeout=10) as r:
        d = json.loads(r.read().decode("utf-8", "replace"))
    rows = (d.get("data") or d.get("models") or []) if isinstance(d, dict) else []
    return [str(m.get("id") or m.get("name") or "") for m in rows if isinstance(m, dict)]


def live_models(cfg, pid) -> dict:
    """GET /api/free/models: {ok, preset, models (live ids), order, default,
    error?}. The key stays here; a failed listing still returns the order so
    the page can edit it by hand."""
    p = _pv.get(pid)
    if p is None:
        return {"ok": False, "error": f"unknown preset {str(pid or '')[:40]!r}"}
    pid = p["id"]
    order = model_order(p, cfg)
    out = {"ok": True, "preset": pid, "models": [], "order": order, "default": default_order(p)}
    e, why = _entry(p, cfg, (order or ["?"])[0])     # its URL and key, excluded or not
    if e is None:
        out["error"] = why
        return out
    now = time.monotonic()
    with _LOCK:
        c = _LIVE.get(pid)
    if c and now - c[0] < LIVE_TTL:
        out["models"] = list(c[1])
        return out
    try:
        ids = _fetch_models(e["base_url"], e["key"])
    except Exception as x:
        out["error"] = f"{type(x).__name__}: {str(x)[:160]}"
        return out
    ids = [i[7:] if i.startswith("models/") else i for i in ids]   # gemini lists 'models/<id>'
    if pid == "openrouter":
        ids = [i for i in ids if i.endswith(":free")]
    ids = sorted({i for i in ids if i})
    with _LOCK:
        _LIVE[pid] = (now, ids)
    out["models"] = ids
    return out


class FreeRouter(llm.Provider):
    """provider 'free': fail over across the free hosted presets."""
    style = "openai"
    supports_progress = False
    supports_tool_draft = False   # chat() fans out to sub-providers; no draft plumbing

    def __init__(self, ep, cfg):
        super().__init__(ep, cfg)
        self._subs: dict = {}
        self._subs_lock = threading.Lock()
        self.last_used = None          # (preset_id, model) of the last answer
        # stickiness: the next call tries the last (preset, model) that answered
        # first, so a cooldown ending elsewhere does not switch models mid task.
        # Keyed per thread (parallel workers sharing this router keep their own
        # pick); a thread with no pick yet falls back to last_used.
        self._sticky: dict = {}        # thread ident -> (preset_id, model)
        self._sticky_lock = threading.Lock()

    def _sticky_pick(self):
        with self._sticky_lock:
            return self._sticky.get(threading.get_ident()) or self.last_used

    def _remember(self, e):
        k, me = (e["id"], e["model"]), threading.get_ident()
        with self._sticky_lock:
            self._sticky.pop(me, None)
            self._sticky[me] = k
            while len(self._sticky) > STICKY_MAX:
                self._sticky.pop(next(iter(self._sticky)))
            self.last_used = k

    def _sub(self, e, build=True):
        k = (e["id"], e["base_url"], e["model"], e["key"])
        with self._subs_lock:
            sub = self._subs.get(k)
            if sub is None and build:
                from .config import Endpoint
                sep = Endpoint(provider="openai", base_url=e["base_url"], api_key=e["key"],
                               model=e["model"], tool_mode="auto", vision=e["vision"],
                               context=e["context"])
                sub = self._subs[k] = _new_provider(sep, self.cfg)
            return sub

    def candidates(self, model=None):
        """(entries in try order, note on an unusable pin)."""
        pin, pmod = parse_model(self.ep.model if model is None else model)
        out, note = [], ""
        if pin:
            e, why = _entry(_pv.get(pin), self.cfg, pmod)   # an explicit pin ignores free_exclude
            if e:
                out.append(e)
            else:
                note = f"{pin} {why}"
        seen = {(e["id"], e["model"]) for e in out}
        rest = [e for e in pool(self.cfg) if (e["id"], e["model"]) not in seen]
        # the pinned preset's other models come right after the pin
        out += [e for e in rest if e["id"] == pin] + [e for e in rest if e["id"] != pin]
        if not pin:
            # the last model that answered goes first while it is still in the
            # pool and not cooling/disabled: no model switch mid task. A prompt
            # too big for its window still moves on to a bigger one (chat()).
            s = self._sticky_pick()
            i = next((n for n, e in enumerate(out) if (e["id"], e["model"]) == s), 0) if s else 0
            if i and not _cooling(out[i]["id"], out[i]["model"]):
                out.insert(0, out.pop(i))
        return out, note

    def chat(self, msgs, tools=(), *, model=None, temperature=None, on_delta=None, interrupt=None,
             use_tools=None, on_reasoning=None, on_progress=None):
        cands, note = self.candidates(model or self.ep.model)
        tools = list(tools) if tools else []
        native = bool(self.native)            # one snapshot per call (shared across threads)
        need_native = native and bool(tools)
        emitted = []

        def wrap(fn):
            if fn is None:
                return None

            def w(t):
                if not emitted:
                    emitted.append(True)
                fn(t)
            return w
        d_cb, r_cb = wrap(on_delta), wrap(on_reasoning)
        level = llm.think_for(self)           # the chat's level, stamped on the router
        fails = []
        if note:
            fails.append({"id": "", "text": note, "status": None, "kind": "config", "wait": None})
        ctx_err, ctx_need, refused = None, 0, False
        for e in cands:
            c = _cooling(e["id"], e["model"])
            if c:
                if any(f["id"] == e["id"] for f in fails):
                    continue                  # its alt models: one line per preset
                wait = None if c[0] == _INF else c[0]
                fails.append({"id": e["id"], "status": c[2], "kind": c[3], "wait": wait,
                              "text": f"{e['id']} {c[1]}" + (f" (cooling {int(wait + 0.999)}s)" if wait else "")})
                continue
            if ctx_need and e["context"] <= ctx_need:
                continue                      # a prompt that did not fit a bigger window
            sub = self._sub(e)
            if need_native and not sub.native:
                refused = True                # prompt-only preset: the request carries tool schemas
                continue
            # the level rides a per-call SHALLOW COPY: cached subs are shared by
            # concurrent chats, so stamping the cached one leaked chat A's level
            # into chat B. The copy shares ep/cfg/_mode_lock by reference; the
            # only attributes a provider reassigns in a call (native/downgraded,
            # downgrade_to_prompt) are applied to the cached sub below.
            call = _with_level(sub, level)
            try:
                rep = call.chat(msgs, tools if native else [], model=e["model"], temperature=temperature,
                               on_delta=d_cb, interrupt=interrupt, use_tools=use_tools,
                               on_reasoning=r_cb, on_progress=None)
            except llm.ToolModeUnsupported as err:
                if emitted:
                    raise
                refused = True
                if sub.native:
                    sub.downgrade_to_prompt()
                fails.append({"id": e["id"], "status": getattr(err, "status", None), "kind": "tools",
                              "wait": None, "fresh": True, "text": f"{e['id']} refused native tools"})
                continue
            except llm.ProviderError as err:
                if emitted or getattr(err, "partial", ""):
                    raise                     # mid-stream: the agent's retry owns it
                lim = llm.overflow_limit(err)
                if lim is not None:           # too big for this window: no cooldown
                    ctx_err, ctx_need = err, max(ctx_need, lim or e["context"])
                    continue
                fails.append(_failed(e, err))
                continue
            self._remember(e)
            try:
                rep.served_by = f"{e['id']}/{e['model']}"   # Reply has no model field
            except Exception:
                pass
            return rep
        if ctx_err is not None:
            raise ctx_err                     # no larger window left: compaction's job
        if need_native and refused:
            # every candidate not disabled already refused native tools: the
            # router itself goes prompt-only and the agent rebuilds the request
            left = [e for e in cands if (_cooling(e["id"], e["model"]) or (0,))[0] != _INF
                    and getattr(self._sub(e, build=False), "native", True)]
            if not left:
                self.downgrade_to_prompt()
                raise llm.ToolModeUnsupported("free: no free model accepts native tools - prompt mode")
        if not cands and not fails:
            err = llm.ProviderError("free: no free provider is ready - add a key (Settings: free_keys) "
                                    "or set a preset's key env var (see --list-presets)")
            err.quota = True
            raise err
        err = llm.ProviderError("free: " + (", ".join(f["text"] for f in fails) or "no candidate accepted the request"))
        real = [f for f in fails if f["kind"] != "config"]
        fresh = [f for f in real if f.get("fresh")]
        last = (fresh or real or fails or [{}])[-1]
        err.status = last.get("status")
        waits = [f["wait"] for f in real if f.get("wait")]
        err.retry_after = min(min(waits), 30.0) if waits else None
        err.quota = bool(real) and all(f["kind"] in ("quota", "auth") for f in real)
        err.transient = not err.quota
        raise err
