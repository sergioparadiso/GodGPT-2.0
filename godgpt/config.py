"""GodGPT2 configuration.

Layers (later wins): built-in defaults -> user file ~/.godgpt/config.json ->
project file <root>/godgpt.json (or <root>/.godgpt/config.json) ->
--config PATH / GODGPT_CONFIG -> env vars -> CLI flags. Top-level keys merge
shallowly; roles, mcp_servers, worker_roles, rag and image_gen merge one level
deep (a project entry replaces the user's entry of the same name whole, but
inherits its secret fields). Lists replace.

A project file comes with the repo, so it is not trusted blindly: it cannot
make `safety` looser than the user's own setting, and the user's API keys only
go to the servers the user set them up for (see _guard_project). What the repo
can make this machine RUN (plugins, hooks, MCP servers, claude_command) and the
tools it pre-approves are off until the user trusts the folder (/trust). What
the user accepts for one project is kept in the user file under "project_trust".
"""
from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import os
import re
from dataclasses import dataclass, field, asdict
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_FILES = [Path("godgpt.json"), Path.home() / ".godgpt" / "config.json"]  # legacy name; load() layers files

# dict-valued keys merged one level deep across layers; every other key: the higher layer wins whole
_DEEP_KEYS = ("roles", "mcp_servers", "worker_roles", "rag", "image_gen", "free_keys", "free_accounts", "free_models", "stt")
_SECRET_RE = re.compile(r"(api_?key|token|password|secret)", re.I)
# top-level JSON keys the Settings save manages (serve_cmds._managed_values writes exactly these)
MANAGED_KEYS = ("provider", "base_url", "model", "tool_mode", "vision", "num_ctx", "context",
                "safety", "temperature", "max_tokens", "request_timeout", "max_steps",
                "worker_max_steps", "max_workers", "max_delegate_depth", "max_total_workers",
                "worker_roles", "mcp_servers", "resume_session", "keep_alive", "think", "claude_command",
                "claude_enabled", "self_improve", "parallel_reads", "orchestrator_model",
                "auto_rag", "roles", "fallback_models", "allowed_tools", "api_key",
                "tool_search", "core_tools",
                "swarm", "worker_timeout", "swarm_max_total_workers", "mcp_timeout",
                "free_keys", "free_accounts", "free_order", "free_exclude", "free_models")

_EP_FIELDS = ("provider", "base_url", "api_key", "model", "tool_mode", "vision", "context")


def _coerce_ep(d: dict) -> dict:
    """Endpoint fields have real types; role overrides arrive as strings
    (the settings API stringifies every value, serve.py). Coerce so a
    "262144" context does not break the compaction budget and a "False"
    vision is not truthy."""
    out = dict(d)
    if "context" in out and not isinstance(out["context"], bool):
        try:
            out["context"] = int(float(str(out["context"]).strip() or 0))
        except (TypeError, ValueError):
            out["context"] = Endpoint().context   # garbage -> sane default
    if isinstance(out.get("vision"), str):
        out["vision"] = out["vision"].strip().lower() in ("1", "true", "yes", "on")
    return out




class _Roles(dict):
    """cfg.roles plus the runtime 'phone' / 'phone:<device_id>' profiles of
    paired phones serving a model (pairing.phone_roles, docs/PHONE_PAIRING.md M).
    Lookups only (in, [], get, truth): iteration, len, copies, json and every
    save see the stored roles alone, so a phone profile never reaches a file."""
    __slots__ = ()

    @staticmethod
    def _phone(key):
        if not (isinstance(key, str) and (key == "phone" or key.startswith("phone:"))):
            return None
        try:
            from .pairing import phone_roles
            return phone_roles().get(key)
        except Exception:
            return None

    def __contains__(self, key):
        return dict.__contains__(self, key) or self._phone(key) is not None

    def __missing__(self, key):
        p = self._phone(key)
        if p is None:
            raise KeyError(key)
        return p

    def get(self, key, default=None):
        if dict.__contains__(self, key):
            return dict.__getitem__(self, key)
        p = self._phone(key)
        return default if p is None else p

    def __bool__(self):   # `cfg.roles or {}` must keep the phone profiles
        if dict.__len__(self):
            return True
        try:
            from .pairing import phone_roles
            return bool(phone_roles())
        except Exception:
            return False


@dataclass
class Endpoint:
    provider: str = "ollama"   # "ollama" | "openai" (vLLM, LM Studio, llama.cpp server, ...)
    base_url: str = "http://localhost:11434"
    api_key: str = ""
    model: str = "qwen3:8b"
    tool_mode: str = "auto"    # auto | native (server function-calling) | prompt (text blocks)
    vision: bool = False       # model accepts image parts in messages
    context: int = 8192        # context window used for the compaction budget


