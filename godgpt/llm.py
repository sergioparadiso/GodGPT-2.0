"""LLM access for GodGPT2.

Two server styles speak the same internal protocol here:
  * Ollama            POST /api/chat            (jsonl streaming, native tool calls)
  * OpenAI-compatible POST /v1/chat/completions (SSE; vLLM, LM Studio, llama.cpp, ...)

Small-model resilience lives in this file:
  * repair_json()          salvages broken tool-call JSON instead of failing the step
  * extract_tool_calls()   accepts text-mode tool blocks (```tool / <tool_call> / XML)
  * tool_mode="auto"       starts native; if the server rejects tools (e.g. vLLM
                           without --enable-auto-tool-choice) it retries the same
                           call in prompt mode and stays there.
"""
from __future__ import annotations

import ast
import http.client
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field


class ProviderError(Exception):
    """Transient/other failure (network, HTTP, bad response).

    Carries machine-readable hints for the caller's retry logic (set as
    instance attrs before raising): .status (HTTP code), .retry_after
    (seconds from Retry-After), .partial (text already streamed before a
    mid-stream drop, so the agent can keep history consistent)."""

    status = None
    retry_after = None
    partial = ""
    ctx_limit = None      # tokens the server's window holds, when it refused for size
    timed_out = False     # nothing came back within cfg.request_timeout
    quota = False         # the account's usage limit is spent: retrying cannot help


# How servers say "this prompt does not fit" (llama.cpp, vLLM, OpenAI, Anthropic)
_OVERFLOW_RE = re.compile(
    r"exceeds? the (?:available |maximum |model'?s? )*context|context[ _](?:length|window|size)[ _]exceed"
    r"|exceed_context_size|maximum context length|maximum model length|prompt is too long", re.I)
_OVERFLOW_NUM = re.compile(
    r"context size \((\d+)|maximum context length (?:is|of) (\d+)"
    r"|maximum model length of (\d+)|>\s*(\d+) maximum|\"n_ctx\"\s*:\s*(\d+)", re.I)


def overflow_limit(err):
    """None when err is not a context overflow; else the window size the server
    named (0 = it refused for size without saying how big the window is)."""
    if getattr(err, "ctx_limit", None) is not None:
        return err.ctx_limit
    text = str(err)
    if not _OVERFLOW_RE.search(text):
        return None
    m = _OVERFLOW_NUM.search(text)
    return int(next(g for g in m.groups() if g)) if m else 0


# (base_url, model) -> window the server itself reported when it refused a
# prompt. The configured context can be wrong (a role saying 262144 on a server
# started with 131072); without this every agent on it runs into the same wall.
_CTX_LIMITS: dict = {}


def note_ctx_limit(ep, limit: int) -> None:
    if limit and int(limit) > 0:
        _CTX_LIMITS[(ep.base_url, ep.model)] = int(limit)


def window_of(ep) -> int:
    """Usable context window of an endpoint: the configured size, or the
    server's own number when that turned out smaller."""
    conf = int(ep.context or 0)
    if getattr(ep, "provider", "") == "free":
        conf = min(conf or 32768, 131072)   # free_router: the pool's smallest window, capped
    known = _CTX_LIMITS.get((ep.base_url, ep.model), 0)
    return min(conf, known) if conf and known else conf or known


class ToolModeUnsupported(ProviderError):
    """The server refused native function calling."""


class Interrupted(Exception):
    """The user stopped this run."""


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict
    raw: str = ""
    repaired: bool = False   # args only became usable after repair_json


@dataclass
class Reply:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    parse_errors: list[str] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning: str = ""            # thinking-channel text, when the model streams one
    # speed of this call (speed_of): server-reported timings when the server
    # sends them (llama-server 'timings', Ollama durations), else measured here
    timing: dict = field(default_factory=dict)


def speed_of(rep: "Reply", t0: float, t_first, t_end: float) -> dict:
    """One model call's speed figures for the UI. `rep.timing` holds what the
    server reported (llama-server keys: prompt_n/prompt_ms/predicted_n/
    predicted_ms/cache_n); without it the figures come from the wall clock:
    time to the first streamed token is the prompt phase, the rest is
    generation. source says which one the numbers are."""
    tm = rep.timing if isinstance(rep.timing, dict) else {}
    out = {"total_ms": round((t_end - t0) * 1000)}
    if t_first is not None:
        out["ttft_ms"] = round((t_first - t0) * 1000)

    def num(k):
        v = tm.get(k)
        return float(v) if isinstance(v, (int, float)) and v >= 0 else None

    gn, gms = num("predicted_n"), num("predicted_ms")
    if gn and gms:
        out.update(source="server", gen_n=int(gn), gen_ms=round(gms),
                   gen_tps=round(gn / (gms / 1000), 1))
        pn, pms = num("prompt_n"), num("prompt_ms")
        if pn is not None:
            out["prompt_n"] = int(pn)
            if pms:
                out.update(prompt_ms=round(pms), prompt_tps=round(pn / (pms / 1000), 1))
        if num("cache_n"):
            out["cached"] = int(num("cache_n"))
        return out
    out["source"] = "client"
    gn = int(rep.completion_tokens or 0)
    if gn:
        out["gen_n"] = gn
        if t_first is not None and t_end - t_first > 0.05:
            out.update(gen_ms=round((t_end - t_first) * 1000),
                       gen_tps=round(gn / (t_end - t_first), 1))
    if rep.prompt_tokens:
        out["prompt_n"] = int(rep.prompt_tokens)
        if t_first is not None and t_first - t0 > 0.01:
            out.update(prompt_ms=round((t_first - t0) * 1000),
                       prompt_tps=round(rep.prompt_tokens / (t_first - t0), 1))
    return out


# --------------------------------------------------------------------------
# JSON repair
# --------------------------------------------------------------------------

