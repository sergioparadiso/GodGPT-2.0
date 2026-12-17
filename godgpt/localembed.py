"""Embedding models GodGPT2 runs by itself: no server, no package to install.

"Static" models (Model2Vec) are one table with a vector per word piece; the
vector of a text is the mean of its pieces. Simpler than a real embedding
model and less precise, but 18 MB, instant on any CPU, and enough to find
text that says the same thing in other words. Files come from Hugging Face on
request, at a pinned revision with known checksums, into ~/.godgpt/models.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import unicodedata
import urllib.request
from pathlib import Path

from .config import user_file
from .vecindex import numpy

BASE = "builtin"                # rag.embed_base_url of these models
HUB = "https://huggingface.co/minishlab"
MODELS = {                      # by Minish, MIT licence
    "blink-code-16M": {
        "about": "code and technical text, English", "repo": "blink-code-16M-int8",
        "rev": "fab6ed20c9564d7c2b285cabcb977b21544bcd2c", "dim": 256, "files": {
            "model.safetensors": (16000088, "afaf3ca9c7b23fe7f15f2b815b3c506f2aa2440c0d0482a2d5c2e453c09aa625"),
            "tokenizer.json": (1565224, "e045b2a8f3fefb32d2a3e3a0b50ef7c9bfa019387513d80cbb17bc4368d964d1")}},
}

_loaded: dict = {}
_lock = threading.Lock()


def folder(name: str) -> Path:
    uf = user_file()
    if name not in MODELS:
        raise ValueError(f"no built-in embedding model '{name}' (there are: {', '.join(MODELS)})")
    if uf is None:
        raise ValueError("no home directory to keep the model in")
    return uf.parent / "models" / name


def size(name: str) -> int:
    return sum(n for n, _ in MODELS[name]["files"].values())


def installed(name: str) -> bool:
    try:
        d = folder(name)
        return all((d / f).stat().st_size == n for f, (n, _) in MODELS[name]["files"].items())
    except (ValueError, OSError):
        return False


def download(name: str, progress=lambda done, total: None):
    """Fetch what is missing of a model. ValueError with a readable reason."""
    d, m, done = folder(name), MODELS[name], 0
    for f, (n, sha) in m["files"].items():
        part = d / f"{f}.{os.getpid()}.part"
        url = f"{HUB}/{m['repo']}/resolve/{m['rev']}/{f}"
        try:
            if (d / f).is_file() and hashlib.sha256((d / f).read_bytes()).hexdigest() == sha:
                done += n
                continue
            d.mkdir(parents=True, exist_ok=True)
            h, got = hashlib.sha256(), 0
            with urllib.request.urlopen(url, timeout=60) as r, open(part, "wb") as out:
                while got <= n and (b := r.read(1 << 18)):
                    out.write(b)
                    h.update(b)
                    got += len(b)
                    progress(done + got, size(name))
            if h.hexdigest() != sha:
                raise ValueError("the file is not the expected one (checksum)")
            os.replace(part, d / f)
        except (OSError, ValueError) as e:
            raise ValueError(f"could not download {url}: {e}") from None
        finally:
            part.unlink(missing_ok=True)
        done += n
    with _lock:
        _loaded.pop(name, None)


# -- the tokenizer: BERT's, lower case, accents stripped --------------------
_WORD = re.compile(r"[!-/:-@\[-`{-~]|[^\s!-/:-@\[-`{-~]+")
_CTRL = {c: None for c in (*range(9), 11, 12, *range(14, 32), 127)}
_chars: dict = {}


def _char(c: str) -> str:
    cat, o = unicodedata.category(c), ord(c)
    if cat == "Mn" or c == "\ufffd" or (cat[0] == "C" and c not in "\t\n\r"):
        return ""
    if cat[0] == "P" or 0x3400 <= o <= 0x4DBF or 0x4E00 <= o <= 0x9FFF \
            or 0xF900 <= o <= 0xFAFF or 0x20000 <= o <= 0x2CEAF:
        return f" {c} "                     # its own word, like ASCII punctuation
    return " " if cat == "Zs" else c


def _words(text: str) -> list:
    if not text.isascii():
        out = []
        for c in unicodedata.normalize("NFD", text):
            if c not in _chars:
                _chars[c] = _char(c)
            out.append(_chars[c])
        text = "".join(out)
    return _WORD.findall(text.translate(_CTRL).lower())


class Static:
    def __init__(self, d: Path, dim: int):
        self.dim = dim
        tok = json.loads((d / "tokenizer.json").read_text(encoding="utf-8"))["model"]
        self.vocab, self.unk = tok["vocab"], tok["vocab"][tok["unk_token"]]
        raw = (d / "model.safetensors").read_bytes()
        n = int.from_bytes(raw[:8], "little")
        t = json.loads(raw[8:8 + n])["embeddings"]
        if t["dtype"] != "I8" or t["shape"] != [len(self.vocab), dim]:
            raise ValueError(f"unexpected table {t}")
        self.table = memoryview(raw)[8 + n:].cast("b")
        np = numpy()
        self.rows = np.frombuffer(self.table, "i1").reshape(-1, dim) if np else None
        self.seen: dict = {}

    def pieces(self, word: str) -> list:
        """Longest known piece first; a word that does not split up is dropped."""
        ids, i, n = [], 0, len(word)
        while i < n and n <= 100:
            for j in range(n, i, -1):
                k = self.vocab.get(word[i:j] if i == 0 else "##" + word[i:j])
                if k is not None:
                    break
            else:
                return []
            ids.append(k)
            i = j
        return [k for k in ids if k != self.unk]

    def ids(self, text: str) -> list:
        out = []
        for w in _words(text):
            p = self.seen.get(w)
            if p is None:
                if len(self.seen) > 200_000:
                    self.seen = {}
                p = self.seen[w] = self.pieces(w)
            out += p
        return out[:8192]

    def encode(self, text: str) -> list:
        ids, d = self.ids(text), self.dim
        if not ids:
            return [0.0] * d
        if self.rows is not None:
            return self.rows[ids].mean(0, dtype="f4").tolist()
        return [sum(c) / len(ids) for c in zip(*(self.table[i * d:i * d + d] for i in ids))]


def encode(name: str, texts: list) -> list:
    if not installed(name):
        folder(name)
        raise ValueError(f"the built-in model {name} is not downloaded yet")
    with _lock:
        if name not in _loaded:
            try:
                _loaded[name] = Static(folder(name), MODELS[name]["dim"])
            except (OSError, ValueError, KeyError) as e:
                raise ValueError(f"{folder(name)} is damaged ({e}): download it again") from None
        m = _loaded[name]
    return [m.encode(t) for t in texts]