@dataclass
class Config:
    endpoint: Endpoint = field(default_factory=Endpoint)
    roles: dict = field(default_factory=dict)  # planner|worker|summarizer -> partial endpoint dict

    temperature: float = 0.2
    num_ctx: int = 8192            # ollama option + compaction budget (kept in sync with endpoint.context)
    max_tokens: int = 0            # 0 = server default (OpenAI-compatible only)
    max_steps: int = 50            # tool-call steps per user message (main agent)
    worker_max_steps: int = 15     # per subagent task
    max_workers: int = 4           # parallel task workers per fan-out
    max_delegate_depth: int = 1    # worker levels: 1=flat, 2=managers may staff their own team
    max_total_workers: int = 0     # live workers tree-wide at once (0 = unlimited)
    # swarm mode: fanning out with the task tool is the default (prompt.py
    # SWARM_EXTRA). With it on and max_total_workers left at 0, the tree-wide
    # cap becomes swarm_max_total_workers — a wide fan-out still cannot fork
    # the machine. worker_timeout is each worker's wall-clock deadline.
    swarm: bool = False            # CLI --swarm · REPL /swarm · per-chat switch
    worker_timeout: float = 1800.0  # seconds per worker before it is cancelled (0 = off; role 'manager' is exempt, its workers carry their own)
    swarm_max_total_workers: int = 24  # tree-wide worker cap while swarm is on
    mcp_timeout: float = 60.0      # seconds per MCP tools/call round trip
    worker_roles: dict = field(default_factory=dict)  # custom departments: {name: {persona, tools}}
    mcp_servers: dict = field(default_factory=dict)   # MCP servers: {name: {command, args, env, enabled}}
    fallback_models: list = field(default_factory=list)  # retry order when the main model errors (max 8)
    max_result_chars: int = 6000   # tool results are truncated to this
    # per-tool overrides of max_result_chars: what one call may dump into the
    # window. run_command output is noise-heavy (cap tighter); read_file is the
    # core job (truncating it forces a re-read, so it gets more room).
    # task: a fan-out concatenates up to max_workers x 3000-char worker
    # reports (tools/task.py _MAX_REPORT); the 6000 default would swallow the
    # middle workers whole, so the batch gets room for the full fan-out.
    tool_result_chars: dict = field(default_factory=lambda: {
        "run_command": 4000, "read_file": 12000, "task": 16000,
        # jobs: a task batch that a steer/Background turned into a job is read
        # back through jobs(read/wait) — same room as the foreground task result
        "jobs": 16000})
    compact_ratio: float = 0.72    # compact history above ratio * context tokens
    keep_alive: str = "5m"         # ollama keep_alive
    # project thinking level: None/'auto' (send nothing new) | off | low | medium |
    # high | max ('mid' = medium; legacy True = medium, False = off). Per chat:
    # Ctx.think overrides it; providers map it (llm.py think_for / claude_cli).
    think: object = None
    request_timeout: float = 300.0

    safety: str = "ask"            # ask | auto | yolo  (user approval policy, content is never filtered)
    allowed_tools: list = field(default_factory=list)  # always-allowed, e.g. ["edit_file", "run:git"]

    self_improve: bool = True      # post-run self-review writes memories; memory is injected into prompts
    parallel_reads: bool = True    # run independent read-only tool calls concurrently
    resume_session: bool = True    # a fresh server reloads .godgpt/session.jsonl and continues the conversation
    auto_restart: bool = False     # dev mode: the server restarts itself when godgpt/*.py changes on disk (supervised runs only)
    orchestrator_model: str = ""   # stronger model id/profile: retries workers that hit their step limit
    auto_rag: bool = True          # no rag_sources configured → auto-index docs/README-like paths
    plugins: bool = True           # load third-party tool plugins from .godgpt/plugins/*.py
    # lazy tool discovery: the main agent ships only the core schemas every
    # request and finds the rest with search_tools (see tools/toolsearch.py)
    tool_search: bool = True       # off = every schema on every request (old behaviour)
    core_tools: list = field(default_factory=list)  # extra always-loaded tool names ([] = built-in core)

    root: str = "."
    port: int = 8712               # --serve port (CLI --port wins when given)
    host: str = "127.0.0.1"        # --serve bind host (CLI --host wins when given)
    # folders the phone page may switch the server to (plus recently used
    # ones); "D:/Projects/*" = every subfolder of D:/Projects
    folders: list = field(default_factory=list)
    # every --serve (each VS Code window) also offers the phone page on
    # 127.0.0.1:<phone_port> when free; 0 = off
    phone_port: int = 8720
    # serve the phone page over https with a self-signed cert (~/.godgpt/
    # phone_tls): phones need a secure context before Chrome grants the mic
    phone_https: bool = False
    # phone pairing (docs/PHONE_PAIRING.md): UDP discovery + /api/pair/*, same as
    # --serve --pairing; phones use a separate always-TLS listener on
    # 0.0.0.0:<phone_pair_port> (--pair-port), any main host works
    phone_pairing: bool = False
    phone_pair_port: int = 8723
    image_gen: dict = field(default_factory=dict)  # {base_url, api_key, model} for generate_image
    # browser tool (tools/browser.py): {mode: profile|attach|fresh, prefer: chrome|edge,
    # cdp_url}. profile (default) = a visible Chrome/Edge window on its own GodGPT
    # profile that keeps the user's sign-ins; the exe/profile folder come from env only
    browser: dict = field(default_factory=dict)
    rag_sources: list = field(default_factory=list)  # seed only: [{path, glob}]; edits live in rag.db
    rag: dict = field(default_factory=dict)     # {auto, k, embed_base_url, embed_model, embed_api_key, embed_prefixes, archive_keep}
    claude_command: str = "claude"              # claude-cli provider: path to the Claude Code CLI
    claude_enabled: bool = False                # claude-cli provider: opt-in — launching the CLI spends your subscription quota
    # audio input: {base_url, api_key, model} of any OpenAI-compatible
    # /v1/audio/transcriptions server (whisper.cpp server, faster-whisper,
    # OpenAI). Attached audio is transcribed to text before the model sees it.
    audio_transcription: dict = field(default_factory=dict)
    # local/fallback speech-to-text (stt.py): {model, language, device,
    # compute_type, enabled}; enabled:false or model "off" skips the local step
    stt: dict = field(default_factory=dict)
    # provider 'free' (free_router.py): {preset_id: key} is secret (user file /
    # project_secrets only), {preset_id: account_id} is plain; free_order puts
    # presets first, free_exclude keeps them out of the rotation
    free_keys: dict = field(default_factory=dict)
    free_accounts: dict = field(default_factory=dict)
    free_order: list = field(default_factory=list)
    free_exclude: list = field(default_factory=list)
    # {preset_id: [model ids]}: the user's model priority per preset (first =
    # main model, the rest same-preset fallbacks); missing/[] = built-in order
    free_models: dict = field(default_factory=dict)

    def endpoint_for(self, role: str) -> Endpoint:
        base = asdict(self.endpoint)
        over = self.roles.get(role) or {}
        if role != "default" and isinstance(over, dict):
            # a blank provider or context (an emptied field) means "as the main model"
            base.update(_coerce_ep({k: v for k, v in over.items() if k in _EP_FIELDS
                                    and not (k in ("provider", "context")
                                             and str(v or "").strip() in ("", "0"))}))
        return Endpoint(**base)

    def __setattr__(self, name, value):
        # roles always answers the runtime phone profiles too (_Roles)
        if name == "roles" and isinstance(value, dict) and not isinstance(value, _Roles):
            value = _Roles(value)
        object.__setattr__(self, name, value)