_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_-]*[ \t]*\r?\n(.*?)\r?\n?```$", re.S)


def _balanced(s: str) -> str | None:
    """First balanced {...} or [...] substring (string-aware); else from first opener on."""
    starts = [(s.find(c), c) for c in "{["]
    starts = [(i, c) for i, c in starts if i != -1]
    if not starts:
        return None
    i, opener = min(starts)
    closer = "}" if opener == "{" else "]"
    depth, in_str, esc = 0, False, False
    for j in range(i, len(s)):
        c = s[j]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == opener:
            depth += 1
        elif c == closer:
            depth -= 1
            if depth == 0:
                return s[i:j + 1]
    return s[i:]  # unterminated — let later fixups close it


def _segments(s: str, quotes: str = '"'):
    """Split s into (in_string, text) runs; string runs keep their quotes and
    an unterminated string runs to the end."""
    out, start, i, n = [], 0, 0, len(s)
    while i < n:
        q = s[i]
        if q not in quotes:
            i += 1
            continue
        if i > start:
            out.append((False, s[start:i]))
        j, esc = i + 1, False
        while j < n:
            if esc:
                esc = False
            elif s[j] == "\\":
                esc = True
            elif s[j] == q:
                break
            j += 1
        out.append((True, s[i:j + 1]))
        i = start = j + 1
    if start < n:
        out.append((False, s[start:]))
    return out


def _outside(s: str, fn, quotes: str = '"') -> str:
    """fn applied only to the text outside quoted strings: a repair must never
    change a string value (file content 'return True' must not become 'true')."""
    return "".join(t if in_s else fn(t) for in_s, t in _segments(s, quotes))


def _trail(t: str) -> str:                       # trailing commas
    return re.sub(r",(\s*[}\]])", r"\1", t)


def _squote(t: str) -> str:                      # 'key': -> "key":
    return re.sub(r"(\{|,)\s*'((?:[^'\\]|\\.)*)'\s*(:|\s*[,\[\]}])",
                  lambda m: f"{m.group(1)}\"{m.group(2)}\"{m.group(3)}", t)


def _to_json_lits(t: str) -> str:
    t = re.sub(r"\bTrue\b", "true", t)
    t = re.sub(r"\bFalse\b", "false", t)
    return re.sub(r"\bNone\b", "null", t)


def _to_py_lits(t: str) -> str:
    return re.sub(r"\b(true|false|null)\b",
                  lambda m: {"true": "True", "false": "False", "null": "None"}[m.group(1)], t)


def _close(s: str):
    """s plus the closers its still-open { / [ need (string-aware), else None."""
    stack, in_str, esc = [], False, False
    for c in s:
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c in "{[":
            stack.append("}" if c == "{" else "]")
        elif c in "}]":
            if not stack or stack.pop() != c:
                return None
    if in_str or not stack:
        return None
    return s.rstrip() + "".join(reversed(stack))


def _fixups(s: str):
    """Candidate repairs, structural first (trailing commas, missing closers),
    then quote/literal swaps. Every rewrite skips quoted strings."""
    def shapes(x):
        yield x
        x = _outside(x, _trail)
        yield x
        c = _close(x)
        if c:
            yield c
            yield _outside(c, _trail)
    yield from shapes(s)
    t = _outside(s, lambda x: _squote(_trail(x)))
    yield from shapes(t)
    yield from shapes(_outside(t, _to_json_lits, "\"'"))


def repair_json(s):
    """Best-effort parse of a model's JSON blob. Returns dict/list or None.
    json.loads tries every candidate before ast.literal_eval sees any, so a
    repairable JSON blob never takes the Python-literal path."""
    if not s:
        return None
    s = s.strip()
    m = _FENCE_RE.match(s)
    if m:
        s = m.group(1).strip()
    cands = []
    for src in (s, _balanced(s)):
        if src:
            cands.extend(_fixups(src))
    cands = list(dict.fromkeys(cands))
    for cand in cands:
        try:
            v = json.loads(cand)
        except ValueError:
            continue
        if isinstance(v, (dict, list)):
            return v
    for cand in cands:
        try:
            v = ast.literal_eval(_outside(cand, _to_py_lits, "\"'"))
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
            continue
        if isinstance(v, (dict, list)):
            return v
    return None


def _clean_json(s) -> bool:
    """True when json.loads takes the text as-is (fence removed): a clean
    parse, which a repair counter must never count."""
    if not s:
        return False
    s = s.strip()
    m = _FENCE_RE.match(s)
    if m:
        s = m.group(1).strip()
    try:
        json.loads(s)
    except ValueError:
        return False
    return True


def _repair(s):
    """repair_json plus the signal it cannot return: (value, repaired), where
    repaired is True only when strict json.loads of the original failed and a
    candidate produced a usable value. repair_json itself stays as it is."""
    v = repair_json(s)
    return v, v is not None and not _clean_json(s)


# --------------------------------------------------------------------------
# Text-mode tool-call extraction
# --------------------------------------------------------------------------

_TOOL_OPEN = re.compile(r"```(?:tool|tool_call)[ \t]*\r?\n", re.I)  # body: _tool_fences
_JSON_FENCE = re.compile(r"```json[ \t]*\r?\n(.*?)```", re.S | re.I)
_CALL_TAG = re.compile(r"<tool_call\s*>(.*?)</tool_call\s*>", re.S | re.I)
_FN_TAG = re.compile(r"<function\s*=\s*[\"']?([\w.\-]+)[\"']?\s*>(.*?)</function\s*>", re.S | re.I)
_PARAM_TAG = re.compile(r"<parameter\s*=\s*[\"']?([\w.\-]+)[\"']?\s*>(.*?)</parameter\s*>", re.S | re.I)


def _coerce_ex(v: str):
    """(value, repaired) for one <parameter> body: repaired flags a {/[ value
    that only parsed after repair_json."""
    v = v.strip()
    low = v.lower()
    if low in ("true", "false"):
        return low == "true", False
    if re.fullmatch(r"-?\d+", v):
        return int(v), False
    if re.fullmatch(r"-?\d+\.\d+", v):
        return float(v), False
    if v[:1] in "{[":
        j, fixed = _repair(v)
        return (v, False) if j is None else (j, fixed)
    return v, False


def _spec_ex(obj):
    """dict -> (name, args, repaired) if it looks like a tool call, else None.
    repaired flags an arguments string strict json.loads could not read."""
    if not isinstance(obj, dict):
        return None
    name = obj.get("name") or obj.get("tool") or obj.get("tool_name") or obj.get("function")
    if not isinstance(name, str) or not name:
        return None
    args = obj.get("arguments", obj.get("args", obj.get("parameters", obj.get("input"))))
    fixed = False
    if args is None:
        args = {}
    if isinstance(args, str):
        args, fixed = _repair(args)
        if args is None:
            return None
    if not isinstance(args, dict):
        args = {}
    return name, args, fixed


_ARG_KEYS = ("arguments", "args", "parameters", "input")


def _call_shaped(obj, name, known) -> bool:
    """Lenient sources (```json fences, a bare JSON reply) are calls only when
    they look like one: a registered tool name if the caller passed the tool
    list, else a name plus an arguments key. A package.json shown in an answer
    ({"name": "my-app", "version": ...}) is not a call to 'my-app'."""
    if known is not None:
        return name in known
    return any(k in obj for k in _ARG_KEYS)


