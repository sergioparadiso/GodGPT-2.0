"""Free LLM provider presets: OpenAI-compatible endpoints with a free tier.

Source: github.com/mnfst/awesome-free-llm-apis (catalog dated 2026-12-13).
Every preset runs through the existing OpenAIProvider (provider='openai').
User presets live in ~/.godgpt/providers.json {"presets": [...]} and override
a built-in with the same id. A preset never holds an API key: keys come from
the request, the preset's key_env variable, or a saved profile.
"""
from __future__ import annotations

import json
import os
import re
from urllib.parse import urlsplit


def _p(id, label, base_url, model, key_env, key_url, context=131072, vision=False,
       keyless=False, needs=(), curated=True, notes="", alts=()):
    return {"id": id, "label": label, "base_url": base_url, "model": model,
            "key_url": key_url, "key_env": key_env, "context": int(context),
            "vision": bool(vision), "tool_mode": "auto", "keyless": bool(keyless),
            "needs": list(needs), "curated": bool(curated), "notes": notes,
            "alts": [str(a) for a in alts]}


BUILTIN = [
    _p("groq", "Groq", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b",
       "GROQ_API_KEY", "https://console.groq.com/keys", 131072, notes="30 RPM, 1K RPD"),
    _p("gemini", "Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai",
       "gemini-3.5-flash-lite", "GEMINI_API_KEY", "https://aistudio.google.com/apikey",
       1048576, vision=True, notes="free tier may train on prompts outside EEA/UK/CH"),
    _p("openrouter", "OpenRouter", "https://openrouter.ai/api/v1", "nvidia/nemotron-3-ultra-550b-a55b:free",
       "OPENROUTER_API_KEY", "https://openrouter.ai/keys", 262144,
       alts=["openrouter/free"], notes="20 RPM, 50 RPD on free models"),
    _p("nvidia", "NVIDIA NIM", "https://integrate.api.nvidia.com/v1",
       "nvidia/nemotron-3-ultra-550b-a55b", "NVIDIA_API_KEY", "https://build.nvidia.com",
       131072, notes="prototyping only"),
    _p("cohere", "Cohere", "https://api.cohere.ai/compatibility/v1", "command-a-plus-05-2026",
       "COHERE_API_KEY", "https://dashboard.cohere.com/api-keys", 128000,
       alts=["command-a-03-2025"], notes="trial key, 1000 calls/month, non-commercial"),
    _p("cloudflare", "Cloudflare Workers AI",
       "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1",
       "@cf/openai/gpt-oss-120b", "CLOUDFLARE_API_TOKEN",
       "https://dash.cloudflare.com/profile/api-tokens", 131072, needs=["account_id"],
       notes="10K neurons/day"),
    _p("zai", "Z.ai (GLM)", "https://api.z.ai/api/paas/v4", "glm-4.7-flash",
       "ZAI_API_KEY", "https://z.ai/manage-apikey/apikey-list", 128000,
       notes="1 concurrent request"),
    _p("axforge", "AxForge", "https://api.axforge.ai/v1", "qwen3.8-27b",
       "AXFORGE_API_KEY", "https://go.manifest.build/axforge", 262144,
       notes="3M tokens/30 days, card check, EU, no training"),
    _p("vaaya", "Vaaya", "https://vaaya.ai/api/llm/v1", "deepseek/deepseek-v4-flash:free",
       "VAAYA_API_KEY", "https://vaaya.ai/free-llm-api", 131072,
       alts=["vaaya/free"], notes="GitHub account 90+ days, 200K TPD"),
    _p("ovh", "OVHcloud AI Endpoints", "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1",
       "Qwen3.5-397B-A17B", "", "https://go.manifest.build/ovhcloud-ai-endpoints", 131072,
       keyless=True, alts=["gpt-oss-120b"], notes="2 RPM per IP, EU"),
    _p("kilo", "Kilo Code", "https://api.kilo.ai/api/gateway", "nvidia/nemotron-3-ultra-550b-a55b:free", "",
       "https://go.manifest.build/kilo-code", 262144, keyless=True,
       alts=["kilo-auto/free"], notes="200 req/h per IP, may log prompts"),
    # --- More (not curated) ---
    _p("aion", "Aion Labs", "https://api.aionlabs.ai/v1", "aion-labs/aion-3.0-mini",
       "AION_API_KEY", "https://go.manifest.build/aion-labs", 131072, curated=False,
       notes="card check, 15 RPM, 20K TPD, roleplay-oriented"),
    _p("gonka", "Gonka Broker", "https://proxy.gonkabroker.com/v1", "deepseek-ai/DeepSeek-V4-Flash-0731",
       "GONKA_API_KEY", "https://go.manifest.build/gonka-broker", 131072, curated=False,
       alts=["zai-org/GLM-5.3-Flash"], notes="SMS verification, models rotate"),
    _p("inpherio", "Inpherio", "https://inpherio.co.uk/v1", "qwen3.5:2b",
       "INPHERIO_API_KEY", "https://go.manifest.build/inpherio", 262144, curated=False,
       notes="tiny models"),
    _p("runcrate", "Runcrate", "https://api.runcrate.ai/v1", "deepseek-ai/DeepSeek-V4.1-Flash",
       "RUNCRATE_API_KEY", "https://go.manifest.build/runcrate", 131072, curated=False,
       alts=["zai-org/GLM-5.3", "openai/gpt-oss-120b"], notes="weekly workspace quota"),
    _p("llm7", "LLM7.io", "https://api.llm7.io/v1", "gpt-oss:20b", "",
       "https://go.manifest.build/llm7-io", 131072, keyless=True, curated=False,
       notes="undocumented free access"),
    _p("modelscope", "ModelScope", "https://api-inference.modelscope.cn/v1",
       "Qwen/Qwen3.5-27B", "MODELSCOPE_API_KEY", "https://go.manifest.build/modelscope",
       262144, curated=False, notes="China real-name"),
    _p("siliconflow", "SiliconFlow", "https://api.siliconflow.cn/v1", "",
       "SILICONFLOW_API_KEY", "https://go.manifest.build/siliconflow", 131072,
       curated=False, notes="China real-name"),
]