THINK_LEVELS = ("auto", "off", "low", "medium", "high", "max")
_THINK_ALIASES = {"mid": "medium", "none": "auto", "default": "auto",
                  "true": "medium", "on": "medium", "false": "off"}


def parse_think(value) -> str:
    """A thinking level from a request, a sidecar or a config file.
    None/'' = 'auto'; True = 'medium', False = 'off' (the old ollama bool);
    'mid' = 'medium'. ValueError on anything else."""
    if value is None:
        return "auto"
    if isinstance(value, bool):
        return "medium" if value else "off"
    if not isinstance(value, str):
        raise ValueError(f"think must be one of {'/'.join(THINK_LEVELS)}")
    s = value.strip().lower() or "auto"
    s = _THINK_ALIASES.get(s, s)
    if s not in THINK_LEVELS:
        raise ValueError(f"unknown thinking level {value!r}: use one of {'/'.join(THINK_LEVELS)} (or mid)")
    return s


def think_level(value) -> str:
    """parse_think that never raises: a damaged value means 'auto'."""
    try:
        return parse_think(value)
    except ValueError:
        return "auto"


def effective_think(chat_level, cfg=None) -> str:
    """The level a call really uses: the chat's own, else the project default."""
    lv = think_level(chat_level)
    if lv == "auto":
        lv = think_level(getattr(cfg, "think", None))
    return lv


