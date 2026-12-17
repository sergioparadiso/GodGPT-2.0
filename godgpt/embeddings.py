"""The embedding model behind RAG: list, download, choose one, ask it.

A model runs on a server (OpenAI-style /v1/embeddings) or in this process
(localembed.py, base url "builtin").

The choice is rag.embed_base_url + rag.embed_model in the config file. A key
typed for a server goes to ~/.godgpt/embed_keys.json under that server's
origin, so it can never be sent to another one and never enters a project.
"""
from __future__ import annotations

import json
import os
import re
import threading
import urllib.error
import urllib.request

from . import localembed
from .config import origin_of, user_file

# /v1/models does not say what a model is for; these names give it away
_LIKELY = re.compile(r"embed|bge|gte[-_]|(^|[-_/])e5[-_]|minilm|arctic|jina|mxbai|voyage", re.I)

# Text these models were trained to see before a query / a document (from their
# model cards); without it they rank worse. First match wins; no match = none.
_SEARCH = "Represent this sentence for searching relevant passages: "
_INSTRUCT = "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:"
_PREFIXES = [(re.compile(p, re.I), q, d) for p, q, d in (
    (r"nomic-embed-code|coderankembed", "Represent this query for searching relevant code: ", ""),
    (r"nomic-embed", "search_query: ", "search_document: "),
    (r"embedding-?gemma", "task: search result | query: ", "title: none | text: "),
    (r"qwen3-embed", _INSTRUCT, ""),
    (r"gte-qwen|(^|[-_/])e5-.*instruct", _INSTRUCT + " ", ""),
    (r"(^|[-_/])e5-", "query: ", "passage: "),
    (r"arctic-embed(2|.*v2)", "query: ", ""),
    (r"arctic-embed|mxbai-embed-large", _SEARCH, ""),
    (r"bge-(small|base|large)-zh", "\u4e3a\u8fd9\u4e2a\u53e5\u5b50\u751f\u6210\u8868\u793a\u4ee5"
                                   "\u7528\u4e8e\u68c0\u7d22\u76f8\u5173\u6587\u7ae0\uff1a", ""),
    (r"bge-(small|base|large)", _SEARCH, ""),
)]

# offered for download when the server is an Ollama that lacks them (MB)
OLLAMA = {"nomic-embed-text": 274, "embeddinggemma": 621, "qwen3-embedding:0.6b": 639, "bge-m3": 1157}


def _rag(cfg) -> dict:
    r = getattr(cfg, "rag", None)
    return r if isinstance(r, dict) else {}


