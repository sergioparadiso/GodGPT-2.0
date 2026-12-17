"""Vector math for the RAG index: packed unit vectors, scoring, clustering.

Vectors are stored as float32 bytes of length 1, so cosine = dot product.
Small indexes are scanned whole. From IVF_MIN vectors on, the index is split
into ~4*sqrt(n) cells and a search reads only the cells nearest to the query
(about a tenth of the vectors). The cells come from e-means, mini-batch k-means
with EMA updates: as good as 25 rounds of classic k-means after 3 passes.

  Bessa et al. 2026, "e-means: outperforming k-means (in one-tenth the epochs)",
  arXiv 2611.09501; reference code: faiss/contrib/e_means (MIT). This is the
  spherical variant with the paper's batch/step laws and mass-based revival.

numpy is optional: without it scoring is plain Python and no cells are built.
"""
from __future__ import annotations

import math
from array import array
from operator import mul

IVF_MIN = 5000          # fewer vectors: an exact scan is fast enough
PROBE = 0.10            # share of the cells a search reads ...
PROBE_MIN = 8           # ... but at least this many
PASSES = 3


def numpy():
    try:
        import numpy as np
        return np
    except ImportError:
        return None


def pack(vec) -> bytes:
    """Any list of numbers -> float32 bytes scaled to length 1."""
    n = math.sqrt(sum(x * x for x in vec)) or 1.0
    return array("f", [x / n for x in vec]).tobytes()


def dots(blobs: list, q: bytes) -> list:
    """Cosine of q with every packed vector; one of another size scores -1."""
    if not blobs:
        return []
    np = numpy()
    if np is not None and all(len(b) == len(q) for b in blobs):
        m = np.frombuffer(b"".join(blobs), dtype=np.float32).reshape(len(blobs), -1)
        return (m @ np.frombuffer(q, dtype=np.float32)).tolist()
    qa, out = array("f", q), []
    for b in blobs:
        out.append(sum(map(mul, array("f", b), qa)) if len(b) == len(q) else -1.0)
    return out


def probes(cells: int) -> int:
    return min(cells, max(PROBE_MIN, math.ceil(cells * PROBE)))


def _unit(np, m):
    return (m / np.maximum(np.linalg.norm(m, axis=1, keepdims=True), 1e-30)).astype(np.float32)


def _nearest(np, x, cents):
    out = np.empty(len(x), dtype=np.int64)
    for i in range(0, len(x), 8192):        # bounds the (rows x cells) table
        out[i:i + 8192] = (x[i:i + 8192] @ cents.T).argmax(1)
    return out


def emeans(x, k: int, passes: int = PASSES, seed: int = 0):
    """k unit centroids (float32) for the unit rows of x."""
    np = numpy()
    n, rng = len(x), np.random.default_rng(seed)
    # batch size and first step from the paper's scaling laws (eq. 7 and 6)
    b = 0.035134 * k ** 0.134749 * n ** 0.876473 * passes ** 0.813344
    b = max(1, min(2 ** round(math.log2(max(b, 1.0))), n // 2))
    step = 0.8244 * k ** -0.4617 * b ** 0.9003 * n ** -0.4498 * passes ** -0.1057
    step = min(max(step, 1e-4), 1.0)
    per_pass = n // b
    total, t = passes * per_pass, 0
    # a centroid is S/N: running sum and running count of the rows it receives
    N = np.full(k, 1e-10)
    S = x[rng.choice(n, k, replace=False)] * N[:, None]
    for p in range(passes):
        order = rng.permutation(n)
        last_s, last_n = np.zeros_like(S), np.zeros(k)
        for i in range(per_pass):
            rows = x[order[i * b:(i + 1) * b if i < per_pass - 1 else n]]
            lab = _nearest(np, rows, _unit(np, S))
            s, c = np.zeros_like(S), np.bincount(lab, minlength=k)
            np.add.at(s, lab, rows)
            if p == passes - 1:
                last_s += s
                last_n += c
            a = step * (0.1 + 0.45 * (1 + math.cos(math.pi * t / total)))
            N = (1 - a) * N + a * c
            S = (1 - a) * S + a * s
            t += 1
            if t % 5 == 0 and t < total:    # revive starved cells: split busy ones
                low = N < 0.1 * N.mean()
                dead, live = np.flatnonzero(low), np.flatnonzero(~low)
                m = min(len(dead), len(live))
                if m:
                    src = rng.choice(live, m, replace=False, p=N[live] / N[live].sum())
                    dst = dead[:m]
                    eps = 1e-3 * rng.choice([-1.0, 1.0], size=(m, S.shape[1]))
                    N[src] /= 2
                    N[dst] = N[src]
                    half = S[src] / 2
                    S[src], S[dst] = half * (1 - eps), half * (1 + eps)
    # closing step: the exact mean of what each cell received in the last pass
    return _unit(np, np.where((last_n > 0)[:, None], last_s, S))


def assign(blobs: list, cents: list) -> list:
    """Nearest centroid (position in cents) of every packed vector."""
    np = numpy()
    m = np.frombuffer(b"".join(blobs), dtype=np.float32).reshape(len(blobs), -1)
    c = np.frombuffer(b"".join(cents), dtype=np.float32).reshape(len(cents), -1)
    return _nearest(np, m, c).tolist()


def build(blobs: list) -> tuple:
    """(centroids as packed vectors, cell of every blob)."""
    np = numpy()
    x = np.frombuffer(b"".join(blobs), dtype=np.float32).reshape(len(blobs), -1)
    cents = emeans(x, max(1, min(len(x) // 8, int(4 * math.sqrt(len(x))))))
    return [c.tobytes() for c in cents], _nearest(np, x, cents).tolist()