def _from_dict(cfg: Config, d: dict) -> Config:
    ep = asdict(cfg.endpoint)
    for k in _EP_FIELDS:
        if k in d:
            ep[k] = d[k]
    ep = _coerce_ep(ep)
    kwargs = {}
    for k in ("temperature", "num_ctx", "max_tokens", "max_steps", "worker_max_steps", "max_workers", "max_result_chars",
              "compact_ratio", "keep_alive", "think", "request_timeout", "safety",
              "allowed_tools", "root", "image_gen", "browser", "roles", "plugins",
              "rag_sources", "rag", "claude_command", "claude_enabled", "self_improve", "parallel_reads",
              "resume_session", "orchestrator_model", "auto_rag", "max_workers",
              "max_delegate_depth", "max_total_workers", "worker_roles", "mcp_servers",
              "tool_result_chars", "audio_transcription", "stt", "fallback_models",
              "port", "host", "auto_restart", "folders", "phone_port", "phone_https", "phone_pairing",
              "phone_pair_port",
              "tool_search", "core_tools",
              "swarm", "worker_timeout", "swarm_max_total_workers", "mcp_timeout",
              "free_keys", "free_accounts", "free_order", "free_exclude", "free_models"):
        if k in d:
            kwargs[k] = d[k]
    cfg = Config(endpoint=Endpoint(**ep), **kwargs)
    # num_ctx and endpoint.context are one knob: whichever the file set, keep them in sync
    if "num_ctx" in d:
        cfg.endpoint.context = cfg.num_ctx
    elif "context" in d:
        cfg.num_ctx = cfg.endpoint.context
    return cfg


def is_secret_key(name) -> bool:
    """Role/MCP entry fields holding credentials: a project-scope save never
    writes them into the project file unless that exact key is already there."""
    return bool(_SECRET_RE.search(str(name or "")))


def user_file():
    """~/.godgpt/config.json, resolved at call time (tests swap HOME). None = no home."""
    try:
        return Path.home() / ".godgpt" / "config.json"
    except (RuntimeError, KeyError, OSError):
        return None


def _same(a, b) -> bool:
    try:
        return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))
    except OSError:
        return False


def project_file(root=None) -> Path:
    """<root>/godgpt.json, or <root>/.godgpt/config.json when only that one
    exists. root unknown -> DEFAULT_FILES[0] (the pre-layering CWD lookup, and
    what tests patch). GODGPT_PROJECT_CONFIG pins it (restart preflight boots
    the child in a temp root but must still see the real project's file)."""
    pinned = os.environ.get("GODGPT_PROJECT_CONFIG")
    if pinned:
        return Path(pinned).expanduser().resolve()
    if not root:
        return Path(DEFAULT_FILES[0])
    d = Path(root).expanduser()
    try:
        d = d.resolve()
    except OSError:
        pass
    main = d / "godgpt.json"
    alt = d / ".godgpt" / "config.json"
    uf = user_file()
    if not main.exists() and alt.exists() and not (uf is not None and _same(alt, uf)):
        return alt
    return main


def merge_layer(base: dict, over: dict) -> dict:
    """over on top of base: shallow, except _DEEP_KEYS merge per entry (an
    entry replaces the lower entry of the same name whole; null deletes it).
    A roles/mcp_servers entry inherits the lower entry's secret fields (and
    MCP env) it does not set itself: secrets live in the user file."""
    out = dict(base)
    for k, v in over.items():
        b = out.get(k)
        if k in _DEEP_KEYS and isinstance(v, dict):
            m = dict(b) if isinstance(b, dict) else {}
            for name, entry in v.items():
                if entry is None:
                    m.pop(name, None)
                    continue
                prev = m.get(name)
                if k in ("roles", "mcp_servers") and isinstance(entry, dict) and isinstance(prev, dict):
                    entry = dict(entry)
                    for sk, sv in prev.items():
                        if sk not in entry and (is_secret_key(sk) or (k == "mcp_servers" and sk == "env")):
                            entry[sk] = sv
                m[name] = entry
            out[k] = m
        else:
            out[k] = v
    return out


def read_layer(p) -> dict:
    p = Path(p)
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError) as e:
        raise SystemExit(f"bad config {p}: {e}")
    if not isinstance(d, dict):
        raise SystemExit(f"bad config {p}: expected a JSON object")
    return d


def _sync_ctx(d: dict) -> dict:
    # num_ctx and context are one knob: a layer setting either sets both, so a
    # project's context is not beaten by the user's num_ctx in _from_dict
    if "num_ctx" in d and "context" not in d:
        d["context"] = d["num_ctx"]
    elif "context" in d and "num_ctx" not in d:
        d["num_ctx"] = d["context"]
    return d