def _keys() -> dict:
    uf = user_file()
    try:
        d = json.loads((uf.parent / "embed_keys.json").read_text(encoding="utf-8"))
    except (AttributeError, OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def key_for(cfg, base_url: str) -> str:
    """The key that belongs to this server: the configured one, one typed for
    it, or the chat's own when chat and embeddings share the server."""
    r, origin = _rag(cfg), origin_of(base_url)
    if r.get("embed_api_key") and origin_of(r.get("embed_base_url")) == origin:
        return str(r["embed_api_key"])
    if _keys().get(origin):
        return str(_keys()[origin])
    ep = cfg.endpoint
    if ep.api_key and default_base(cfg) and origin_of(ep.base_url) == origin:
        return str(ep.api_key)
    return ""


def default_base(cfg) -> str:
    """The chat server's address; '' when the chat has none (claude-cli)."""
    ep = cfg.endpoint
    return "" if str(ep.provider).startswith("claude") else str(ep.base_url or "").strip()


def ollama_base() -> str:
    """Where an Ollama on this machine listens (OLLAMA_HOST may move it)."""
    h = os.environ.get("OLLAMA_HOST", "").strip().rstrip("/")
    scheme, _, host = h.rpartition("://")
    m = re.fullmatch(r"(\[[^\]]*\]|[^:/]*)(?::(\d+))?", host)
    name, port = (m[1], m[2]) if m else ("", "")
    if name in ("", "0.0.0.0", "[::]"):
        name = "127.0.0.1"
    return f"{scheme or 'http'}://{name}:{port or 11434}"


def is_ollama(base: str, timeout: float = 3.0) -> bool:
    try:
        with urllib.request.urlopen(_root(base) + "/api/version", timeout=timeout) as r:
            return bool(json.loads(r.read(2000)).get("version"))
    except (OSError, ValueError, AttributeError):
        return False


def _root(base: str) -> str:
    b = base.strip().rstrip("/")
    return b[:-3].rstrip("/") if b.endswith("/v1") else b


def _server(cfg, typed) -> str:
    """The server meant: typed, saved, an Ollama that runs here, the chat's."""
    base = str(typed or "").strip() or str(_rag(cfg).get("embed_base_url") or "").strip()
    if base and base != localembed.BASE:
        return base
    return ollama_base() if is_ollama(ollama_base(), 1.0) else default_base(cfg)


def prefixes(cfg, model: str) -> tuple:
    """(before a query, before a document). rag.embed_prefixes = {model id:
    [query, document]} is for a model whose name does not say what it is."""
    own = _rag(cfg).get("embed_prefixes")
    own = own.get(model) if isinstance(own, dict) else None
    if isinstance(own, list) and len(own) == 2:
        return str(own[0] or ""), str(own[1] or "")
    return next(((q, d) for rx, q, d in _PREFIXES if rx.search(model)), ("", ""))


def current(cfg) -> dict | None:
    """{base_url, model, api_key, query_prefix, doc_prefix, stamp} when
    embeddings are on; vectors with another stamp cannot be compared."""
    r = _rag(cfg)
    base, model = (str(r.get(k) or "").strip() for k in ("embed_base_url", "embed_model"))
    if not (base and model):
        return None
    if base == localembed.BASE:
        return {"base_url": base, "model": model, "api_key": "", "query_prefix": "",
                "doc_prefix": "", "stamp": f"{base}/{model}"}
    q, d = prefixes(cfg, model)
    return {"base_url": base, "model": model, "api_key": key_for(cfg, base),
            "query_prefix": q, "doc_prefix": d, "stamp": f"{model}\n{d}" if d else model}


def fetch(ec: dict, texts: list, timeout: float) -> list:
    """One vector per text from an OpenAI-style /v1/embeddings. ValueError
    with a readable reason on any failure."""
    if ec["base_url"] == localembed.BASE:
        return localembed.encode(ec["model"], texts)
    url = ec["base_url"].rstrip("/")
    url = (url if url.endswith("/v1") else url + "/v1") + "/embeddings"
    h = {"Content-Type": "application/json"}
    if ec.get("api_key"):
        h["Authorization"] = f"Bearer {ec['api_key']}"
    try:
        req = urllib.request.Request(url, method="POST", headers=h, data=json.dumps(
            {"model": ec["model"], "input": texts}).encode())
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))["data"]
        out = [d["embedding"] for d in sorted(data, key=lambda d: d.get("index", 0))]
    except urllib.error.HTTPError as e:
        try:
            why = " ".join(e.read(600).decode("utf-8", "replace").split())
        except OSError:
            why = ""
        raise ValueError(f"HTTP {e.code} from {url}: {why or e.reason}") from None
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise ValueError(f"{type(e).__name__} from {url}: {e}") from None
    if len(out) != len(texts) or not all(
            isinstance(v, list) and v and isinstance(v[0], (int, float)) for v in out):
        raise ValueError(f"{url} did not answer with one vector per text")
    return out


def models(cfg, base_url: str = "") -> dict:
    """What the server offers, embedding-looking names first; `missing` can be
    downloaded to it. {ok, base_url, models, likely, missing} or {ok: False, error, base_url}."""
    from .serve_cmds import _list_models
    base = _server(cfg, base_url)
    if not base:
        return {"ok": False, "base_url": "", "error": "enter the address of an embeddings server"}
    out = _list_models("openai", base, key_for(cfg, base))      # Ollama has /v1/models too
    if out.get("ok"):
        likely = [m for m in out["models"] if _LIKELY.search(m) and "rerank" not in m.lower()]
        out["likely"] = likely
        out["models"] = likely + [m for m in out["models"] if m not in likely]
        have = {m.removesuffix(":latest") for m in out["models"]}
        out["missing"] = [{"name": m, "mb": mb} for m, mb in OLLAMA.items()
                          if m not in have] if is_ollama(base) else []
    out["base_url"] = base
    return out


def _base_for(cfg, model: str, base_url) -> str:
    if model in localembed.MODELS and not str(base_url or "").strip():
        return localembed.BASE
    return str(base_url or "").strip() if base_url == localembed.BASE else _server(cfg, base_url)


def builtin() -> list:
    return [{"name": n, "about": m["about"], "mb": round(localembed.size(n) / 1e6),
             "ready": localembed.installed(n)} for n, m in localembed.MODELS.items()]