_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,39}")
_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_NEEDS = ("account_id",)         # the placeholders fill() knows
_NEED_VAL = re.compile(r"[A-Za-z0-9_-]{1,64}")
_TOOL_MODES = ("auto", "native", "prompt")


# ---------------------------------------------------------------------------
# URL rule (shared by OpenAIProvider._url, llm.list_models, serve_cmds._list_models)
# ---------------------------------------------------------------------------

def api_url(base, what: str = "chat/completions") -> str:
    """base + /chat/completions or /models. A base ending in /chat/completions
    is the chat URL itself; an empty path ('' or '/') gets /v1; any other path
    (/v1, /openai/v1, /v1beta/openai, /api/paas/v4, /api/gateway, ...) IS the
    API root."""
    b = str(base or "").strip().rstrip("/")
    if b.endswith("/chat/completions"):
        if what == "chat/completions":
            return b
        b = b[: -len("/chat/completions")].rstrip("/")
    else:
        try:
            path = urlsplit(b if "://" in b else "http://" + b).path
        except ValueError:
            path = ""
        if path in ("", "/"):
            b += "/v1"
    return b + "/" + what


def api_base(base) -> str:
    """The API root (what /chat/completions and /models hang off)."""
    return api_url(base, "models")[: -len("/models")]


# ---------------------------------------------------------------------------
# catalog
# ---------------------------------------------------------------------------

def _alts(v) -> list:
    """Fallback model ids of a preset: plain strings, no whitespace, at most 4."""
    if not isinstance(v, list):
        return []
    out = []
    for a in v:
        a = str(a or "").strip() if isinstance(a, str) else ""
        if a and len(a) <= 120 and not any(c.isspace() for c in a) and a not in out:
            out.append(a)
    return out[:4]


def _validate(raw, user: bool = False):
    """A clean preset dict, or None. Never keeps an api_key or unknown fields."""
    if not isinstance(raw, dict):
        return None
    pid = str(raw.get("id") or "").strip().lower()
    base = str(raw.get("base_url") or "").strip()
    if not _ID.fullmatch(pid) or not re.match(r"https?://[^/\s{}]+", base) or any(c.isspace() for c in base):
        return None
    needs = raw.get("needs") or []
    if not isinstance(needs, list) or any(n not in _NEEDS for n in needs):
        return None
    if set(re.findall(r"\{([^{}]*)\}", base)) != set(needs) or base.count("{") != len(needs):
        return None
    key_env = str(raw.get("key_env") or "").strip()
    if key_env and not _ENV.fullmatch(key_env):
        return None
    key_url = str(raw.get("key_url") or "").strip()
    if key_url and not re.match(r"https?://\S+$", key_url):
        return None
    try:
        context = int(raw.get("context") or 0)
    except (TypeError, ValueError):
        return None
    if context < 0:
        return None
    tool_mode = str(raw.get("tool_mode") or "auto")
    if tool_mode not in _TOOL_MODES:
        return None
    label = " ".join(str(raw.get("label") or pid).split())[:60] or pid
    out = {"id": pid, "label": label, "base_url": base.rstrip("/"),
           "model": str(raw.get("model") or "").strip(), "key_url": key_url,
           "key_env": key_env, "context": context, "vision": raw.get("vision") is True,
           "tool_mode": tool_mode, "keyless": raw.get("keyless") is True,
           "needs": list(needs), "curated": raw.get("curated") is True,
           "notes": " ".join(str(raw.get("notes") or "").split())[:200],
           "alts": _alts(raw.get("alts"))}
    if user:
        out["user"] = True
    return out


def _user_path():
    from .config import user_file
    uf = user_file()
    return None if uf is None else str(uf.parent / "providers.json")


def _read_user_file() -> dict:
    path = _user_path()
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _user_presets() -> list:
    raw = _read_user_file().get("presets")
    return raw if isinstance(raw, list) else []