def _fence_end(text: str, b: int) -> int:
    """Index of the ``` closing a tool block whose body starts at b: the first
    one outside a JSON string, so a code fence inside an argument (a README's
    content) does not cut the block short. -1 if the block is never closed."""
    in_str, esc = False, False
    for i in range(b, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "`" and text.startswith("```", i):
            return i
    # an unbalanced quote (broken JSON): fall back to the first fence at all
    return text.find("```", b) if in_str else -1


def _tool_fences(text: str):
    """(inner, whole, closed) for each ```tool / ```tool_call block."""
    pos = 0
    while True:
        m = _TOOL_OPEN.search(text, pos)
        if not m:
            return
        end = _fence_end(text, m.end())
        if end == -1:
            yield text[m.end():], text[m.start():], False
            return
        yield text[m.end():end], text[m.start():end + 3], True
        pos = end + 3


def extract_tool_calls(text: str, known=None):
    """Returns (calls, errors, stripped_text).

    calls:  [{"name","args","raw","repaired"}]
    errors: raw snippets that looked like tool blocks but didn't parse
    known:  optional tool names; a ```json / bare-JSON reply is a call only if it names one
    """
    known = None if known is None else set(known)
    calls, errors, spans = [], [], []

    def add(name, args, raw, whole, repaired=False):
        calls.append({"name": name, "args": args, "raw": raw, "repaired": repaired})
        spans.append(whole)

    def from_json_block(inner, whole, strict):
        obj, rep = _repair(inner)
        spec = _spec_ex(obj)
        if spec and not strict and not _call_shaped(obj, spec[0], known):
            spec = None             # plain JSON in an answer, not a call
        if spec:
            add(spec[0], spec[1], inner.strip(), whole, repaired=rep or spec[2])
        elif strict:
            errors.append(inner.strip()[:300])

    for inner, whole, closed in _tool_fences(text):
        if closed:
            from_json_block(inner, whole, strict=True)
        else:                       # cut off before its closing fence: not a call
            errors.append(("unclosed ```tool block: " + inner.strip())[:300])
    for m in _CALL_TAG.finditer(text):
        inner = m.group(1)
        if "<function" in inner.lower():
            fm = _FN_TAG.search(inner)
            if fm:
                pars = [(pm.group(1), _coerce_ex(pm.group(2)))
                        for pm in _PARAM_TAG.finditer(fm.group(2))]
                add(fm.group(1), {k: val for k, (val, _r) in pars},
                    fm.group(2).strip(), m.group(0),
                    repaired=any(r for _k, (_v, r) in pars))
            else:
                errors.append(inner.strip()[:300])
        else:
            from_json_block(inner, m.group(0), strict=True)
    if not calls and not errors:
        for m in _JSON_FENCE.finditer(text):  # ```json blocks count only if call-shaped (silent otherwise)
            from_json_block(m.group(1), m.group(0), strict=False)
    if not calls and not errors:
        t = text.strip()
        if t.startswith("{") and len(t) < 1500:  # the whole message is one bare call
            from_json_block(t, text, strict=False)
            if not calls:
                return [], [], text

    stripped = text
    for sp in spans:
        stripped = stripped.replace(sp, "", 1)
    return calls, errors, stripped.strip()


class MarkerFilter:
    """Streams text live but stops at the first tool-block marker (prompt mode)."""

    MARKERS = ("<tool", "<invoke", "```tool", '{"name":', '{"name":', "```tool_call")

    def __init__(self, emit=None):
        self.emit = emit
        self.buf = ""
        self.dead = False

    def feed(self, s: str):
        if self.dead:
            return
        self.buf += s
        low = self.buf.lower()
        cut = -1
        for mk in self.MARKERS:
            i = low.find(mk)
            if i != -1 and (cut == -1 or i < cut):
                cut = i
        if cut != -1:
            self.dead = True
            if cut and self.emit:
                self.emit(self.buf[:cut])
            self.buf = ""
            return
        hold = 0
        tail = low[-20:]
        for mk in self.MARKERS:
            for k in range(min(len(mk) - 1, len(tail)), 0, -1):
                if tail.endswith(mk[:k]):
                    hold = max(hold, k)
                    break
        safe = len(self.buf) - hold
        if safe > 0:
            if self.emit:
                self.emit(self.buf[:safe])
            self.buf = self.buf[safe:]
        elif len(self.buf) > 600:  # never seen a marker: give up buffering
            if self.emit:
                self.emit(self.buf)
            self.buf = ""

    def flush(self):
        """Emit the held-back tail at end of stream (unless a marker killed us)."""
        if not self.dead and self.buf and self.emit:
            self.emit(self.buf)
        self.buf = ""


# --------------------------------------------------------------------------
# Message wire formats
# --------------------------------------------------------------------------

def _text_of(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for p in content:
        if p.get("type") == "text":
            parts.append(p.get("text", ""))
        elif p.get("type") == "image":
            parts.append("[image attached]")
    return "\n".join(parts)


def _ollama_parts(content):
    if not isinstance(content, list):
        return content or "", []
    texts, imgs = [], []
    for p in _unstub(content):
        if p.get("type") == "text":
            texts.append(p.get("text", ""))
        elif p.get("type") == "image":
            u = p.get("data_url", "")
            if "," in u:
                u = u.split(",", 1)[1]
            imgs.append(u)
    return "\n".join(texts), imgs


def _unstub(content: list) -> list:
    # belt and braces for agent.unstub_part: a disk-copy image stub sent as an
    # image makes the server 400 the whole request, turn after turn
    from .agent import unstub_part
    return [unstub_part(p) for p in content]


# Cloudflare-fronted APIs (Groq, ...) answer 403 'error 1010: Access denied'
# to Python's default User-Agent: every request to a model server names itself
USER_AGENT = "GodGPT/1.0 (+https://github.com/sergioparadiso/GodGPT-2.0)"


# Most recent image parts sent per request: every kept image used to ride on
# every call (restored after a restart, never capped) - MBs per request.
# claude_cli caps its own path (_IMG_MAX).
WIRE_IMG_MAX = 4
# Old images leave in pairs: each time one leaves, an older message changes and
# the server has to read everything after it again.
_IMG_DROP_STEP = 2


def _cap_images(msgs, keep: int = WIRE_IMG_MAX) -> list:
    """msgs with at most the newest `keep` real image parts, older ones turned
    into a short text note (_IMG_DROP_STEP at a time); the caller's list and
    dicts are never mutated."""
    from .agent import is_image_stub
    out, found = list(msgs), []
    for i, m in enumerate(out):
        c = m.get("content")
        if not isinstance(c, list) or m.get("role") == "tool" or \
                (m.get("role") == "assistant" and m.get("tool_calls")):
            continue   # those go out as text only
        found += [(i, j) for j, p in enumerate(c) if isinstance(p, dict)
                  and p.get("type") == "image" and not is_image_stub(p)]
    over = len(found) - keep
    if over <= 0:
        return out
    drop = -(-over // _IMG_DROP_STEP) * _IMG_DROP_STEP
    if drop > len(found) or found[drop - 1][0] == found[-1][0]:
        drop = over    # never give up an image of the newest message for the rounding
    for i, j in found[:drop]:
        parts = list(out[i]["content"])
        name = parts[j].get("name") or "image"
        parts[j] = {"type": "text", "text": f"[{name} attached earlier - not resent]"}
        out[i] = dict(out[i], content=parts)
    return out


def wire_native(msgs, style: str):
    msgs = _cap_images(msgs)
    out = []
    for m in msgs:
        role, content = m["role"], m.get("content")
        if role == "tool":
            if style == "ollama":
                out.append({"role": "tool", "content": _text_of(content)})
            else:
                out.append({"role": "tool", "tool_call_id": m.get("tool_call_id", ""),
                            "content": _text_of(content)})
        elif role == "assistant" and m.get("tool_calls"):
            tcs = m["tool_calls"]
            if style == "ollama":
                out.append({"role": "assistant", "content": _text_of(content),
                            "tool_calls": [{"function": {"name": t["name"], "arguments": t["args"]}} for t in tcs]})
            else:
                out.append({"role": "assistant",
                            "content": _text_of(content) or None,
                            "tool_calls": [{"id": t["id"], "type": "function",
                                            "function": {"name": t["name"],
                                                         "arguments": json.dumps(t["args"], ensure_ascii=False)}}
                                           for t in tcs]})
        else:
            if style == "ollama":
                text, imgs = _ollama_parts(content)
                mm = {"role": role, "content": text}
                if imgs:
                    mm["images"] = imgs
                out.append(mm)
            else:
                if isinstance(content, str) or content is None:
                    out.append({"role": role, "content": content or ""})
                else:
                    parts = []
                    for p in _unstub(content):
                        if p.get("type") == "image":
                            parts.append({"type": "image_url", "image_url": {"url": p.get("data_url", "")}})
                        else:
                            parts.append({"type": "text", "text": p.get("text", "")})
                    out.append({"role": role, "content": parts})
    return out


def wire_prompt(msgs):
    out = []
    for m in msgs:
        role, content = m["role"], m.get("content")
        if role == "tool":
            out.append({"role": "user",
                        "content": f'<tool_result name="{m.get("name", "tool")}">\n{_text_of(content)}\n</tool_result>'})
        else:
            out.append({"role": role, "content": _text_of(content)})
    return out


# --------------------------------------------------------------------------
# Providers
# --------------------------------------------------------------------------

_TOOL_REJECT_MARKERS = ("auto-tool-choice", "auto tool choice", "tool-call-parser", "tool call parser",
                        "does not support tools", "tool_choice", "function calling")
# the server ACCEPTED native tools but its own parser choked on the model's
# arguments (ollama: "error parsing tool call" / "invalid arguments in call to
# tool"). The raw text never reaches repair_json, so for an auto provider this
# is a tool-mode failure too: downgrade to text blocks, where salvage runs.
_TOOL_PARSE_MARKERS = ("error parsing tool call", "invalid arguments in call to tool",
                       "failed to parse tool call")


class Provider:
    style = "openai"

    def __init__(self, ep, cfg):
        self.ep, self.cfg = ep, cfg
        self.native = ep.tool_mode in ("native", "auto")
        self.auto = ep.tool_mode == "auto"
        self.downgraded = False
        # guards the native/downgraded flip: parallel worker threads share the
        # cached provider and read .native mid-step (a torn read could hand
        # one thread a half-flipped tool mode)
        self._mode_lock = threading.Lock()

    def downgrade_to_prompt(self) -> None:
        """Flip to prompt mode under the mode lock (idempotent)."""
        with self._mode_lock:
            self.native = False
            self.downgraded = True

    # -- public -------------------------------------------------------------
    # chat() takes on_progress (prompt-processing progress: llama-server's real
    # prompt_progress, ESTIMATED from the measured prefill speed on other
    # OpenAI-compatible servers): the agent passes it only to providers that say so here
    supports_progress = True
    # chat() takes on_tool_draft (a native tool call while its arguments are
    # still streaming: {index, id, name, chars, tail}, throttled) so the UI can
    # show "writing edit_file…" instead of a frozen screen. Same opt-in rule.
    supports_tool_draft = True

    def chat(self, msgs, tools=(), *, model=None, temperature=None, on_delta=None, interrupt=None,
             use_tools=None, on_reasoning=None, on_progress=None, on_tool_draft=None):
        model = model or self.ep.model
        temp = self.cfg.temperature if temperature is None else temperature
        tools = list(tools) if tools else []
        # One mode per call. An auto provider whose server rejects native tools
        # flips to prompt mode and RE-RAISES: the agent must rebuild the request
        # (FORMAT_SPEC in the system prompt, no schemas). Retrying here with the
        # native-built messages made the model answer in prose and end the turn.
        # snapshot the mode ONCE at the top of the call: parallel worker
        # threads share this provider and another thread may flip native
        # mid-call (downgrade) — reading it per-step would mix tool modes
        modes = [bool(self.native)]
        for want_native in modes:
            cb = on_delta
            if not want_native and on_delta is not None and self.auto:
                # prompt-mode retry after a native failure: stream the prose
                # but NEVER the raw ```tool blocks — MarkerFilter cuts at the
                # first marker (the agent re-emits the clean text at final)
                filt = MarkerFilter(on_delta)
                cb = filt.feed
            else:
                filt = None
            payload = self._payload(msgs, tools if want_native else [], model, temp, want_native)
            # only a native call streams tool arguments; passed only when set
            # (stubbed _request()s keep their old signature)
            draft_kw = {"on_tool_draft": on_tool_draft} if (on_tool_draft is not None and want_native) else {}
            # speed: the first streamed token (answer or thinking) ends the
            # prompt phase. Wrapping the callbacks costs one compare per delta.
            t0, first = time.monotonic(), []

            def mark(fn):
                if fn is None:
                    return None

                def wrapped(t):
                    if not first:
                        first.append(time.monotonic())
                    fn(t)
                return wrapped
            try:
                try:
                    reply = self._request(payload, mark(cb),
                                          interrupt, bool(tools) and want_native,
                                          on_reasoning=mark(on_reasoning),
                                          on_progress=on_progress, **draft_kw)
                    vision_off = False
                except ProviderError as e:
                    # the server cannot read images (llama-server without
                    # mmproj, a text-only model) but the history holds one:
                    # every later call would fail the same way and the chat
                    # is dead. Remember it for this server, send the images
                    # as a short text note instead, and ask once more.
                    if not (getattr(e, "no_vision", False) and _has_images(payload)):
                        raise
                    NO_VISION.add(self.ep.base_url)
                    payload = self._payload(msgs, tools if want_native else [], model, temp, want_native)
                    t0 = time.monotonic()
                    first.clear()
                    reply = self._request(payload, mark(cb),
                                          interrupt, bool(tools) and want_native,
                                          on_reasoning=mark(on_reasoning),
                                          on_progress=on_progress, **draft_kw)
                    vision_off = True
                reply.vision_off = vision_off
                try:
                    reply.timing = speed_of(reply, t0, first[0] if first else None,
                                            time.monotonic())
                except Exception:
                    reply.timing = {}
                if filt:
                    filt.flush()      # emit whatever the filter was holding back
                # self.native is NOT written back here: another thread may have
                # downgraded this shared provider while this call was running
                return reply
            except ToolModeUnsupported:
                self.downgrade_to_prompt()
                raise
        raise ProviderError("no tool mode to try")  # unreachable: modes is never empty

    # -- transport ----------------------------------------------------------
    def _url(self):
        raise NotImplementedError

    def _headers(self):
        h = {"Content-Type": "application/json", "Accept": "text/event-stream, application/x-ndjson, */*",
             "User-Agent": USER_AGENT}
        if self.ep.api_key:
            h["Authorization"] = f"Bearer {self.ep.api_key}"
        return h

    def _payload(self, msgs, tools, model, temp, native):
        wired = wire_native(msgs, self.style) if native else wire_prompt(msgs)
        ep = getattr(self, "ep", None)
        if getattr(ep, "base_url", None) in NO_VISION or not getattr(ep, "vision", True):
            wired = _strip_images(wired)
        return {"model": model, "messages": wired}

    def _consume(self, obj, st, on_delta, on_reasoning=None):
        raise NotImplementedError

    def _finalize(self, st) -> Reply:
        rep = Reply(text="".join(st["text"]))
        rep.reasoning = "".join(st.get("reasoning") or "")
        rep.prompt_tokens = st.get("usage", {}).get("prompt", 0)
        rep.completion_tokens = st.get("usage", {}).get("completion", 0)
        if isinstance(st.get("timings"), dict):
            rep.timing = dict(st["timings"])   # raw server figures; chat() turns them into speed_of
        for c in st["calls"]:
            name, raw, args = c["name"], c.get("raw") or "", c.get("args")
            fixed = False
            if not isinstance(args, dict):
                if raw.strip():
                    args, fixed = _repair(raw)
                else:
                    args = {}
            if not isinstance(args, dict):
                rep.parse_errors.append(f"{name}: unparseable arguments: {raw[:200]}")
                continue
            if not name:
                continue
            rep.tool_calls.append(ToolCall(id=c.get("id") or f"c{len(rep.tool_calls)}",
                                          name=name, args=args, raw=raw,
                                          repaired=fixed))
        return rep

    def _request(self, payload, on_delta, interrupt, used_tools, on_reasoning=None,
                 on_progress=None, on_chunk=None, on_tool_draft=None) -> Reply:
        """The HTTP exchange runs on a helper thread so Stop is instant even
        while the server is still chewing a long prompt (no bytes arrive, so
        a check inside the read loop would never run). On interrupt we shut
        the socket down — vLLM and Ollama abort the generation on disconnect —
        and the abandoned thread is muted so no stale delta leaks into the
        next run."""
        if interrupt is None:
            return self._request_sync(payload, on_delta, None, used_tools, {},
                                      on_reasoning=on_reasoning, on_progress=on_progress, on_chunk=on_chunk,
                                      on_tool_draft=on_tool_draft)
        cancel = threading.Event()
        done = threading.Event()
        box: dict = {}

        def guarded(t):
            if not cancel.is_set():
                on_delta(t)

        def guarded_r(t):
            if not cancel.is_set() and on_reasoning:
                on_reasoning(t)

        def guarded_p(p):
            if not cancel.is_set() and on_progress:
                on_progress(p)

        def guarded_t(d):
            if not cancel.is_set() and on_tool_draft:
                on_tool_draft(d)

        def body():
            try:
                box["reply"] = self._request_sync(payload, guarded if on_delta else None,
                                                  cancel, used_tools, box,
                                                  on_reasoning=(guarded_r if on_reasoning else None),
                                                  on_progress=(guarded_p if on_progress else None), on_chunk=on_chunk,
                                                  on_tool_draft=(guarded_t if on_tool_draft else None))
            except BaseException as e:  # handed to the caller's thread below
                box["err"] = e
            finally:
                done.set()

        threading.Thread(target=body, daemon=True, name="godgpt-llm").start()
        while not done.wait(0.1):
            if interrupt.is_set():
                cancel.set()
                _abort_response(box.get("resp"))
                raise Interrupted()
        if "err" in box:
            raise box["err"]
        return box["reply"]

    def _request_sync(self, payload, on_delta, interrupt, used_tools, box,
                      on_reasoning=None, on_progress=None, on_chunk=None, on_tool_draft=None) -> Reply:
        url = self._url()
        req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                     method="POST", headers=self._headers())
        try:
            resp = urllib.request.urlopen(req, timeout=self.cfg.request_timeout)
            box["resp"] = resp
            if interrupt is not None and interrupt.is_set():  # stopped while waiting for headers
                _abort_response(resp)
                resp.close()
                raise Interrupted()
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read(4000).decode("utf-8", "replace")
            except Exception:
                pass
            low = body.lower()
            over = overflow_limit(body) if e.code in (400, 413, 422, 500) else None
            if over is None and used_tools and (
                    (e.code in (400, 404, 422) and any(k in low for k in _TOOL_REJECT_MARKERS))
                    or any(k in low for k in _TOOL_PARSE_MARKERS)):
                raise ToolModeUnsupported(f"server rejected native tool calling (HTTP {e.code}): {_snippet(body)}")
            hint = ""
            if e.code == 401:
                hint = " — wrong or missing api_key"
            elif e.code == 404:
                hint = " — check base_url (ollama root, or vLLM root without /v1)"
            # OpenAI-style servers wrap the real reason in {"error": {...}};
            # show that sentence, not the JSON shell (the error line is a
            # primary UX surface — it must read like a person, not a log)
            shown = body
            try:
                err = json.loads(body).get("error")
                if isinstance(err, dict) and err.get("message"):
                    shown = str(err["message"])
                elif isinstance(err, str) and err:
                    shown = err
            except ValueError:
                pass
            err = ProviderError(f"HTTP {e.code} from {url}: {_snippet(shown)}{hint}")
            # machine-readable hints so the agent loop can back off instead of
            # hammering a throttling server (Retry-After, when parseable)
            err.status = e.code
            err.no_vision = any(k in low for k in _NO_VISION_MARKERS)
            err.ctx_limit = over
            try:
                ra = e.headers.get("Retry-After") if e.headers else None
                if ra:
                    err.retry_after = float(ra)
            except (TypeError, ValueError, AttributeError):
                pass
            raise err
        except (urllib.error.URLError, OSError) as e:
            err = ProviderError(f"cannot reach {url} ({e.reason if hasattr(e, 'reason') else e})"
                                " — is the server up?")
            # connection-level failure (server down/restarting/overloaded):
            # mark it retryable so the agent loop backs off instead of killing
            # the turn — a busy local server clears on its own
            err.transient = True
            why = getattr(e, "reason", e)
            err.timed_out = isinstance(why, TimeoutError) or "timed out" in str(why)
            raise err
        st = {"text": [], "calls": [], "usage": {}, "reasoning": [], "on_progress": on_progress, "on_chunk": on_chunk,
              "on_tool_draft": on_tool_draft}
        try:
            with resp:
                for raw in resp:
                    if interrupt is not None and interrupt.is_set():
                        raise Interrupted()
                    line = raw.decode("utf-8", "replace").strip()
                    if not line:
                        continue
                    if line.startswith("data:"):
                        line = line[5:].strip()
                    if line == "[DONE]":
                        break
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    oc = st.pop("on_chunk", None)
                    if oc is not None:   # first parsed chunk: the prompt phase is over
                        oc()
                    self._consume(obj, st, on_delta, on_reasoning)
        except Interrupted:
            raise
        except (OSError, http.client.HTTPException) as e:
            if interrupt is not None and interrupt.is_set():
                raise Interrupted()   # our own socket abort, not a failure
            # Mid-stream connection reset (endpoint hiccup, model reload,
            # too many parallel streams). A raw ConnectionResetError escaping
            # here crashed whole agent runs ("worker crashed"); as a
            # ProviderError the caller's retry/fallback logic can handle it.
            got = " (partial output was already streamed)" if (st["text"] or st["calls"]) else ""
            err = ProviderError(f"connection to {url} dropped mid-stream ({e}){got}")
            # hand the half-answer to the caller so it can go into history —
            # the user saw it; without this the model has no trace of it
            err.partial = "".join(st["text"])
            # a mid-stream reset IS transient (endpoint hiccup / model reload /
            # too many parallel streams): mark it so the agent's retry/fallback
            # logic may attempt ONE silent retry instead of pushing the
            # half-answer and ending the turn
            err.transient = True
            raise err
        return self._finalize(st)


def _abort_response(resp) -> None:
    """Unblock a reader parked in recv() on another thread. shutdown() rather
    than close(): closing the buffered reader would wait on the lock that very
    reader holds."""
    if resp is None:
        return
    try:
        resp.fp.raw._sock.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass


def _throttled(fn):
    return None  # in fallback we re-emit the final text from the agent side


def _snippet(body: str) -> str:
    body = re.sub(r"\s+", " ", body or "").strip()
    return body[:280] or "(empty body)"


def _json_args(raw):
    """Parse a streamed raw-args buffer to a dict, or None. Used to merge a
    later dict fragment onto keys already accumulated as text."""
    try:
        v = json.loads(str(raw or ""))
        return v if isinstance(v, dict) else None
    except (ValueError, TypeError):
        return None


class OllamaProvider(Provider):
    style = "ollama"

    def _url(self):
        return self.ep.base_url.rstrip("/") + "/api/chat"

    def _payload(self, msgs, tools, model, temp, native):
        p = super()._payload(msgs, tools, model, temp, native)
        p.update({"stream": True, "keep_alive": self.cfg.keep_alive,
                  "options": {"temperature": temp,
                              # the endpoint's own window (role, profile, chat override) first
                              "num_ctx": int(getattr(self.ep, "context", 0) or 0) or self.cfg.num_ctx}})
        think = ollama_think(think_for(self), model)   # None = auto: not sent
        if think is not None:
            p["think"] = think
        if tools:
            p["tools"] = tools
        return p

    def _consume(self, obj, st, on_delta, on_reasoning=None):
        if obj.get("error"):
            err = str(obj["error"])
            # only a native-tools request can make ollama parse tool calls, so
            # this marker means: tools on, model's arguments unparseable
            if any(k in err.lower() for k in _TOOL_PARSE_MARKERS):
                raise ToolModeUnsupported(f"ollama could not parse the model's native tool call: {err}")
            raise ProviderError(f"ollama: {err}")
        m = obj.get("message") or {}
        th = m.get("thinking") or ""
        if th:
            st.setdefault("reasoning", []).append(th)
            if on_reasoning:
                on_reasoning(th)
        c = m.get("content") or ""
        if c:
            st["text"].append(c)
            if on_delta:
                on_delta(c)
        for it in m.get("tool_calls") or []:
            f = it.get("function") or {}
            name = f.get("name") or ""
            args = f.get("arguments")
            # route arg fragments by tool_call index when present: appending
            # every unnamed fragment to the LAST opened call merged two
            # parallel calls into one with concatenated args
            idx = it.get("index")
            cur = None
            if isinstance(idx, int) and st.get("byidx"):
                cur = st["byidx"].get(idx)
            if name:
                entry = {"id": it.get("id") or f"c{len(st['calls'])}", "name": name,
                         "args": args if isinstance(args, dict) else None,
                         "raw": args if isinstance(args, str) else (json.dumps(args) if args else "")}
                st["calls"].append(entry)
                if isinstance(idx, int):
                    st.setdefault("byidx", {})[idx] = entry
            else:
                cur = cur or (st["calls"][-1] if st["calls"] else None)
                if cur is None:
                    continue
                if isinstance(args, dict) and args:
                    # fragments must MERGE: a server that streams the same
                    # tool_call index twice with partial dicts ({"path":…}
                    # then {"mode":…}) used to lose every earlier key
                    base = cur.get("args")
                    cur["args"] = {**(base if isinstance(base, dict)
                                     else _json_args(cur.get("raw")) or {}), **args}
                    cur["raw"] = json.dumps(cur["args"])
                elif isinstance(args, str):
                    cur["raw"] += args
        if obj.get("done"):
            st["usage"] = {"prompt": obj.get("prompt_eval_count", 0), "completion": obj.get("eval_count", 0)}
            # Ollama reports durations in nanoseconds: same keys as llama-server
            try:
                st["timings"] = {"prompt_n": int(obj.get("prompt_eval_count") or 0),
                                 "prompt_ms": float(obj.get("prompt_eval_duration") or 0) / 1e6,
                                 "predicted_n": int(obj.get("eval_count") or 0),
                                 "predicted_ms": float(obj.get("eval_duration") or 0) / 1e6}
            except (TypeError, ValueError):
                pass


class OpenAIProvider(Provider):
    style = "openai"

    def _url(self):
        from .providers import api_url   # one URL rule for chat + models
        return api_url(self.ep.base_url, "chat/completions")

    def _payload(self, msgs, tools, model, temp, native):
        p = super()._payload(msgs, tools, model, temp, native)
        p.update({"temperature": temp, "stream": True, "stream_options": {"include_usage": True}})
        if self._url() in _LLAMA_URLS:
            p["return_progress"] = True   # llama-server: prompt_progress chunks
        if self.cfg.max_tokens:
            p["max_tokens"] = self.cfg.max_tokens
        ep = getattr(self, "ep", None)
        url = getattr(ep, "base_url", None)
        if (not getattr(self, "no_think", False) and getattr(ep, "provider", "") != "free"
                and url not in NO_THINK_PARAMS):
            gone = NO_THINK_KEYS.get(url, ())     # only the field(s) this server refused
            p.update({k: v for k, v in openai_think(think_for(self), model).items() if k not in gone})
            alt = EFFORT_ALTS.get(url)            # a value this server accepts (learned on a 400)
            if alt and p.get("reasoning_effort") in alt:
                p["reasoning_effort"] = alt[p["reasoning_effort"]]
        if tools:
            p["tools"] = tools
            p["tool_choice"] = "auto"
        return p

    def _request(self, payload, on_delta, interrupt, used_tools, on_reasoning=None,
                 on_progress=None, on_chunk=None, on_tool_draft=None) -> Reply:
        """A server that refuses reasoning_effort / chat_template_kwargs (400/422
        naming one) is asked ONCE more without the field it named (both when
        unclear), and that field is never sent to this base_url again - unless
        the refusal only rejects the VALUE of reasoning_effort and lists the
        supported ones: then the nearest supported value is retried and kept."""
        kw = {"on_reasoning": on_reasoning, "on_progress": on_progress, "on_chunk": on_chunk,
              "on_tool_draft": on_tool_draft}
        try:
            return self._request_once(payload, on_delta, interrupt, used_tools, **kw)
        except ProviderError as e:
            keys = _refused_think_keys(e, payload)
            if "reasoning_effort" in keys:
                alt = _effort_alt(self.ep.base_url, e, payload)
                if alt:      # the value was refused, not the field
                    return self._request_once(dict(payload, reasoning_effort=alt),
                                              on_delta, interrupt, used_tools, **kw)
            if not keys:
                raise
            _refuse_think(self.ep.base_url, keys)
            payload = {k: v for k, v in payload.items() if k not in keys}
            return self._request_once(payload, on_delta, interrupt, used_tools, **kw)

    def _request_once(self, payload, on_delta, interrupt, used_tools, on_reasoning=None,
                      on_progress=None, on_chunk=None, on_tool_draft=None) -> Reply:
        """Servers without llama-server's prompt_progress (vLLM, ...): while
        the prompt is processed, report ESTIMATED progress from this
        endpoint's prefill speed measured on earlier calls; every call
        measures it (prompt_tokens / time to the first streamed chunk)."""
        try:
            key = (self._url(), str(payload.get("model") or ""))
        except Exception:
            key = None
        chars = _prompt_chars(payload)
        est = (_EstProgress(key, chars, on_progress)
               if key and on_progress is not None and key[0] not in _LLAMA_URLS else None)
        t0, first = time.monotonic(), []

        def chunk():
            if not first:
                first.append(time.monotonic())
            if est is not None:
                est.stop()              # first byte: no estimate past this point
            if on_chunk is not None:
                on_chunk()
        try:
            reply = super()._request(payload, on_delta, interrupt, used_tools, on_reasoning=on_reasoning,
                                     on_progress=on_progress, on_chunk=chunk,
                                     **({"on_tool_draft": on_tool_draft} if on_tool_draft else {}))
        finally:
            if est is not None:
                est.stop()
        if key and first and key[0] not in _LLAMA_URLS:
            try:
                _prefill_learn(key, chars, reply.prompt_tokens, first[0] - t0)
            except Exception:
                pass
        return reply

    def _consume(self, obj, st, on_delta, on_reasoning=None):
        if obj.get("error"):
            err = obj["error"]
            raise ProviderError(f"server error: {err.get('message') if isinstance(err, dict) else err}")
        if obj.get("usage"):
            u = obj["usage"]
            st["usage"] = {"prompt": u.get("prompt_tokens", 0), "completion": u.get("completion_tokens", 0)}
        if isinstance(obj.get("timings"), dict):
            st["timings"] = obj["timings"]   # llama-server: per-request speed figures
            if getattr(self, "ep", None) is not None:
                _LLAMA_URLS.add(self._url())
        pp = obj.get("prompt_progress")
        if isinstance(pp, dict) and st.get("on_progress"):
            try:
                st["on_progress"]({k: int(pp.get(k) or 0)
                                   for k in ("total", "cache", "processed", "time_ms")})
            except (TypeError, ValueError):
                pass
        for ch in obj.get("choices") or []:
            # A server that ignores stream:true returns one normal
            # {choices:[{message:{...}}]} body instead of SSE deltas; reading
            # only 'delta' parsed that to an empty reply -> the agent showed
            # '(no response)'. Accept the non-streaming 'message' shape too.
            d = ch.get("delta") or ch.get("message") or {}
            th = d.get("reasoning_content") or d.get("reasoning") or ""
            if th:
                st.setdefault("reasoning", []).append(th)
                if on_reasoning:
                    on_reasoning(th)
            c = d.get("content")
            if c:
                st["text"].append(c)
                if on_delta:
                    on_delta(c)
            for tc in d.get("tool_calls") or []:
                idx = tc.get("index", 0)
                slot = st.setdefault("tmap", {}).setdefault(idx, {"id": "", "name": "", "raw": ""})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                f = tc.get("function") or {}
                if f.get("name"):
                    slot["name"] += f["name"]
                if f.get("arguments"):
                    slot["raw"] += f["arguments"]
                _tool_draft(st, idx, slot)
        if "tmap" in st:
            st["calls"] = [dict(id=s["id"] or f"c{i}", name=s["name"], args=None, raw=s["raw"])
                           for i, s in sorted(st["tmap"].items())]


_DRAFT_EVERY = 0.15   # seconds between two tool_draft reports for one call


def _tool_draft(st, idx, slot) -> None:
    """Report a native tool call whose arguments are still streaming (an
    edit_file with a 5k-line body takes a while): throttled per call index,
    the first fragment that names the tool reports at once. Never raises."""
    cb = st.get("on_tool_draft")
    if cb is None or not slot.get("name"):
        return
    now = time.monotonic()
    last = st.setdefault("draft_at", {})
    if idx in last and now - last[idx] < _DRAFT_EVERY:
        return
    last[idx] = now
    raw = slot.get("raw") or ""
    try:
        cb({"index": int(idx or 0), "id": slot.get("id") or "", "name": slot["name"],
            "chars": len(raw), "tail": raw[-400:]})
    except Exception:
        pass


# base_urls whose server refused image input (no mmproj / text-only model):
# images go out as a text note from then on, and read_image says so
NO_VISION: set = set()

# base_url -> think fields its server refused (400/422 naming them): only those
# are left out from then on, so a host refusing chat_template_kwargs still gets
# reasoning_effort (gpt-oss on Groq). NO_THINK_PARAMS = base_urls that refused
# BOTH: no thinking field is sent there again (same pattern as NO_VISION).
NO_THINK_KEYS: dict = {}
NO_THINK_PARAMS: set = set()
_THINK_KEYS = ("reasoning_effort", "chat_template_kwargs")
# base_url -> {reasoning_effort value we sent: the value this server accepts},
# learned from a 400 that refuses the VALUE but lists its supported ones
# ("Supported types are xhigh (default), medium, and low."): high/max map to
# the nearest supported value instead of blacklisting the whole field, so a
# server without 'high' keeps working at low/medium too.
EFFORT_ALTS: dict = {}
# some servers name the field with a space ("Unexpected reasoning effort high.")
_THINK_PARAM_MARKERS = ("reasoning_effort", "chat_template_kwargs", "enable_thinking",
                        "reasoning effort")
# 'thinking' as a quoted/assigned field name (only checked when it was sent)
_THINKING_FIELD_RE = re.compile(r"""['"`]thinking['"`]|\bthinking\s*=""")
_GPT_OSS_THINK = {"off": "low", "low": "low", "medium": "medium", "high": "high", "max": "high"}
# claude-cli: MAX_THINKING_TOKENS per level ('auto' = env untouched)
CLAUDE_THINK_TOKENS = {"off": 0, "low": 4000, "medium": 10000, "high": 31999, "max": 63999}


def think_for(prov) -> str:
    """The effective thinking level of a call: what Ctx.provider_for stamped on
    the provider (chat level, else project default), else cfg.think."""
    lv = getattr(prov, "think_level", None)
    if lv is None:
        from .config import think_level
        lv = think_level(getattr(getattr(prov, "cfg", None), "think", None))
    return str(lv or "auto")


def ollama_think(level, model):
    """Ollama's 'think' value (None = do not send). gpt-oss takes a level and
    cannot switch thinking off (off -> 'low'); other models take a bool."""
    if level not in _GPT_OSS_THINK:
        return None
    if "gpt-oss" in str(model or "").lower():
        return _GPT_OSS_THINK[level]
    return level != "off"


def openai_think(level, model="") -> dict:
    """OpenAI-compatible fields for a level ({} = auto: send nothing, any model).
    Hybrid models whose chat template has an on/off switch (_THINK_FAMILIES) get
    chat_template_kwargs {<switch>: bool}: false for off, true for low..max PLUS
    reasoning_effort (ignored by their templates, harmless on vLLM/SGLang/NIM).
    No per-level budget is sent: its vLLM support is unverified. Other models
    never get chat_template_kwargs for low..max (a server that 400s on it would
    make the fallback drop a reasoning_effort that worked); their off stays
    enable_thinking=false as before."""
    if level in ("low", "medium", "high"):
        out = {"reasoning_effort": level}
    elif level == "max":
        out = {"reasoning_effort": "high"}
    elif level == "off":
        out = {}
    else:
        return {}
    switch = think_switch(model)
    if level == "off":
        return {"chat_template_kwargs": {switch or "enable_thinking": False}}
    if switch:
        out["chat_template_kwargs"] = {switch: True}
    return out


# chat_template_kwargs on/off switch per model family; first row whose 'match'
# substring is in the lower-cased model id decides; an 'unless' hit there (a
# substring, or a compiled regex searched in the id) means no switch (the model
# always thinks: plain reasoning_effort like any other id).
_THINK_FAMILIES = (
    # DeepSeek V3.1+/V4 hybrid template: chat_template_kwargs.thinking (vLLM/SGLang
    # docs). R1 / R1T2 / deepseek-reasoner always think and have no switch; 'r1'
    # counts only as a token (deepseek-r1-0528, deepseek-r1t2-chimera, .../r1:free).
    (("deepseek",), ("reasoner", re.compile(r"(^|[-/_])r1(t\d*)?($|[-_.:])")), "thinking"),
    # Qwen3 / Qwen3.x / Qwen4 hybrid + QwQ templates: chat_template_kwargs.enable_thinking
    (("qwen", "qwq"), (), "enable_thinking"),
    # GLM-4.5+ (Zhipu) template: the same enable_thinking switch
    (("glm",), (), "enable_thinking"),
    # gpt-oss, Llama, everything else: no row -> reasoning_effort only
)


def think_switch(model):
    """The chat_template_kwargs key that turns thinking on/off for this model id,
    or None (no switch: reasoning_effort only)."""
    m = str(model or "").lower()
    for match, unless, key in _THINK_FAMILIES:
        if any(s in m for s in match):
            hit = any(s.search(m) if hasattr(s, "search") else s in m for s in unless)
            return None if hit else key
    return None


def _refused_think_keys(err, payload) -> tuple:
    """The think fields of this payload a 400/422 refuses: the one it names
    (chat_template_kwargs / enable_thinking / 'thinking' -> chat_template_kwargs,
    reasoning_effort / 'reasoning effort' -> reasoning_effort), every think
    field the payload carried when the named one was not sent; () = not a
    think refusal."""
    sent = tuple(k for k in _THINK_KEYS if k in payload)
    if not sent or getattr(err, "status", None) not in (400, 422, None):
        return ()
    text = str(err).lower()
    named = set()
    if "reasoning_effort" in text or "reasoning effort" in text:
        named.add("reasoning_effort")
    if "chat_template_kwargs" in text or "enable_thinking" in text:
        named.add("chat_template_kwargs")
    # DeepSeek's switch is the bare word 'thinking': count it only when this
    # payload sent it and the error quotes it as a field name ('thinking',
    # "thinking", thinking=), never on prose that merely says thinking
    ctk = payload.get("chat_template_kwargs")
    if isinstance(ctk, dict) and "thinking" in ctk and _THINKING_FIELD_RE.search(text):
        named.add("chat_template_kwargs")
    if not named:
        return ()
    return tuple(k for k in sent if k in named) or sent


_EFFORT_RANK = {"minimal": 0, "low": 1, "medium": 2, "high": 3, "xhigh": 4}


def _supported_efforts(err) -> tuple:
    """The reasoning_effort values a refusal lists as supported ('Supported
    types are xhigh (default), medium, and low.'), () when it names none."""
    m = re.search(r"supported[^.\n]*", str(err), re.I)
    if not m:
        return ()
    txt = m.group(0)
    return tuple(v for v in _EFFORT_RANK if re.search(r"(?<!\w)" + v + r"(?!\w)", txt, re.I))


def _effort_alt(url, err, payload):
    """A refusal of reasoning_effort that lists other supported values: the
    nearest supported value for the one we sent (high -> xhigh), remembered
    per base_url so later calls send it directly. None = no alternative."""
    sent = str((payload or {}).get("reasoning_effort") or "")
    if sent not in _EFFORT_RANK:
        return None
    sup = _supported_efforts(err)
    if not sup or sent in sup:
        return None
    r = _EFFORT_RANK[sent]
    alt = sorted(sup, key=lambda s: (abs(_EFFORT_RANK[s] - r), -_EFFORT_RANK[s]))[0]
    EFFORT_ALTS.setdefault(str(url), {})[sent] = alt
    return alt


def _think_refused(err, payload) -> bool:
    """A 400/422 that names the thinking fields this payload carried."""
    return bool(_refused_think_keys(err, payload))


_NO_THINK_LOCK = threading.Lock()


def _refuse_think(url, keys) -> None:
    """Remember that this base_url refuses these think fields; both -> NO_THINK_PARAMS."""
    with _NO_THINK_LOCK:
        gone = NO_THINK_KEYS.setdefault(url, set())
        gone.update(keys)
        if "reasoning_effort" in keys:
            EFFORT_ALTS.pop(str(url), None)       # a learned alt did not help either
        if all(k in gone for k in _THINK_KEYS):
            NO_THINK_PARAMS.add(url)
_NO_VISION_MARKERS = ("image input is not supported", "mmproj", "not a multimodal model",
                      "does not support image", "image_url is not supported",
                      "multimodal is not supported", "does not support vision",
                      "image is not supported", "no image")
_IMAGE_NOTE = "[image left out: this model server cannot read images]"


def _has_images(payload) -> bool:
    for m in (payload or {}).get("messages") or ():
        if m.get("images"):
            return True
        c = m.get("content")
        if isinstance(c, list) and any(isinstance(p, dict) and p.get("type") in ("image_url", "image")
                                       for p in c):
            return True
    return False


def _strip_images(wired):
    out = []
    for m in wired:
        m = dict(m)
        if m.get("images"):
            m.pop("images")
            m["content"] = ((m.get("content") or "") + "\n" + _IMAGE_NOTE).strip()
        c = m.get("content")
        if isinstance(c, list):
            parts = [p if not (isinstance(p, dict) and p.get("type") in ("image_url", "image"))
                     else {"type": "text", "text": _IMAGE_NOTE} for p in c]
            m["content"] = parts
        out.append(m)
    return out


# chat-completions URLs that answered with llama-server 'timings': only those
# get return_progress (prompt-processing progress) in later requests
_LLAMA_URLS: set = set()


# Prompt-processing progress for OpenAI-compatible servers that send no
# llama 'prompt_progress' (vLLM, ...): an ESTIMATE from the prefill speed
# measured on earlier calls to the same URL+model (prompt_tokens / time to the
# first streamed chunk) and the chars-per-token ratio of those calls. No
# measurement yet -> no estimate. Prefix-cache hits make the real prefill
# faster than the estimate: the bar just jumps.
_PREFILL: dict = {}               # (url, model) -> {"tps": EMA tokens/s, "cpt": EMA chars/token}
_PREFILL_LOCK = threading.Lock()
_PREFILL_ALPHA = 0.3              # EMA weight of the newest measurement
_EST_TICK = 0.5                   # seconds between estimated progress events
_IMG_CHARS = 4000                 # one image part ~1k tokens, not its base64 size


def _prompt_chars(payload) -> int:
    """Rough size of the wired prompt in chars: message text, tool-call
    arguments and tool schemas; images count a flat amount."""
    n = 0
    try:
        for m in (payload or {}).get("messages") or ():
            if not isinstance(m, dict):
                continue
            n += 8                                    # role/template overhead
            c = m.get("content")
            if isinstance(c, str):
                n += len(c)
            elif isinstance(c, list):
                for p in c:
                    if isinstance(p, dict) and p.get("type") in ("image_url", "image"):
                        n += _IMG_CHARS
                    elif isinstance(p, dict):
                        n += len(str(p.get("text") or ""))
            n += _IMG_CHARS * len(m.get("images") or ())
            if m.get("tool_calls"):
                n += len(json.dumps(m["tool_calls"], ensure_ascii=False))
        if (payload or {}).get("tools"):
            n += len(json.dumps(payload["tools"], ensure_ascii=False))
    except (TypeError, ValueError):
        pass
    return n


def _prefill_learn(key, chars, prompt_tokens, ttft) -> None:
    """Fold one call's prefill speed and chars/token into the endpoint EMA."""
    try:
        pt, ttft = int(prompt_tokens or 0), float(ttft or 0)
    except (TypeError, ValueError):
        return
    if pt <= 0 or chars <= 0 or ttft < 0.05:      # too small to time
        return
    tps, cpt = pt / ttft, chars / pt
    with _PREFILL_LOCK:
        old = _PREFILL.get(key)
        if old:
            tps = old["tps"] + _PREFILL_ALPHA * (tps - old["tps"])
            cpt = old["cpt"] + _PREFILL_ALPHA * (cpt - old["cpt"])
        _PREFILL[key] = {"tps": tps, "cpt": cpt}


class _EstProgress:
    """Daemon timer reporting estimated prompt progress until stop() (first
    streamed chunk, error, interrupt or end of the request). stop() takes
    the lock the report holds, so once it returns no event can follow: none
    ever lands after the first token."""

    def __init__(self, key, chars, on_progress):
        self._stop = threading.Event()
        self._lock = threading.Lock()
        with _PREFILL_LOCK:
            s = dict(_PREFILL.get(key) or {})
        if not s.get("tps") or not s.get("cpt") or chars <= 0:
            self._stop.set()                          # nothing measured yet
            return
        self.total = int(round(chars / max(0.3, s["cpt"])))
        self.tps, self.fn, self.t0 = s["tps"], on_progress, time.monotonic()
        if self.total < 2:
            self._stop.set()
            return
        threading.Thread(target=self._run, args=(_EST_TICK,), daemon=True,
                         name="godgpt-prefill-est").start()

    def _run(self, tick):
        while not self._stop.wait(tick):
            el = time.monotonic() - self.t0
            done = int(min(self.total * 0.99, el * self.tps))
            if done <= 0:
                continue
            with self._lock:
                if self._stop.is_set():
                    return
                try:
                    self.fn({"total": self.total, "cache": 0, "processed": done,
                             "time_ms": int(el * 1000), "estimated": True})
                except Exception:
                    pass                              # a UI hiccup never kills the request

    def stop(self):
        with self._lock:
            self._stop.set()


def _resolve_auto_model(ep):
    """model:'' means 'auto = the server's own default': ask it for its model
    list once and keep the first id. The resolution is cached on the endpoint
    object, so a long-lived endpoint only pays for the listing once."""
    cached = str(getattr(ep, "_auto_model", "") or "")
    if cached:
        ep.model = cached
        return
    try:
        models = list_models(ep) or []
    except Exception as e:
        raise ProviderError(f"auto model: cannot list models at {ep.base_url}: {e}")
    first = str(models[0] if models else "").strip()
    if not first:
        raise ProviderError(f"auto model: the server at {ep.base_url} serves no models")
    ep._auto_model = first
    ep.model = first


# "claude" = the CLI's own default model (claude_cli passes no --model for it)
CLAUDE_ALIASES = ("opus", "sonnet", "haiku", "fable", "best", "opusplan", "claude")


def is_claude_alias(model) -> bool:
    """True for ids only the Claude CLI understands (its aliases, claude-*)."""
    m = str(model or "").strip().lower()
    return m in CLAUDE_ALIASES or m.startswith("claude-")


def is_claude_model(model) -> bool:
    """Could the Claude CLI run this id? Wider than is_claude_alias: '' and
    'default' (its own choice), 'opus[1m]', 'us.anthropic.claude-...'."""
    m = str(model or "").strip().lower()
    return (m in ("", "default") or "claude" in m or "anthropic" in m
            or re.split(r"[^a-z]", m, maxsplit=1)[0] in CLAUDE_ALIASES)


CLAUDE_CLI_PROVIDERS = ("claude", "claude-cli", "claude-code")


def leave_claude_cli(ep, project) -> bool:
    """Point an Endpoint that names the Claude CLI at the model server behind
    it: its own base_url, else the project's (with that server's key and, when
    the project runs on it, its context). False = no server is known."""
    from .config import origin_of
    real = project.provider not in CLAUDE_CLI_PROVIDERS + ("free",)
    if not ep.base_url:
        if not project.base_url:
            return False
        ep.base_url, ep.api_key, ep.tool_mode = project.base_url, project.api_key, project.tool_mode
        if real:
            ep.context = project.context
    if real and origin_of(ep.base_url) == origin_of(project.base_url):
        ep.provider = project.provider
    else:       # the config names only the CLI: Ollama is known by its port
        ep.provider = "ollama" if origin_of(ep.base_url).endswith(":11434") else "openai"
    return True
CLAUDE_MIN_WINDOW = 200_000       # every Claude model holds at least this
_CLAUDE_WINDOWS: dict = {}        # model/alias -> window the CLI reported for it


def note_claude_window(model, model_usage) -> None:
    """Learn a model's window from the CLI result's modelUsage block. It also
    lists the small helper model the CLI runs on the side: the entry that read
    the most tokens is the one that answered."""
    try:
        def read(u):
            return sum(int(u.get(k) or 0) for k in (
                "inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens"))
        n = int(max(model_usage.values(), key=read).get("contextWindow") or 0)
        if n > 0:
            _CLAUDE_WINDOWS[str(model or "")] = n
    except (AttributeError, TypeError, ValueError):
        pass                      # older CLI: no modelUsage, keep the minimum


def claude_window(model) -> int:
    return _CLAUDE_WINDOWS.get(str(model or ""), CLAUDE_MIN_WINDOW)


def build_provider(ep, cfg):
    if not str(getattr(ep, "model", "") or "").strip() and ep.provider in (
            "ollama", "openai", "openai-compatible", "vllm", "lmstudio",
            "llamacpp"):
        _resolve_auto_model(ep)          # model:'' = server default
    if ep.provider in ("ollama",):
        return OllamaProvider(ep, cfg)
    if ep.provider in ("openai", "openai-compatible", "vllm", "lmstudio", "llamacpp"):
        return OpenAIProvider(ep, cfg)
    if ep.provider in ("claude", "claude-cli", "claude-code"):
        # The CLI is the user's subscription: launching it un-asked spends their
        # quota, so the provider is strictly opt-in (Settings -> claude_enabled).
        if not getattr(cfg, "claude_enabled", False):
            raise SystemExit(
                "claude-cli is disabled — enable 'claude-cli enabled' in Settings to "
                "launch the Claude Code CLI (it uses your subscription quota)")
        from .claude_cli import ClaudeCliProvider
        return ClaudeCliProvider(ep, cfg)
    if ep.provider == "free":
        # the free hosted presets, failing over on rate limit/quota/outage
        from .free_router import FreeRouter, pool_window
        ep.vision = False
        ep.context = pool_window(cfg)
        return FreeRouter(ep, cfg)
    raise SystemExit(f"unknown provider '{ep.provider}' (ollama, openai, claude-cli or free)")


def list_models(ep, timeout=15, cfg=None):
    if ep.provider in ("claude", "claude-cli", "claude-code"):
        from .claude_cli import cli_models
        return cli_models(ep, cfg=cfg)
    if ep.provider == "free":
        from .free_router import ready_ids
        return ["auto"] + ready_ids(cfg)
    try:
        if ep.provider == "ollama":
            url = ep.base_url.rstrip("/") + "/api/tags"
            req = urllib.request.Request(url, headers={"Content-Type": "application/json",
                                                       "User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return [m.get("name", "?") for m in json.loads(r.read().decode("utf-8", "replace")).get("models", [])]
        from .providers import api_url
        url = api_url(ep.base_url, "models")
        h = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
        if ep.api_key:
            h["Authorization"] = f"Bearer {ep.api_key}"
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
            return [m.get("id", "?") for m in json.loads(r.read().decode("utf-8", "replace")).get("data", [])]
    except Exception as e:  # surface as empty + message on stderr by caller
        raise ProviderError(str(e))
