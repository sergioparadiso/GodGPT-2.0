"""Mask configured API keys in text the agent stores or sends on.

A tool that prints a config file (`cat ~/.godgpt/config.json`) used to put every
key in the model's context, the session file, the chat archive and rag.db. The
values to mask come from the config files themselves, so nothing is guessed from
the shape of a string and ordinary output is left alone."""
from __future__ import annotations

import json
import threading
from pathlib import Path

MASK = "[secret masked]"
# shorter values are placeholders ("ollama", "not-needed") or too common to replace
MIN_LEN = 12

_lock = threading.Lock()
_cache: dict = {}   # path -> ((mtime_ns, size), frozenset of values)


def secret_values(data) -> set:
    """Every string held under a credential-like name, or anywhere in free_keys."""
    from .config import is_secret_key
    out: set = set()

    def walk(node, secret, inherit):
        if isinstance(node, dict):
            for k, v in node.items():
                # free_keys maps provider -> key: the names say nothing
                deep = inherit or k == "free_keys"
                walk(v, deep or is_secret_key(k), deep)
        elif isinstance(node, list):
            for v in node:
                walk(v, secret, inherit)
        elif secret and isinstance(node, str):
            v = node.strip()
            if len(v) >= MIN_LEN and not v.startswith("$"):   # $NAME = an env reference
                out.add(v)

    walk(data, False, False)
    return out


def _file_values(path) -> frozenset:
    p = Path(path)
    try:
        st = p.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return frozenset()
    key = str(p)
    with _lock:
        hit = _cache.get(key)
    if hit and hit[0] == sig:
        return hit[1]
    try:
        vals = frozenset(secret_values(json.loads(p.read_text(encoding="utf-8-sig"))))
    except (OSError, ValueError):
        # half-written or broken file: keep masking what we knew
        return hit[1] if hit else frozenset()
    with _lock:
        _cache[key] = (sig, vals)
    return vals


def mask(text, ctx_or_root=None) -> str:
    """`text` with every configured key replaced by MASK. Never raises."""
    s = str(text if text is not None else "")
    if len(s) < MIN_LEN:
        return s
    vals: set = set()
    try:
        from .config import project_file, user_file
        cfg = getattr(ctx_or_root, "cfg", None)
        # a bare Path HAS .root (the drive letter): only a ctx is asked for it
        root = ctx_or_root.root if cfg is not None else ctx_or_root
        files = [user_file(), project_file(root) if root else None,
                 getattr(cfg, "_config_file", "")]
        for f in files:
            if f:
                try:
                    vals |= _file_values(f)
                except Exception:
                    pass    # one unreadable file must not unmask the others' keys
    except Exception:
        pass    # no config reachable: nothing to mask, but never raise
    # outside any try: vals is a set of strings, this cannot raise; masking
    # must never fail open on a late exception
    for v in sorted(vals, key=len, reverse=True):   # a key may contain another
        if v in s:
            s = s.replace(v, MASK)
    return s