def _apply_env(cfg: Config, layers: dict) -> None:
    env = {
        "provider": os.environ.get("GODGPT_PROVIDER"),
        "base_url": os.environ.get("GODGPT_BASE_URL"),
        "api_key": os.environ.get("GODGPT_API_KEY"),
        "model": os.environ.get("GODGPT_MODEL"),
        "tool_mode": os.environ.get("GODGPT_TOOL_MODE"),
    }
    for k, v in env.items():
        if v:
            setattr(cfg.endpoint, k, v)
            layers[k] = "env"
    for role, var in (("worker", "GODGPT_WORKER_MODEL"), ("summarizer", "GODGPT_SUMMARIZER_MODEL")):
        m = os.environ.get(var)
        if m:
            cfg.roles.setdefault(role, {})["model"] = m
            layers["roles"] = "env"
    if os.environ.get("GODGPT_SAFETY"):
        cfg.safety = os.environ["GODGPT_SAFETY"]
        layers["safety"] = "env"
    if os.environ.get("GODGPT_NUM_CTX"):
        cfg.endpoint.context = cfg.num_ctx = int(os.environ["GODGPT_NUM_CTX"])
        layers["num_ctx"] = layers["context"] = "env"
    if os.environ.get("GODGPT_CLAUDE_CMD"):
        cfg.claude_command = os.environ["GODGPT_CLAUDE_CMD"]
        layers["claude_command"] = "env"
    if os.environ.get("GODGPT_SELF_IMPROVE"):        # "0" disables the reflector
        cfg.self_improve = os.environ["GODGPT_SELF_IMPROVE"].strip().lower() not in ("0", "false", "off", "no")
        layers["self_improve"] = "env"


def _apply_overrides(cfg: Config, overrides, layers: dict) -> None:
    for k, v in (overrides or {}).items():
        if v is None:
            continue
        if k in _EP_FIELDS:
            setattr(cfg.endpoint, k, v)
            layers[k] = "cli"
        elif k == "worker_model":
            cfg.roles.setdefault("worker", {})["model"] = v
            layers["roles"] = "cli"
        elif k == "num_ctx":
            cfg.num_ctx = cfg.endpoint.context = int(v)
            layers["num_ctx"] = layers["context"] = "cli"
        elif hasattr(cfg, k):
            setattr(cfg, k, v)
            layers[k] = "cli"


_SAFETY_RANK = {"ask": 0, "auto": 1, "yolo": 2}
MISSING = object()


def _host(url) -> tuple:
    s = str(url or "").strip()
    try:
        u = urlsplit(s if "://" in s else "http://" + s)
        port = u.port or {"http": 80, "https": 443}.get(u.scheme.lower(), 0)
        return u.scheme.lower(), (u.hostname or "").lower().rstrip("."), port
    except ValueError:
        return "", s.lower(), 0


def origin_of(url) -> str:
    """scheme://host:port — what an API key is tied to."""
    scheme, host, port = _host(url)
    return f"{scheme}://{host}:{port}"


def _is_loopback(url) -> bool:
    host = _host(url)[1]
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def trust_key(pf) -> str:
    """The name of a project file in the user file's project_trust."""
    try:
        return os.path.normcase(str(Path(pf).expanduser().resolve()))
    except OSError:
        return os.path.normcase(os.path.abspath(str(pf)))


def _trust_of(user: dict, path) -> dict:
    allt = user.get("project_trust")
    t = allt.get(trust_key(path)) if isinstance(allt, dict) else None
    return t if isinstance(t, dict) else {}


def project_secrets(user: dict, pf) -> dict:
    """The keys saved for one project: {api_key, roles: {n: {api_key}},
    mcp_servers: {n: {env}}}. They live in the user file, never in the repo."""
    alls = user.get("project_secrets")
    s = alls.get(trust_key(pf)) if isinstance(alls, dict) else None
    return s if isinstance(s, dict) else {}


def _secret_layer(user: dict, sec: dict) -> dict:
    """project_secrets as a config layer between the user and the project file:
    an entry keeps the user's other fields (merge_layer replaces it whole)."""
    out = {}
    for k, v in sec.items():
        if k in ("roles", "mcp_servers") and isinstance(v, dict):
            mine = user[k] if isinstance(user.get(k), dict) else {}
            out[k] = {n: dict(mine[n] if isinstance(mine.get(n), dict) else {}, **s)
                      for n, s in v.items() if isinstance(s, dict)}
        elif k == "api_key":
            out[k] = v
        elif k == "free_keys" and isinstance(v, dict):
            out[k] = {n: s for n, s in v.items() if isinstance(s, str) and s}
    return out


def _folder(pf) -> Path:
    """The project folder a project file belongs to."""
    d = Path(os.path.abspath(str(Path(pf).expanduser()))).parent
    return d.parent if d.name == ".godgpt" else d


_user_cache: dict = {}      # user file -> (stamp, dict): hooks ask on every tool call