def catalog() -> list:
    """Built-ins, then user presets (a user id equal to a built-in replaces it)."""
    out = [dict(p, needs=list(p["needs"]), user=False) for p in BUILTIN]
    idx = {p["id"]: i for i, p in enumerate(out)}
    for raw in _user_presets():
        p = _validate(raw, user=True)
        if p is None:
            continue
        if p["id"] in idx:
            out[idx[p["id"]]] = p
        else:
            idx[p["id"]] = len(out)
            out.append(p)
    return out


def get(pid):
    low = str(pid or "").strip().lower()
    return next((p for p in catalog() if p["id"] == low), None)


def fill(preset: dict, account_id: str = "") -> dict:
    """A copy with the base_url placeholders substituted. ValueError if one is
    missing or not a plain id (it ends up inside the URL)."""
    p = dict(preset)
    vals = {"account_id": str(account_id or "").strip()}
    url = str(p.get("base_url") or "")
    missing = []
    for n in p.get("needs") or []:
        v = vals.get(n, "")
        if not v:
            missing.append(n)
            continue
        if not _NEED_VAL.fullmatch(v):
            raise ValueError(f"{n} must be letters, digits, '-' or '_'")
        url = url.replace("{" + n + "}", v)
    if missing:
        raise ValueError(f"preset '{p.get('id')}' needs {', '.join(missing)}"
                         + (" (--account-id)" if "account_id" in missing else ""))
    p["base_url"] = url
    return p


def env_key(preset) -> str:
    k = str((preset or {}).get("key_env") or "")
    return os.environ.get(k, "") if k else ""


def public(preset) -> dict:
    """For GET /api/providers: the preset plus whether its env key is set
    (never the key)."""
    return dict(preset, has_env_key=bool(env_key(preset)))


def to_profile(preset, api_key: str = "", model: str = "", account_id: str = "") -> dict:
    p = fill(preset, account_id)
    return {"provider": "openai", "base_url": p["base_url"],
            "model": str(model or p.get("model") or ""), "tool_mode": p.get("tool_mode") or "auto",
            "vision": bool(p.get("vision")), "num_ctx": int(p.get("context") or 0),
            "api_key": str(api_key or "")}


def _write_user(presets: list) -> None:
    path = _user_path()
    if not path:
        raise ValueError("no home directory: presets cannot be stored")
    from .serve_cmds import _write_json      # tmp file + os.replace
    d = _read_user_file()
    d["presets"] = [{k: v for k, v in r.items() if k != "api_key"} if isinstance(r, dict) else r for r in presets]
    _write_json(path, d)


def save_user(preset) -> dict:
    """Add or replace a user preset. Returns the stored (validated) entry."""
    p = _validate(preset)
    if p is None:
        raise ValueError("invalid preset: needs id, label, http(s) base_url; "
                         "needs may only be ['account_id'], used as {account_id} in base_url")
    keep = [r for r in _user_presets()
            if not (isinstance(r, dict) and str(r.get("id") or "").strip().lower() == p["id"])]
    _write_user(keep + [p])                  # no api_key: _validate drops it
    return dict(p, user=True)


def delete_user(pid) -> str:
    low = str(pid or "").strip().lower()
    rows = _user_presets()
    keep = [r for r in rows
            if not (isinstance(r, dict) and str(r.get("id") or "").strip().lower() == low)]
    if len(keep) == len(rows):
        raise ValueError(f"no user preset named {pid!r}")
    _write_user(keep)
    return low


def apply_preset(cfg, pid, account_id: str = "", keep=()) -> dict:
    """CLI --preset: point cfg.endpoint at the preset (layer 'cli'). Fields in
    `keep` were given explicitly on the command line and win. The key: --api-key
    or the env layer first, else the preset's key_env. ValueError names what is
    missing."""
    p = get(pid)
    if p is None:
        raise ValueError(f"unknown preset {pid!r} (see --list-presets)")
    p = fill(p, account_id)
    lay = getattr(cfg, "_layers", None)
    if not isinstance(lay, dict):
        lay = {}
        try:
            cfg._layers = lay
        except AttributeError:
            pass
    ep = cfg.endpoint
    for k, v in (("provider", "openai"), ("base_url", p["base_url"]), ("model", p["model"]),
                 ("vision", p["vision"]), ("tool_mode", p["tool_mode"])):
        if k not in keep:
            setattr(ep, k, v)
            lay[k] = "cli"
    if p["context"] and "num_ctx" not in keep:
        ep.context = int(p["context"])
        if hasattr(cfg, "num_ctx"):
            cfg.num_ctx = ep.context
        lay["num_ctx"] = lay["context"] = "cli"
    if not (lay.get("api_key") in ("cli", "env") and ep.api_key):
        # a key from a config file belongs to that file's server, not this one
        ep.api_key = env_key(p)
        lay["api_key"] = "cli"
    if not p["keyless"] and not ep.api_key:
        where = f"set {p['key_env']}" if p["key_env"] else "pass --api-key"
        raise ValueError(f"preset '{p['id']}' needs an API key: {where}"
                         + (f" (get one at {p['key_url']})" if p["key_url"] else "")
                         + (" or pass --api-key" if p["key_env"] else ""))
    return p