def pull(cfg, model: str, base: str, api_key: str = "", progress=lambda done, total: None):
    """Download a model: a built-in one, or have an Ollama server fetch it.
    Blocks; ValueError with a readable reason."""
    if base == localembed.BASE:
        localembed.download(model, progress)
        return
    if not model or not base or not is_ollama(base):
        raise ValueError(f"{base or 'no server'}: only an Ollama server can download models")
    h, key = {"Content-Type": "application/json"}, api_key or key_for(cfg, base)
    if key:
        h["Authorization"] = f"Bearer {key}"
    layers, last = {}, {}
    try:
        req = urllib.request.Request(_root(base) + "/api/pull", method="POST", headers=h,
                                     data=json.dumps({"model": model}).encode())
        with urllib.request.urlopen(req, timeout=300) as r:
            for line in r:                      # one JSON object per line
                last = json.loads(line) if line.strip() else last
                if last.get("error"):
                    raise ValueError(last["error"])
                if last.get("total"):
                    layers[last.get("digest")] = (int(last.get("completed") or 0), int(last["total"]))
                    progress(*map(sum, zip(*layers.values())))
    except (OSError, ValueError, TypeError, AttributeError) as e:
        raise ValueError(f"{base} could not download {model}: {e}") from None
    if last.get("status") != "success":
        raise ValueError(f"{base} stopped before {model} was complete: try again, it continues")


_dl: dict = {}                  # the one download of this process: {model, done, total, error, active}
_dl_lock = threading.Lock()


def downloading() -> dict:
    with _dl_lock:
        return dict(_dl)


def download(ctx, model: str, base_url: str = "", api_key: str = "") -> str:
    """pull() in the background, then choose(); status() reports how far it is."""
    model, api_key = str(model or "").strip(), str(api_key or "").strip()
    if not model:
        raise ValueError("which model?")
    base, before = _base_for(ctx.cfg, model, base_url), current(ctx.cfg)
    if base == localembed.BASE:
        localembed.folder(model)                # an unknown name fails here, not later
    with _dl_lock:
        if _dl.get("active"):
            raise ValueError(f"{_dl['model']} is still downloading")
        _dl.clear()
        _dl.update(model=model, done=0, total=0, error="", active=True)

    def progress(done, total):
        with _dl_lock:
            _dl.update(done=done, total=total)

    def run():
        err = ""
        try:
            pull(ctx.cfg, model, base, api_key, progress)
            if current(ctx.cfg) == before:      # else the user chose another one meanwhile
                choose(ctx, model, base, api_key)
        except Exception as e:
            err = str(e) or type(e).__name__
        with _dl_lock:
            _dl.update(error=err, active=False)

    threading.Thread(target=run, daemon=True, name="godgpt-embed-download").start()
    return f"downloading {model}"


def choose(ctx, model: str, base_url: str = "", api_key: str = "") -> str:
    """Switch the index to this model ('' = off, BM25 only), save that, and
    embed in the background. The model must answer first: ValueError if not."""
    from .rag import get_rag
    from .serve_cmds import _CFG_LOCK, _load_config_for_merge, _write_json
    cfg, rag = ctx.cfg, get_rag(ctx)
    model, api_key = str(model or "").strip(), str(api_key or "").strip()
    base = _base_for(cfg, model, base_url) if model else ""
    dim = 0
    if model:
        if not base:
            raise ValueError("enter the address of an embeddings server")
        dim = len(fetch({"base_url": base, "model": model,
                         "api_key": api_key or key_for(cfg, base)}, ["hello"], 60)[0])
    with _CFG_LOCK:
        old = _rag(cfg)
        new = {"embed_model": model}
        if model:
            new["embed_base_url"] = base
            if old.get("embed_api_key") and (
                    api_key or origin_of(old.get("embed_base_url")) != origin_of(base)):
                new["embed_api_key"] = ""       # the old server's key stays behind
        uf = user_file()
        if model and api_key and base != localembed.BASE:
            if uf is None:
                raise ValueError("no home directory to keep the key in")
            _write_json(str(uf.parent / "embed_keys.json"), {**_keys(), origin_of(base): api_key})
        path = str(getattr(cfg, "_file", "") or uf or "")
        if path:
            data = _load_config_for_merge(path)
            was = data["rag"] if isinstance(data.get("rag"), dict) else {}
            _write_json(path, {**data, "rag": {**was, **new}})
        cfg.rag = {**old, **new}                # every chat shares this cfg
    where = f" (saved to {path})" if path else " (this session only)"
    if not model:
        return "embeddings off: BM25 only" + where
    threading.Thread(target=rag._seed_rebuild, daemon=True, name="godgpt-rag-seed").start()
    return f"embedding model {model}, {dim} dimensions: indexing in the background" + where