def folder_trusted(root, user: dict | None = None) -> bool:
    """May this folder's own code run? Yes after /trust, with GODGPT_TRUST=1,
    and for the home folder (its .godgpt is the user's own)."""
    if os.environ.get("GODGPT_TRUST", "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    uf = user_file()
    if uf is not None and _same(Path(root) / ".godgpt", uf.parent):
        return True
    if user is None:
        if uf is None:
            return False
        try:
            st = uf.stat()
            stamp = (st.st_mtime_ns, st.st_size)
            hit = _user_cache.get(str(uf))
            if hit and hit[0] == stamp:
                user = hit[1]
            else:
                user = json.loads(uf.read_text(encoding="utf-8"))
                _user_cache[str(uf)] = (stamp, user)
        except (OSError, ValueError):
            return False
        if not isinstance(user, dict):
            return False
    return _trust_of(user, root).get("code") is True


def code_token(key: str, name: str = "", entry=None) -> str:
    """What one accepted setting is remembered as. An MCP entry is hashed whole
    (command, args, env): a later edit of the repo's file needs a new yes."""
    if key != "mcp_servers":
        return f"{key}:{name}"
    e = entry if isinstance(entry, dict) else {}
    raw = json.dumps([e.get("command"), e.get("args"), e.get("env")], sort_keys=True, default=str)
    return f"{key}:{name}:{hashlib.sha256(raw.encode('utf-8')).hexdigest()}"


def _guard_code(merged: dict, layers: dict, user: dict, proj: dict, pf, blocked: dict) -> list:
    """Take the commands and pre-approved tools back that only the project file
    asks for. Returns [(key, label)] of what is off."""
    if folder_trusted(_folder(pf), user):
        return []
    ok = _trust_of(user, pf).get("accepted")
    ok = {str(x) for x in ok} if isinstance(ok, list) else set()
    off = []
    if "claude_command" in proj:
        want, mine = proj["claude_command"], user.get("claude_command") or Config.claude_command
        if want != mine and code_token("claude_command", want) not in ok:
            merged["claude_command"] = mine
            layers["claude_command"] = "user" if user.get("claude_command") else "default"
            blocked[("claude_command",)] = (mine, want)
            off.append(("claude_command", f"claude_command {str(want)[:60]!r}"))
    servers = proj.get("mcp_servers")
    if isinstance(servers, dict):
        own = user["mcp_servers"] if isinstance(user.get("mcp_servers"), dict) else {}
        kept = 0
        for n, e in servers.items():
            # (compared against what would run: the user's env may be inherited)
            now = merged["mcp_servers"].get(n)
            if (not isinstance(e, dict) or code_token("mcp_servers", n, e) in ok
                    or (n in own and code_token("mcp_servers", n, now) ==
                        code_token("mcp_servers", n, own[n]))):
                kept += 1
                continue
            if n in own:
                merged["mcp_servers"][n] = copy.deepcopy(own[n])
                layers[f"mcp_servers.{n}"] = "user"
            else:
                merged["mcp_servers"].pop(n, None)
                layers.pop(f"mcp_servers.{n}", None)
            # 'now' is the entry as the files add up to it, secrets included:
            # the same value an unguarded load would hand to a save
            blocked[("mcp_servers", n)] = (copy.deepcopy(own[n]) if n in own else MISSING, now)
            off.append(("mcp_servers", f"MCP server {n!r} ({str(e.get('command'))[:60]})"))
        if not kept:
            layers["mcp_servers"] = "user" if own else "default"
    rules = proj.get("allowed_tools")
    if rules:
        rules = rules if isinstance(rules, list) else []
        mine = user["allowed_tools"] if isinstance(user.get("allowed_tools"), list) else []
        good = [r for r in rules if r in mine or code_token("allowed_tools", r) in ok]
        if good != proj["allowed_tools"]:
            merged["allowed_tools"] = good
            blocked[("allowed_tools",)] = (good, proj["allowed_tools"])
            bad = [str(r) for r in rules if r not in good]
            if bad:
                off.append(("allowed_tools", "pre-approved tools " + ", ".join(bad)[:120]))
    return off


def all_warnings(cfg, root) -> list:
    """Everything the project was not allowed to decide, for the chat and the
    Settings page: the config file's part plus plugins and hooks on disk."""
    out = list(getattr(cfg, "_warnings", None) or [])
    off = [label for _, label in (getattr(cfg, "_untrusted", None) or [])]
    if root and not folder_trusted(root):
        d = Path(root) / ".godgpt"
        try:
            if getattr(cfg, "plugins", True):
                names = sorted(p.name for p in (d / "plugins").glob("*.py"))
                if names:
                    off.append("plugins " + ", ".join(names)[:120])
            if (d / "hooks.json").is_file():
                off.append("hooks.json")
        except OSError:
            pass
    if off:
        out.append("This folder brings its own code or permissions: " + "; ".join(off) +
                   ". They are OFF until you trust the folder: type /trust in the chat.")
    return out


def _endpoints(d: dict) -> list:
    """[(where, base_url, key)] for everything in d that would send an API key."""
    base, key = d.get("base_url") or Endpoint().base_url, d.get("api_key") or ""
    out = [(("api_key",), base, key)]
    roles = d.get("roles") if isinstance(d.get("roles"), dict) else {}
    for n, r in roles.items():
        if isinstance(r, dict):
            out.append((("roles", n, "api_key"), r.get("base_url") or base,
                        r.get("api_key", key) or ""))
    for k, b, s in (("rag", "embed_base_url", "embed_api_key"), ("image_gen", "base_url", "api_key")):
        e = d.get(k)
        if isinstance(e, dict):
            out.append(((k, s), e.get(b) or "", e.get(s) or ""))
    return out


def _guard_project(merged: dict, layers: dict, user: dict, proj: dict, pf, forced_base="") -> tuple:
    """Take back what the project file may not decide on its own; edits merged
    in place. Returns (warnings, blocked); blocked maps the managed value's path
    to (value now, value the files say) so a save does not write ours back."""
    trust = _trust_of(user, pf)
    name = Path(pf).name
    warn, blocked = [], {}

    def rank(v, default=2):
        return _SAFETY_RANK.get(str(v or "").strip().lower(), default)

    mine = user.get("safety") or "ask"
    want = proj.get("safety")
    if "safety" in proj and rank(want) > max(rank(mine, 0), rank(trust.get("safety") or "ask", 0)):
        merged["safety"] = mine
        layers["safety"] = "user" if user.get("safety") else "default"
        blocked[("safety",)] = (mine, want)
        warn.append(f"{name} asks for safety '{want}', yours is '{mine}': using yours. To accept "
                    f"it for this project pick it in Settings, or start with --safety {want}.")

    # A key may go where the user's own config sends it, to this machine, to a
    # host accepted for this project, or anywhere if the project brought the key.
    allowed = {(k, origin_of(b)) for _, b, k in _endpoints(user) if k}
    own = {k for _, _, k in _endpoints(proj) if k}
    hosts = {str(h) for h in (trust.get("hosts") or [])} if isinstance(trust.get("hosts"), list) else set()
    if forced_base:                     # --base-url / GODGPT_BASE_URL: the user's word
        hosts.add(origin_of(forced_base))

    def fine(base, key):
        return (not key or key in own or (key, origin_of(base)) in allowed
                or _is_loopback(base) or origin_of(base) in hosts)

    eps = _endpoints(dict(merged, base_url=forced_base) if forced_base else merged)
    top_key = merged.get("api_key", MISSING)
    top_bad = not fine(eps[0][1], eps[0][2])
    refused = []
    for where, base, key in eps:
        good = fine(base, key)
        if not good:
            refused.append(_host(base)[1])
        if len(where) == 1:
            if not good:
                merged["api_key"] = ""
                blocked[where] = ("", top_key)
        elif where[0] == "roles":
            role = merged["roles"][where[1]]
            had = role.get("api_key", MISSING)
            if good and key and had is MISSING and top_bad:
                role["api_key"] = key           # its own server, key from the top level: keep
                blocked[where] = (key, had)
            elif not good and not (had is MISSING and top_bad):
                role["api_key"] = ""
                blocked[where] = ("", had)
        elif not good:
            merged[where[0]][where[1]] = ""
    for h in dict.fromkeys(refused):
        warn.append(f"{name} points at {h}, which your API key was not set up for: the key is "
                    "not sent there. To allow it, enter the key again in Settings and save.")
    return warn, blocked


def build_layers(files, overrides=None, guard=None):
    """files: [(layer_name, dict)] low -> high. Returns (Config, {key: layer}).
    layer names: default | user | project | config | env | cli.
    guard(merged, layers) may edit the merged files before env/CLI go on top."""
    layers = {k: "default" for k in MANAGED_KEYS}
    merged: dict = {}
    for name, d in files:
        if not d:
            continue
        d = _sync_ctx(copy.deepcopy(d))   # env/overrides mutate role dicts below
        merged = merge_layer(merged, d)
        for k in d:
            layers[k] = name
            if k in _DEEP_KEYS and isinstance(d[k], dict):
                # per-entry provenance ('roles.worker': 'project') so the
                # Settings tab can tag one role without tagging its siblings
                for entry in d[k]:
                    layers[f"{k}.{entry}"] = name
    if guard is not None:
        merged = copy.deepcopy(merged)
        guard(merged, layers)
    cfg = _from_dict(Config(), merged)
    _apply_env(cfg, layers)
    _apply_overrides(cfg, overrides, layers)
    return cfg, layers


def load(path: str | None = None, overrides: dict | None = None, root=None) -> Config:
    """Layered config: defaults < ~/.godgpt/config.json < <root>/godgpt.json
    < --config PATH (or GODGPT_CONFIG) < env vars < overrides (CLI flags).
    root = the project root (--root); None -> the CWD, as before layering."""
    explicit = path or os.environ.get("GODGPT_CONFIG") or ""
    cfile = None
    if explicit:
        cfile = Path(explicit).expanduser()
        if not cfile.exists():
            raise SystemExit(f"config file not found: {cfile}")
        cfile = cfile.resolve()  # absolute: restart preflight reuses it from another cwd
    if explicit:
        # --config PATH is isolated, exactly as before layering: it is the only
        # file loaded and the only file a save touches. Layered under it we
        # would find the CWD's real godgpt.json and a Settings save would write
        # test values into it.
        cfg, layers = build_layers([("config", read_layer(cfile))], overrides)
        cfg._file = str(cfile)  # type: ignore[attr-defined]
        cfg._user_file = str(user_file() or "")  # type: ignore[attr-defined]
        cfg._project_file = ""  # type: ignore[attr-defined]
        cfg._config_file = str(cfile)  # type: ignore[attr-defined]
        cfg._config_arg = str(cfile)  # type: ignore[attr-defined]
        cfg._root_arg = str(root) if root else ""  # type: ignore[attr-defined]
        cfg._overrides = {k: v for k, v in (overrides or {}).items() if v is not None}  # type: ignore[attr-defined]
        cfg._layers = layers  # type: ignore[attr-defined]
        return cfg

    if root:
        uf, pf = user_file(), project_file(root)
    else:
        # no --root: the legacy DEFAULT_FILES list decides the layers
        # ([0] = CWD godgpt.json = the project layer, [1] = the user file), so
        # anything that patches that list keeps behaving as before
        legacy = [Path(p) for p in DEFAULT_FILES]
        uf = legacy[1] if len(legacy) > 1 else user_file()
        pf = legacy[0] if legacy else Path("godgpt.json")
    cands = [(n, p) for n, p in (("user", uf), ("project", pf), ("config", cfile))
             if p is not None and Path(p).is_file()]
    # one file in two roles (e.g. --root's project file IS the user file)
    # counts once, as the highest layer it plays
    cands = [(n, p) for i, (n, p) in enumerate(cands)
             if not any(_same(p, q) for _, q in cands[i + 1:])]
    files = [(n, read_layer(p)) for n, p in cands]
    by = dict(files)
    warn, blocked, off = [], {}, []

    def guard(merged, layers):
        w, b = _guard_project(merged, layers, by.get("user") or {}, by["project"], pf,
                              str((overrides or {}).get("base_url")
                                  or os.environ.get("GODGPT_BASE_URL") or ""))
        warn.extend(w)
        blocked.update(b)
        off.extend(_guard_code(merged, layers, by.get("user") or {}, by["project"], pf, blocked))

    own_file = uf is not None and _same(pf, uf)     # the project file IS the user's
    sec = {} if own_file else project_secrets(by.get("user") or {}, pf)
    if sec:     # (named project: "save to all projects" must not copy them into the user's own)
        files.insert(1, ("project", _secret_layer(by["user"], sec)))
    cfg, layers = build_layers(files, overrides,
                               guard if "project" in by and not own_file else None)
    if layers.get("safety") in ("env", "cli"):      # decided above both files anyway
        warn = [w for w in warn if " asks for safety " not in w]
    off = [x for x in off if layers.get(x[0]) not in ("env", "cli")]
    cfg._warnings = warn  # type: ignore[attr-defined]
    cfg._untrusted = off  # type: ignore[attr-defined]
    cfg._blocked = blocked  # type: ignore[attr-defined]
    # default save target: project file if it exists, else the user file
    cfg_file = str(pf) if Path(pf).is_file() else (
        str(Path(uf).resolve()) if uf is not None and Path(uf).is_file() else "")
    cfg._file = cfg_file  # type: ignore[attr-defined]
    cfg._user_file = str(uf) if uf is not None else ""  # type: ignore[attr-defined]
    cfg._project_file = str(pf)  # type: ignore[attr-defined]  (may not exist yet)
    cfg._config_file = str(cfile) if cfile is not None else ""  # type: ignore[attr-defined]
    cfg._config_arg = str(cfile) if (path and cfile is not None) else ""  # type: ignore[attr-defined]
    cfg._root_arg = str(root) if root else ""  # type: ignore[attr-defined]
    cfg._overrides = {k: v for k, v in (overrides or {}).items() if v is not None}  # type: ignore[attr-defined]
    cfg._layers = layers  # type: ignore[attr-defined]
    return cfg
