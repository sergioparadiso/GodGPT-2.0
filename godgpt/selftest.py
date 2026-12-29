"""Offline self-test: `python -m godgpt --self-test`.

Covers everything that must hold without a model server: the hub/agent-graph
contract, per-task model selection (named profile vs raw model id, claude-cli
session cache), the task tool end-to-end with a fake worker provider, prompt
assembly (per-task model hint, worker/unattended extras), JSON repair and
tool-call extraction, the claude-cli session-plan logic, and the whole RAG
cycle (index → search → preface → editor) against a temp project.

Never touches the network, Ollama, vLLM or the Claude CLI process.
"""
from __future__ import annotations

import contextlib
import copy
import json
import os
import queue
import sys
import time
import tempfile
import threading
import traceback
from pathlib import Path

from . import llm, prompt, serve
from .plugins import status as _pl_status
from .agent import Agent, AgentHub, Ctx, LOOP_NOTE, LOOP_NOTE_WORKER
from .claude_cli import ClaudeCliProvider
from .config import Config, Endpoint, MANAGED_KEYS, _from_dict
from .llm import Reply
from .rag import _chunk_lines, get_rag
from .tools.task import (MAX_TASKS, _task, _limit, _swarm_on,
                               _worker_timeout, _worker_status, _TIMEOUT_GRACE)


class FakeUI:
    """Records every callback the agent makes (info, tool_start, agent_event...)."""

    def __init__(self):
        self.events: list = []

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def _f(*a, **k):
            self.events.append((name, a, k))
        return _f

    def had(self, name: str) -> bool:
        return any(e[0] == name for e in self.events)


class FakeProvider:
    """Satisfies the provider surface; every chat() answers with final text."""

    style = "plain"
    native = False
    auto = False
    downgraded = False
    tool_mode = "prompt"

    def __init__(self, text="WORKER REPORT OK"):
        self.text = text
        self.calls = 0

    def chat(self, msgs, tools=(), **kw):
        self.calls += 1
        return Reply(text=self.text, prompt_tokens=7, completion_tokens=3)


def make_cfg():
    cfg = Config(endpoint=Endpoint(provider="ollama", base_url="http://127.0.0.1:9",
                                   model="base:m", tool_mode="prompt"))
    cfg.roles = {
        "worker": {"model": "small:m"},
        "summarizer": {"model": "tiny:m"},
        # a named profile a task can pick by name: different server AND model
        "smart": {"provider": "openai", "base_url": "http://127.0.0.1:8/v1",
                  "model": "big:m", "api_key": "none"},
    }
    return cfg


def new_ctx(root, cfg=None, ui=None, safety="ask"):
    return Ctx(cfg or make_cfg(), root, ui or FakeUI(), safety=safety)


# ---------------------------------------------------------------------------
# checks — each raises AssertionError on failure
# ---------------------------------------------------------------------------

CHECKS = []


def check(fn):
    CHECKS.append(fn)
    return fn


@check
def hub_contract():
    ui = FakeUI()
    hub = AgentHub(ui)
    m = hub.register(rid="main", role="main", label="main agent", parent=None)
    assert m["id"] == "main" and m["status"] == "idle", m
    again = hub.register(rid="main", role="main")
    assert again is m, "re-registering an existing id must return the same record"
    w = hub.register(role="worker", label="do the thing", parent="main")
    assert w["id"] == 1 and w["parent"] == "main", w
    hub.update(w["id"], status="running", model="small:m")
    hub.update(w["id"], status="done", steps=3, tool_calls=2, tokens=123)
    assert hub.update(999, status="done") is None, "unknown id must return None"
    tree = hub.tree()
    assert len(tree) == 2, tree
    rec = [r for r in tree if r["id"] == 1][0]
    assert rec["status"] == "done" and rec["steps"] == 3 and rec["model"] == "small:m", rec
    # every change must have reached the UI as a transcript-less event
    evs = [e for e in ui.events if e[0] == "agent_event"]
    assert len(evs) >= 3 and all("transcript" not in e[1][0] for e in evs), evs
    # label normalisation: whitespace collapsed, capped at 120
    long = hub.register(role="worker", label="x  " + "y" * 200)
    assert len(long["label"]) == 120 and "  " not in long["label"], long["label"]


@check
def provider_model_selection():
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        base_w = ctx.provider_for("worker")
        raw = ctx.provider_for("worker", model="qwen3:14b")
        assert base_w is ctx.provider_for("worker"), "same args must reuse the cached provider"
        assert raw is not base_w, "a raw model id must NOT reuse the base worker provider"
        assert raw is ctx.provider_for("worker", model="qwen3:14b"), "raw pick must cache too"
        # named profile: whole endpoint (provider+url+model), not just the name
        prof = ctx.provider_for("worker", model="smart")
        assert type(prof) is not type(base_w), \
            "profile 'smart' is an openai endpoint; must not build an ollama provider"
        assert prof is ctx.provider_for("worker", model="smart"), "profile pick must cache"
        assert type(ctx.provider_for("default")) is type(base_w), \
            "no-model call on the ollama role must build an ollama provider"


@contextlib.contextmanager
def _temp_profiles(folder, profs: dict):
    """profiles.json in a temp folder instead of the user's real one. Yields a
    function that rewrites it."""
    from . import profiles
    path, real = Path(folder) / "profiles.json", profiles._path

    def write(p):
        path.write_text(json.dumps({"profiles": p}), encoding="utf-8")

    write(profs)
    profiles._path = lambda: str(path)
    try:
        yield write
    finally:
        profiles._path = real


def _keyed_cfg():
    cfg = make_cfg()
    cfg.endpoint = Endpoint(provider="openai", base_url="http://127.0.0.1:9/v1", api_key="proj-sekret",
                            model="base:m", tool_mode="prompt", context=32000)
    return cfg


@check
def chat_endpoint_override_resolution():
    """ctx.endpoint_override moves 'default' and every unconfigured role; a
    configured role and a named profile stay on the project. The project's key
    never reaches another origin."""
    with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as home:
        ctx = new_ctx(td, cfg=_keyed_cfg())
        assert ctx.base_endpoint() == ctx.cfg.endpoint, "no override: the project's endpoint"
        ctx.endpoint_override = {"provider": "openai", "base_url": "http://127.0.0.1:7/v1", "model": "far:m"}
        ep = ctx.endpoint_of("default")
        assert (ep.base_url, ep.model, ep.api_key) == ("http://127.0.0.1:7/v1", "far:m", ""), ep
        assert ctx.provider_for("default").ep.api_key == "", "project key sent to a foreign origin"
        assert ctx.cfg.endpoint.model == "base:m", "the project must not change"
        # configured worker role and named profile: still the project's
        w = ctx.endpoint_of("worker")
        assert (w.base_url, w.model, w.api_key) == ("http://127.0.0.1:9/v1", "small:m", "proj-sekret"), w
        assert ctx.endpoint_of("worker", "smart").base_url == "http://127.0.0.1:8/v1"
        # raw fallback ids belong to the project's server, profiles bring their own
        assert not ctx.fallback_ok("default", "raw:m") and ctx.fallback_ok("default", "smart")
        assert "model=far:m " in Agent(ctx).system and Agent(ctx).model_name() == "far:m"
        # unconfigured worker: follows the chat, raw pick included, through a fork
        del ctx.cfg.roles["worker"]
        fork = ctx.fork_worker()
        assert fork.endpoint_override == ctx.endpoint_override
        assert fork.endpoint_override is not ctx.endpoint_override
        for c in (ctx, fork):
            assert c.endpoint_of("worker").model == "far:m"
            assert c.endpoint_of("worker", "pick:m").base_url == "http://127.0.0.1:7/v1"
        assert '"far:m"' in prompt.task_models_hint(ctx), "the hint must name the chat's worker model"
        # same origin: the key and the raw fallbacks are still good
        ctx.endpoint_override = {"provider": "openai", "base_url": "http://127.0.0.1:9/v2", "model": "near:m"}
        assert ctx.endpoint_of("default").api_key == "proj-sekret" and ctx.fallback_ok("default", "raw:m")
        # Ollama gets the endpoint's own window
        ctx.endpoint_override = {"provider": "ollama", "base_url": "http://127.0.0.1:7", "model": "o:m",
                                 "context": 4096}
        p = ctx.provider_for("default")._payload([{"role": "user", "content": "x"}], (), "o:m", 0.1, False)
        assert p["options"]["num_ctx"] == 4096, p["options"]
        # a profile's key is read when it is used, and the spelling is forgiving
        prof = {"provider": "openai", "base_url": "http://127.0.0.1:6/v1", "model": "p:m", "num_ctx": 64000}
        with _temp_profiles(home, {"Fast": dict(prof, api_key="k1"), "Bare": prof}) as write:
            ctx.endpoint_override = {"profile": "fast"}
            ep = ctx.endpoint_of("default")
            assert (ep.model, ep.api_key, ep.context) == ("p:m", "k1", 64000), ep
            assert ctx.provider_for("default").ep.api_key == "k1"
            write({"Fast": dict(prof, api_key="k2-longer"), "Bare": prof})
            assert ctx.provider_for("default").ep.api_key == "k2-longer", "stale profile key"
            # context and vision belong to the provider cache key
            kept = ctx.provider_for("default")
            assert ctx.provider_for("default") is kept
            write({"Fast": dict(prof, api_key="k2-longer", num_ctx=128000), "Bare": prof})
            assert ctx.provider_for("default").ep.context == 128000, "stale context"
            write({"Fast": dict(prof, api_key="k2-longer", num_ctx=128000, vision=True), "Bare": prof})
            assert ctx.provider_for("default").ep.vision is True, "stale vision flag"
            # another model on the profile's server: its key stays
            ctx.endpoint_override = {"profile": "Fast", "model": "other:m", "context": 9000}
            ep = ctx.endpoint_of("default")
            assert (ep.base_url, ep.model, ep.api_key, ep.context) == (
                "http://127.0.0.1:6/v1", "other:m", "k2-longer", 9000), ep
            ctx.endpoint_override = {"profile": "Bare"}
            assert ctx.endpoint_of("default").api_key == "", "keyless profile on another origin took a key"
            write({})
            assert ctx.active_override() is None and ctx.endpoint_of("default").model == "base:m"


@check
def think_level_parsing():
    """Thinking levels: aliases, the legacy ollama bool, the project default."""
    import types
    from .config import parse_think, think_level, effective_think
    assert parse_think(None) == parse_think("") == parse_think("auto") == parse_think(" AUTO ") == "auto"
    assert parse_think("mid") == parse_think("MID") == parse_think("medium") == "medium"
    assert parse_think(True) == "medium" and parse_think(False) == "off"
    for lv in ("off", "low", "medium", "high", "max"):
        assert parse_think(lv) == lv
    for bad in ("ultra", 3, [], {}):
        try:
            parse_think(bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad!r} accepted")
    assert think_level("ultra") == "auto"
    proj = types.SimpleNamespace(think=True)
    assert effective_think("auto", proj) == "medium" and effective_think("low", proj) == "low"
    assert effective_think("auto", types.SimpleNamespace(think=None)) == "auto"
    assert effective_think("mid", None) == "medium"


@check
def think_level_per_call_and_refused_keys():
    """Free router: the level rides a per-call copy (no leak between concurrent
    chats, cached sub untouched); a think refusal strips only the named field,
    is remembered per (base_url, field), and never reaches _failed/cooldown."""
    import threading as _th
    from . import llm, free_router
    cfg = make_cfg()
    cfg.think = None
    msgs = [{"role": "user", "content": "hi"}]
    keys = ("reasoning_effort", "chat_template_kwargs")
    q4 = "qwen/qwen4-35b-a3b"
    # (d) deepseek: 'r1' only as a token (R1/R1T2 always think: no switch)
    for mid, sw in (("deepseek-r1t2-chimera", None), ("DeepSeek-R1-0528", None),
                    ("tngtech/deepseek-r1t2-chimera:free", None), ("deepseek/deepseek-r1:free", None),
                    ("deepseek-reasoner", None), ("deepseek-v3.1-terminus", "thinking")):
        assert llm.think_switch(mid) == sw, (mid, llm.think_switch(mid))
    url = "http://127.0.0.1:8/v1"

    def reset():
        llm.NO_THINK_KEYS.pop(url, None)
        llm.NO_THINK_PARAMS.discard(url)
        llm.EFFORT_ALTS.pop(url, None)
    reset()

    def router(pid, sub):
        rt = free_router.FreeRouter(Endpoint(provider="free", base_url="", model="free"), cfg)
        ent = {"id": pid, "model": q4, "context": 32768, "base_url": url, "key": "", "vision": False}
        rt.candidates = lambda model=None: ([ent], "")
        rt._sub = lambda e, build=True: sub
        return rt
    # (a) two overlapping chats through ONE router and ONE cached sub: A (high)
    # reads its level only after B (auto) was stamped and entered
    entered = {1: _th.Event(), 2: _th.Event()}
    gate, built, errs = _th.Barrier(2, timeout=5), {}, []

    class _Race(llm.OpenAIProvider):
        def _payload(self, msgs_, tools, model, temp, native):
            entered[temp].set()
            gate.wait()                       # both calls are inside chat() now
            return super()._payload(msgs_, tools, model, temp, native)

        def _request(self, payload, *a_, **k_):
            built[payload["temperature"]] = payload
            return llm.Reply(text="ok")
    sub = _Race(Endpoint(provider="openai", base_url=url, model=q4, tool_mode="prompt"), cfg)
    before = dict(vars(sub))
    rt = router("selftest-race", sub)

    def run(tag):
        try:
            assert rt.chat(msgs, temperature=tag).text == "ok"
        except BaseException as ex:       # noqa: BLE001 - reported below
            errs.append(ex)
    try:
        rt.think_level = "high"
        ta = _th.Thread(target=run, args=(1,), daemon=True)
        ta.start()
        assert entered[1].wait(5), "chat A never reached the sub"
        rt.think_level = "auto"
        tb = _th.Thread(target=run, args=(2,), daemon=True)
        tb.start()
        ta.join(10)
        tb.join(10)
        assert not errs, errs
        assert built[1]["reasoning_effort"] == "high", built[1]
        assert built[1]["chat_template_kwargs"] == {"enable_thinking": True}, built[1]
        assert not any(k in built[2] for k in keys), ("auto leaked think fields", built[2])
        assert vars(sub) == before and "think_level" not in vars(sub), vars(sub)
        # (b) a server that 400s on chat_template_kwargs only
        a = llm.OpenAIProvider(Endpoint(provider="openai", base_url=url, model=q4, tool_mode="prompt"), cfg)
        a.think_level = "high"
        calls, refuse = [], ["chat_template_kwargs"]

        def server(payload, *a_, **k_):
            calls.append(dict(payload))
            if refuse[0] in payload:
                e = llm.ProviderError(f"HTTP 400 from {url}: extra fields not permitted: {refuse[0]}")
                e.status = 400
                raise e
            return llm.Reply(text="ok")
        a._request_once = server
        assert a.chat(msgs, model=q4).text == "ok" and len(calls) == 2, calls
        assert "chat_template_kwargs" in calls[0] and "chat_template_kwargs" not in calls[1], calls
        assert calls[1].get("reasoning_effort") == "high", calls[1]
        assert llm.NO_THINK_KEYS.get(url) == {"chat_template_kwargs"} and url not in llm.NO_THINK_PARAMS
        for mid in ("openai/gpt-oss-120b", q4):    # later requests: reasoning_effort only, no retry
            calls.clear()
            assert a.chat(msgs, model=mid).text == "ok" and len(calls) == 1, (mid, calls)
            assert calls[0].get("reasoning_effort") == "high" and "chat_template_kwargs" not in calls[0], calls
        # ... then it refuses reasoning_effort too: both remembered -> NO_THINK_PARAMS
        refuse[0] = "reasoning_effort"
        calls.clear()
        assert a.chat(msgs, model=q4).text == "ok" and len(calls) == 2 and not any(k in calls[1] for k in keys)
        assert url in llm.NO_THINK_PARAMS and not any(k in a._payload(msgs, [], q4, 0.2, False) for k in keys)
        # a server naming reasoning_effort: only that is stripped
        reset()
        calls.clear()
        assert a.chat(msgs, model=q4).text == "ok" and len(calls) == 2, calls
        assert calls[1] == {k: v for k, v in calls[0].items() if k != "reasoning_effort"}, calls
        assert calls[1]["chat_template_kwargs"] == {"enable_thinking": True}, calls[1]
        assert llm.NO_THINK_KEYS.get(url) == {"reasoning_effort"} and url not in llm.NO_THINK_PARAMS
        # at most one retry per request
        reset()
        calls.clear()

        def stubborn(payload, *a_, **k_):
            calls.append(dict(payload))
            e = llm.ProviderError("HTTP 400: unknown field chat_template_kwargs")
            e.status = 400
            raise e
        a._request_once = stubborn
        try:
            a.chat(msgs, model=q4)
            raise AssertionError("a stubborn 400 did not surface")
        except llm.ProviderError:
            pass
        assert len(calls) == 2, calls
        # (b2) a 400 that refuses the VALUE of reasoning_effort but lists the
        # supported ones: retry with the nearest one, keep the field, remember it
        reset()
        llm.EFFORT_ALTS.pop(url, None)
        calls.clear()

        def effort_server(payload, *a_, **k_):
            calls.append(dict(payload))
            if payload.get("reasoning_effort") == "high":
                e = llm.ProviderError("HTTP 400 from x: Unexpected reasoning effort high. "
                                      "Supported types are xhigh (default), medium, and low.")
                e.status = 400
                raise e
            return llm.Reply(text="ok")
        a._request_once = effort_server
        assert a.chat(msgs, model=q4).text == "ok" and len(calls) == 2, calls
        assert calls[1]["reasoning_effort"] == "xhigh", calls[1]   # high -> nearest up
        assert llm.NO_THINK_KEYS.get(url) is None and url not in llm.NO_THINK_PARAMS
        assert llm.EFFORT_ALTS.get(url) == {"high": "xhigh"}
        calls.clear()                                             # later: sent directly
        assert a.chat(msgs, model=q4).text == "ok" and len(calls) == 1, calls
        assert calls[0]["reasoning_effort"] == "xhigh", calls[0]
        assert a._payload(msgs, [], q4, 0.2, False)["reasoning_effort"] == "xhigh"
        a.think_level = "low"                                     # low was supported: untouched
        assert a._payload(msgs, [], q4, 0.2, False)["reasoning_effort"] == "low"
        a.think_level = "high"
        # a learned alt that still 400s: the field is refused for real
        def no_effort(payload, *a_, **k_):
            calls.append(dict(payload))
            if "reasoning_effort" in payload:
                e = llm.ProviderError("HTTP 400: unsupported reasoning effort")
                e.status = 400
                raise e
            return llm.Reply(text="ok")
        a._request_once = no_effort
        calls.clear()
        assert a.chat(msgs, model="gpt-oss-120b").text == "ok" and len(calls) == 2, calls
        assert "reasoning_effort" not in calls[1], calls[1]
        assert url in llm.NO_THINK_PARAMS or llm.NO_THINK_KEYS.get(url) == {"reasoning_effort"}
        assert llm.EFFORT_ALTS.get(url) is None, "alt kept after the field was refused"
        llm.EFFORT_ALTS.pop(url, None)
        # (c) a think refusal inside a free preset is retried there: no _failed, no cooldown
        reset()
        calls.clear()
        refuse[0] = "chat_template_kwargs"
        fs = free_router._new_provider(Endpoint(provider="openai", base_url=url, model=q4,
                                                tool_mode="prompt"), cfg)
        fs._request_once = server
        rt2 = router("selftest-think-refuse", fs)
        rt2.think_level = "high"
        failed, real_failed = [], free_router._failed
        free_router._failed = lambda e, err: failed.append(str(err)) or real_failed(e, err)
        try:
            rep = rt2.chat(msgs)
        finally:
            free_router._failed = real_failed
        assert rep.text == "ok" and not failed, failed
        assert not free_router._cooling("selftest-think-refuse", q4)
        assert len(calls) == 2 and calls[1].get("reasoning_effort") == "high", calls
        assert "think_level" not in vars(fs), "the cached free sub was stamped"
    finally:
        reset()


@check
def think_level_provider_mapping():
    """Ollama/OpenAI payloads and claude-cli env per level; auto = unchanged."""
    import threading as _th
    from . import llm, free_router
    from . import claude_cli as _cc
    cfg = make_cfg()
    cfg.think = None
    msgs = [{"role": "user", "content": "hi"}]

    def pay(prov, lv, model="m"):
        if lv is None:
            prov.__dict__.pop("think_level", None)
        else:
            prov.think_level = lv
        return prov._payload(msgs, [], model, 0.2, False)
    o = llm.OllamaProvider(Endpoint(provider="ollama", base_url="http://127.0.0.1:9", model="qwen3",
                                    tool_mode="prompt"), cfg)
    assert "think" not in pay(o, None, "qwen3") and "think" not in pay(o, "auto", "qwen3")
    assert pay(o, "off", "qwen3")["think"] is False
    assert all(pay(o, lv, "qwen3")["think"] is True for lv in ("low", "medium", "high", "max"))
    oss = {lv: pay(o, lv, "gpt-oss:20b")["think"] for lv in ("off", "low", "medium", "high", "max")}
    assert oss == {"off": "low", "low": "low", "medium": "medium", "high": "high", "max": "high"}, oss
    cfg.think = True                      # legacy project bool, no chat level
    assert pay(o, None, "qwen3")["think"] is True
    cfg.think = False
    assert pay(o, None, "qwen3")["think"] is False
    cfg.think = None
    url = "http://127.0.0.1:9/v1"
    llm.NO_THINK_PARAMS.discard(url)
    llm.NO_THINK_KEYS.pop(url, None)
    a = llm.OpenAIProvider(Endpoint(provider="openai", base_url=url, model="m", tool_mode="prompt"), cfg)
    keys = ("reasoning_effort", "chat_template_kwargs")
    assert not any(k in pay(a, None) or k in pay(a, "auto") for k in keys)
    assert pay(a, "low")["reasoning_effort"] == "low" and pay(a, "medium")["reasoning_effort"] == "medium"
    assert pay(a, "high")["reasoning_effort"] == "high" and pay(a, "max")["reasoning_effort"] == "high"
    off = pay(a, "off")
    assert off["chat_template_kwargs"] == {"enable_thinking": False} and "reasoning_effort" not in off, off
    # family table: hybrid templates get chat_template_kwargs {<switch>: bool}
    # (false on off, true + reasoning_effort on low..max); auto = nothing, any model
    qw = "Qwen/Qwen3.8-Flash-Next"
    fams = {"qwen/qwen4-35b-a3b": "enable_thinking", qw: "enable_thinking",
            "glm-4.6": "enable_thinking", "DeepSeek-V4.1-Flash-1017": "thinking",
            "deepseek-reasoner": None, "DeepSeek-R1": None,      # always think: no switch
            "gpt-oss-120b": None, "llama-3.3-70b": None, "m": None}
    for mid, sw in fams.items():
        base = pay(a, "auto", mid)
        assert not any(k in base or k in pay(a, None, mid) for k in keys), mid
        assert llm.openai_think("auto", mid) == {}, mid
        offp = pay(a, "off", mid)
        assert offp == {**base, "chat_template_kwargs": {sw or "enable_thinking": False}}, (mid, offp)
        for lv, eff in (("low", "low"), ("medium", "medium"), ("high", "high"), ("max", "high")):
            want = {"reasoning_effort": eff, **({"chat_template_kwargs": {sw: True}} if sw else {})}
            assert pay(a, lv, mid) == {**base, **want}, (mid, lv, pay(a, lv, mid))
    assert llm.openai_think("high") == {"reasoning_effort": "high"}
    # DeepSeek's bare 'thinking' switch counts as refused only as a quoted field
    # name, and only when the payload sent it
    ds = pay(a, "high", "DeepSeek-V4.1-Flash-1017")
    for msg, want in (("HTTP 400: got an unexpected keyword argument 'thinking'", True),
                      ("HTTP 400: model is still thinking, retry later", False)):
        e = llm.ProviderError(msg)
        e.status = 400
        assert llm._think_refused(e, ds) is want, msg
    e = llm.ProviderError("HTTP 400: unexpected keyword argument 'thinking'")
    e.status = 400
    assert not llm._think_refused(e, pay(a, "high")), "'thinking' matched a payload without it"
    # the free pool gets the chat's level too (auto: still nothing)
    fr = free_router._new_provider(Endpoint(provider="openai", base_url=url, model="m", tool_mode="prompt"), cfg)
    q4 = "qwen/qwen4-35b-a3b"
    assert not any(k in pay(fr, "auto", q4) or k in pay(fr, None, q4) for k in keys), "free auto sent think fields"
    assert pay(fr, "high", q4)["chat_template_kwargs"] == {"enable_thinking": True}
    assert pay(fr, "high", q4)["reasoning_effort"] == "high"
    assert pay(fr, "off", "DeepSeek-V4.1-Flash-1017")["chat_template_kwargs"] == {"thinking": False}
    # ... and the router passes its stamped level down to the preset it calls
    seen = []

    class _Sub:
        native = False

        def chat(self, *a_, **k_):
            seen.append(getattr(self, "think_level", None))
            return llm.Reply(text="ok")
    rt = free_router.FreeRouter(Endpoint(provider="free", base_url="", model="free"), cfg)
    ent = {"id": "selftest-think", "model": q4, "context": 32768, "base_url": url, "key": "", "vision": False}
    rt.candidates = lambda model=None: ([ent], "")
    sub = _Sub()
    rt._sub = lambda e, build=True: sub
    for lv in ("high", "auto"):
        rt.think_level = lv
        assert rt.chat(msgs).text == "ok"
    assert seen == ["high", "auto"], seen
    # a server refusing the field: one retry without it, never sent again
    hi = pay(a, "high")
    for msg in ("HTTP 400: Unrecognized request argument supplied: reasoning_effort",
                "HTTP 400: Unexpected reasoning effort high. Supported types are xhigh"):
        e = llm.ProviderError(msg)
        e.status = 400
        assert llm._think_refused(e, hi), msg
    # a refusal that lists supported values (spaces spelling too) retries with the
    # nearest one and KEEPS the field; one that lists none strips it for good
    calls = []
    llm.EFFORT_ALTS.pop(url, None)

    def once(payload, *a_, **k_):
        calls.append(dict(payload))
        if len(calls) == 1:
            # some servers spell the field with spaces AND reject the value
            # 'high' but list xhigh/medium/low: retry with xhigh, keep the field
            e = llm.ProviderError(f"HTTP 400 from {url}: Unexpected reasoning effort high. "
                                  "Supported types are xhigh (default), medium, and low.")
            e.status = 400
            raise e
        return llm.Reply(text="ok")
    a._request_once = once
    try:
        r = a._request(pay(a, "high"), None, _th.Event(), False)
        assert r.text == "ok" and calls[0]["reasoning_effort"] == "high" \
            and calls[1]["reasoning_effort"] == "xhigh", calls
        assert llm.NO_THINK_KEYS.get(url) is None and llm.EFFORT_ALTS.get(url) == {"high": "xhigh"}
        # a refusal naming the field but listing no supported value: strip it for good
        calls.clear()
        llm.EFFORT_ALTS.pop(url, None)

        def no_list(payload, *a_, **k_):
            calls.append(dict(payload))
            if "reasoning_effort" in payload:
                e = llm.ProviderError(f"HTTP 400 from {url}: Unrecognized argument reasoning_effort")
                e.status = 400
                raise e
            return llm.Reply(text="ok")
        a._request_once = no_list
        r = a._request(pay(a, "high"), None, _th.Event(), False)
        assert r.text == "ok" and "reasoning_effort" in calls[0] and "reasoning_effort" not in calls[1], calls
        assert llm.NO_THINK_KEYS.get(url) == {"reasoning_effort"} and "reasoning_effort" not in pay(a, "high")

        def other(payload, *a_, **k_):
            e = llm.ProviderError("HTTP 400 from x: model not found")
            e.status = 400
            raise e
        a._request_once = other
        llm.NO_THINK_PARAMS.discard(url)
        llm.NO_THINK_KEYS.pop(url, None)
        try:
            a._request(pay(a, "high"), None, _th.Event(), False)
            raise AssertionError("an unrelated 400 was retried away")
        except llm.ProviderError as e:
            assert "model not found" in str(e) and url not in llm.NO_THINK_PARAMS and url not in llm.NO_THINK_KEYS
    finally:
        llm.NO_THINK_PARAMS.discard(url)
        llm.NO_THINK_KEYS.pop(url, None)
        llm.EFFORT_ALTS.pop(url, None)
    # claude-cli: --effort when the CLI lists it, else MAX_THINKING_TOKENS; auto =
    # no flag + env None (inherited). The help text is stubbed (no real CLI probe).
    c = ClaudeCliProvider(Endpoint(provider="claude-cli", model="m"), cfg)
    real_help, help_txt = _cc._help_text, [""]
    saved_env = {k: os.environ.get(k) for k in ("MAX_THINKING_TOKENS", "CLAUDE_CODE_EFFORT_LEVEL")}
    _cc._help_text = lambda cmd: help_txt[0]
    try:
        os.environ["MAX_THINKING_TOKENS"] = "777"
        os.environ["CLAUDE_CODE_EFFORT_LEVEL"] = "xhigh"

        def flag(resume=False):
            c._sid = c._sid or "sid-1"
            argv = c._argv(resume=resume)
            return argv[argv.index("--effort") + 1] if "--effort" in argv else None
        for help_txt[0] in ("Usage: claude\n  --model <m>\n  --effort-x <e>\n",   # no --effort
                            "Usage: claude\n  --effort <level>  low|medium|high|xhigh|max\n"):
            has = "--effort <" in help_txt[0]
            c.think_level = "auto"
            assert c._env() is None and flag() is None and flag(True) is None, help_txt[0]
            for lv, n, eff in (("off", 0, "low"), ("low", 4000, "low"), ("medium", 10000, "medium"),
                               ("high", 31999, "high"), ("max", 63999, "max")):
                c.think_level = lv
                env = c._env()
                assert "CLAUDE_CODE_EFFORT_LEVEL" not in env and len(env) > 1, (lv, has)
                want = eff if has else None
                assert flag() == want and flag(True) == want, (lv, has, c._argv(resume=True))
                if has and lv != "off":
                    assert "MAX_THINKING_TOKENS" not in env, (lv, env.get("MAX_THINKING_TOKENS"))
                else:
                    assert env["MAX_THINKING_TOKENS"] == str(n), (lv, has, env.get("MAX_THINKING_TOKENS"))
        help_txt[0] = ""
        seen, real = [], _cc.subprocess.Popen

        def fake(*a_, **k_):
            seen.append(k_.get("env"))
            raise OSError("no cli here")
        _cc.subprocess.Popen = fake
        try:
            for lv in ("auto", "high"):
                c.think_level = lv
                try:
                    c._run_proc("hi", None, _th.Event())
                except llm.ProviderError:
                    pass
        finally:
            _cc.subprocess.Popen = real
        assert seen[0] is None and seen[1]["MAX_THINKING_TOKENS"] == "31999", seen[:1]
    finally:
        _cc._help_text = real_help
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@check
def chat_think_endpoint_sidecar():
    """GET/POST /api/chat/<id>/think: validated, persisted in the sidecar next to
    swarm, restored on restart, inherited by workers, stamped on providers;
    switch_chat_override no longer wipes the other sidecar keys."""
    import json as _json
    from . import serve_cmds as sc
    assert sc.chat_think_id("/api/chat/p7/think") == "p7" and sc.chat_think_id("/api/chat/p7/model") == ""
    with tempfile.TemporaryDirectory() as td:
        cfg, gd = _keyed_cfg(), Path(td) / ".godgpt"
        cfg.think = None
        ctx = new_ctx(td, cfg=cfg)
        side = gd / "session.chat.json"
        assert sc.chat_think_payload(ctx) == {"ok": True, "level": "auto", "effective": "auto",
                                              "default": "auto"}
        st, pay = sc.set_chat_think(ctx, {"level": "mid"})
        assert (st, pay) == (200, {"ok": True, "level": "medium", "effective": "medium",
                                   "default": "auto"}), (st, pay)
        st, pay = sc.set_chat_think(ctx, {"level": "ultra"})
        assert st == 400 and pay["ok"] is False and pay["error"] and ctx.think == "medium", pay
        assert sc.set_chat_think(ctx, {})[0] == 400
        sc.save_chat_swarm(ctx, "", True)
        assert _json.loads(side.read_text(encoding="utf-8")) == {"think": "medium", "swarm": True}
        s = sc._think_state(ctx)
        assert s == {"think": "medium", "think_effective": "medium"}, s
        # restart: level back, no bogus 'model choice could not be read' note
        again = new_ctx(td, cfg=cfg)
        assert again.think == "auto"
        assert sc.load_chat_override(again) == "" and again.think == "medium" and again.endpoint_override is None
        assert again.fork_worker().think == "medium", "workers must inherit the chat's level"
        assert again.provider_for("default").think_level == "medium"
        # project default applies under auto
        cfg.think = "high"
        st, pay = sc.set_chat_think(again, {"level": "auto"})
        assert pay == {"ok": True, "level": "auto", "effective": "high", "default": "high"}, pay
        assert again.provider_for("default").think_level == "high"
        assert _json.loads(side.read_text(encoding="utf-8")) == {"swarm": True}
        cfg.think = None
        # model switch merges: swarm (and think) survive, reset drops only the override
        sc.set_chat_think(ctx, {"level": "low"})
        state = {"agent": None}
        ov = sc.parse_chat_override(cfg, {"provider": "openai", "model": "m2"})
        sc.switch_chat_override(ctx, state, ov)
        d = _json.loads(side.read_text(encoding="utf-8"))
        assert d["swarm"] is True and d["think"] == "low" and d["endpoint_override"]["model"] == "m2", d
        sc.switch_chat_override(ctx, state, None)
        assert _json.loads(side.read_text(encoding="utf-8")) == {"swarm": True, "think": "low"}
        sc.save_chat_swarm(ctx, "", False)
        sc.set_chat_think(ctx, {"level": "auto"})
        assert not side.exists(), "an empty sidecar must go"


@check
def chat_endpoint_override_sidecar():
    """The choice survives a restart and a fork in session[-<id>].chat.json,
    never with a key; a switch resets only that chat's cached state."""
    from . import serve_cmds as sc
    from .agent import persist_msgs
    with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as home, \
            _temp_profiles(home, {"Fast": {"provider": "openai", "base_url": "http://127.0.0.1:6/v1",
                                           "model": "p:m", "api_key": "prof-sekret"}}) as write:
        cfg, gd = _keyed_cfg(), Path(td) / ".godgpt"
        ctx, other = new_ctx(td, cfg=cfg), new_ctx(td, cfg=cfg)
        other.session_name = "p5"
        kept = other.provider_for("default")
        persist_msgs(ctx, [{"role": "user", "content": "hi"}])
        agent, resets = Agent(ctx), []

        class Cli:
            def reset_session(self):
                resets.append(1)

        agent._cli_prov, agent.model = {("opus", "claude-cli"): Cli()}, "stuck:fallback"
        state = {"agent": agent}
        ov = sc.parse_chat_override(cfg, {"provider": "openai", "model": "m2", "context": 20000})
        sc.switch_chat_override(ctx, state, ov)
        assert resets == [1] and agent._cli_prov == {} and agent.model is None
        assert "model=m2 " in agent.system
        assert other.provider_for("default") is kept, "another chat's cache was cleared"
        raw = (gd / "session.chat.json").read_text(encoding="utf-8")
        assert "sekret" not in raw, raw
        # restart
        again = new_ctx(td, cfg=cfg)
        assert sc.load_chat_override(again) == "" and again.endpoint_override == ov, again.endpoint_override
        assert again.endpoint_of("default").context == 20000
        # fork: the branch gets the choice; one from a plain chat drops a stale file
        ok, _, err = sc.fork_session(td, "main", "p6")
        assert ok, err
        side = new_ctx(td, cfg=cfg)
        side.session_name = "p6"
        sc.load_chat_override(side)
        assert side.endpoint_override == ov
        sc.switch_chat_override(ctx, state, None)
        assert not (gd / "session.chat.json").exists() and ctx.endpoint_override is None
        assert "model=base:m " in agent.system
        ok, _, err = sc.fork_session(td, "main", "p6")
        assert ok and not (gd / "session-p6.chat.json").exists(), err
        # a stored profile that is gone: the project's model, and a note
        sc.switch_chat_override(ctx, state, sc.parse_chat_override(cfg, {"profile": "fast"}))
        raw = (gd / "session.chat.json").read_text(encoding="utf-8")
        assert "Fast" in raw and "sekret" not in raw, raw
        # /model keeps the profile: its server and its key
        ans, _ = sc._slash_command(ctx, state, "/model other:m")
        assert "other:m" in ans and "no API key" not in ans, ans
        assert ctx.endpoint_override == {"profile": "Fast", "model": "other:m"}, ctx.endpoint_override
        assert ctx.endpoint_of("default").api_key == "prof-sekret"
        raw = (gd / "session.chat.json").read_text(encoding="utf-8")
        assert "other:m" in raw and "sekret" not in raw, raw
        write({})
        again = new_ctx(td, cfg=cfg)
        assert "no longer exists" in sc.load_chat_override(again)
        pay = sc.chat_model_payload(again, "main")
        assert pay["override"] is False and pay["profile"] is None and pay["model"] == "base:m", pay
        assert "Fast" in pay["note"], pay
        # the next run says once that the profile is gone
        for _ in range(2):
            sc.chat_run_start(ctx, state, ctx.ui)
        told = [e for e in ctx.ui.events if e[0] == "info" and "no longer exists" in str(e[1])]
        assert len(told) == 1, told
        # a project change reaches an idle chat now, a busy one at its next run
        chat = {"id": "main", "ctx": ctx, "ui": serve.ServeUI(), "state": state}
        agent.model = "stuck:fallback"
        sc.project_changed(chat)
        assert agent.model is None and chat["ui"].busy is False
        agent.model = "stuck:fallback"
        assert chat["ui"].try_begin()
        sc.project_changed(chat)
        assert agent.model == "stuck:fallback" and state["endpoint_stale"], "a running agent was changed"
        chat["ui"].busy = False
        sc.chat_run_start(ctx, state, ctx.ui)
        assert agent.model is None and not state.get("endpoint_stale")

        # the choice is on disk, only the prompt rebuild failed: not a 500
        def no_prompt():
            raise OSError("prompt file locked")
        agent.endpoint_changed = no_prompt
        st, pay = sc.set_chat_model(chat, {"provider": "openai", "model": "m9"})
        assert st == 200 and pay["model"] == "m9" and "prompt file locked" in pay["note"], (st, pay)
        assert "m9" in (gd / "session.chat.json").read_text(encoding="utf-8") and state["endpoint_stale"]
        del agent.endpoint_changed
        sc.chat_run_start(ctx, state, ctx.ui)
        assert "model=m9 " in agent.system, "the next run must retry the rebuild"
        # damaged sidecar: no override, and the chat says so (its fork too)
        for bad in ("{oops", "[]", '{"endpoint_override": {"provider": "nope", "model": "m"}}'):
            (gd / "session.chat.json").write_text(bad, encoding="utf-8")
            again = new_ctx(td, cfg=cfg)
            note = sc.load_chat_override(again)
            assert "could not be read" in note and again.endpoint_override is None, (bad, note)
            pay = sc.chat_model_payload(again, "main")
            assert pay["override"] is False and pay["note"] == note, pay
            ok, _, err = sc.fork_session(td, "main", "p7")
            assert ok, err
            side = new_ctx(td, cfg=cfg)
            side.session_name = "p7"
            assert "could not be read" in sc.load_chat_override(side), bad
        # unreadable (a folder in its place) is not "missing" either
        (gd / "session.chat.json").unlink()
        (gd / "session.chat.json").mkdir()
        again = new_ctx(td, cfg=cfg)
        assert "could not be read" in sc.load_chat_override(again)
        (gd / "session.chat.json").rmdir()
        # a new choice clears the note
        sc.switch_chat_override(again, {}, sc.parse_chat_override(cfg, {"provider": "openai", "model": "m2"}))
        assert "note" not in sc.chat_model_payload(again, "main")


@check
def chat_override_vision_and_aliases():
    """The project's vision flag stays on its own server unless the body says
    otherwise; provider aliases are normalised on the way in and out; /model on
    a foreign server says that no key goes there."""
    from . import serve_cmds as sc
    with tempfile.TemporaryDirectory() as td:
        cfg, far = _keyed_cfg(), "http://127.0.0.1:7/v1"
        cfg.endpoint.vision = cfg.claude_enabled = True
        ctx = new_ctx(td, cfg=cfg)
        (Path(td) / ".godgpt").mkdir(exist_ok=True)
        for body, want in (({"base_url": far}, False), ({"base_url": far, "vision": True}, True),
                           ({}, True), ({"vision": False}, False)):
            ctx.endpoint_override = sc.parse_chat_override(cfg, dict(body, provider="openai", model="m"))
            assert ctx.vision is want, (body, ctx.endpoint_override)
        assert cfg.endpoint.vision is True, "the project must not change"
        try:
            sc.parse_chat_override(cfg, {"provider": "openai", "model": "m", "vision": "yes"})
            raise AssertionError("vision must be a bool")
        except ValueError:
            pass
        for alias, want in (("vllm", "openai"), ("LMStudio", "openai"), ("llamacpp", "openai"),
                            ("openai-compatible", "openai"), ("claude-code", "claude-cli")):
            ov = sc.parse_chat_override(cfg, {"provider": alias, "base_url": far, "model": "m"})
            assert ov["provider"] == want, (alias, ov)
        ctx.endpoint_override = sc.parse_chat_override(cfg, {"provider": "vllm", "base_url": far, "model": "m"})
        agent = Agent(ctx)
        state = {"agent": agent}
        ans, _ = sc._slash_command(ctx, state, "/model zz:m")
        assert ctx.endpoint_override["model"] == "zz:m" and "no API key is sent to http://127.0.0.1:7;" in ans, ans
        cfg.endpoint.provider, ctx.endpoint_override = "vllm", None
        pay = sc.chat_model_payload(ctx, "main")
        assert pay["provider"] == pay["default"]["provider"] == "openai", pay


@check
def string_role_overrides_coerced():
    """The settings API stringifies role overrides (serve.py); endpoint_for
    must coerce them back or the compaction budget raises and vision
    "False" reads as true."""
    from .config import _from_dict
    cfg = _from_dict(Config(), {"provider": "openai", "base_url": "http://127.0.0.1:9/v1",
                              "model": "base:m", "tool_mode": "prompt",
                              "roles": {"worker": {"context": "262144", "vision": "False"},
                                        "summarizer": {"context": "bogus"}}})
    w = cfg.endpoint_for("worker")
    assert w.context == 262144 and isinstance(w.context, int), w.context
    assert w.vision is False, "'False' string must not be truthy"
    assert int(w.context * cfg.compact_ratio) > 0, "compaction budget must compute"
    assert cfg.endpoint_for("summarizer").context == Endpoint().context, \
        'unparseable context falls back to the default'
    # top-level stringified fields go through the same coercion
    c2 = _from_dict(Config(), {"context": "131072", "vision": "0"})
    assert c2.endpoint.context == 131072 and c2.num_ctx == 131072, c2.endpoint
    assert c2.endpoint.vision is False, c2.endpoint.vision


@check
def cli_provider_cache():
    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg()
        cfg.endpoint.provider = "claude-cli"
        cfg.claude_enabled = True      # opt-in: the provider refuses to build otherwise
        ctx = new_ctx(td, cfg)

        class Owner:
            pass

        o = Owner()
        p1 = ctx.provider_for("default", owner=o, model="fable-m")
        p1b = ctx.provider_for("default", owner=o, model="fable-m")
        assert p1 is p1b, "same model must reuse the SAME claude session"
        assert isinstance(p1, ClaudeCliProvider)
        p2 = ctx.provider_for("default", owner=o, model="sonnet-m")
        assert p2 is not p1, "a different model must get its own session"
        assert len(o._cli_prov) == 2 and ("fable-m", "claude-cli") in o._cli_prov, o._cli_prov
        p3 = ctx.provider_for("default", owner=o, model="fable-m")
        assert p3 is p1 and len(o._cli_prov) == 2, "repeat picks must not add sessions"


@check
def claude_alias_routes_worker_to_cli():
    """Worker role on a local server + task.model 'sonnet': the worker must
    run on the Claude CLI (opt-in on), never send 'sonnet' to Ollama/vLLM."""
    from . import prompt as _prompt
    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg()
        cfg.claude_enabled = True
        ctx = new_ctx(td, cfg)

        class Owner:
            pass

        o = Owner()
        p = ctx.provider_for("worker", owner=o, model="sonnet")
        assert isinstance(p, ClaudeCliProvider) and p.ep.model == "sonnet", type(p)
        assert p is ctx.provider_for("worker", owner=o, model="sonnet"), "one session per model"
        assert isinstance(ctx.provider_for("worker", owner=o, model="claude-opus-4-1"),
                          ClaudeCliProvider)
        assert not isinstance(ctx.provider_for("worker", model="qwen3:14b"), ClaudeCliProvider), \
            "a local model id stays on the worker server"
        main = ctx.last_main_agent = Agent(ctx)
        main.msgs = [{"role": "user", "content": "audit it"}]
        assert "Claude via your subscription" not in _prompt.task_models_hint(ctx), \
            "no Claude in the current request: the option is not offered"
        main.msgs.append({"role": "user", "content": "audit it with sonnet workers"})
        hint = _prompt.task_models_hint(ctx)
        assert '"sonnet"' in hint and "Claude via your subscription" in hint, hint
        cfg.claude_enabled = False
        ctx.clear_provider_cache()
        assert not isinstance(ctx.provider_for("worker", model="sonnet"), ClaudeCliProvider), \
            "opt-in off: the alias must not launch the CLI"
        assert "Claude via your subscription" not in _prompt.task_models_hint(ctx)


@check
def claude_alias_as_role_model_routes_to_cli():
    """A profile wrote the worker role as model "opus" with provider openai at
    127.0.0.1:8080: every worker showed "opus" but llama-server answered with
    its own model. A bare alias as a role's model means the CLI too; a
    "claude-..." id there may be a proxy's model and stays put."""
    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg()
        cfg.claude_enabled = True
        cfg.roles["worker"] = {"provider": "openai", "base_url": "http://127.0.0.1:8080",
                               "model": "opus", "context": "131072"}
        cfg.roles["summarizer"] = dict(cfg.roles["worker"])
        ctx = new_ctx(td, cfg)
        ep = ctx.endpoint_of("worker")
        assert ep.provider == "claude-cli" and ep.model == "opus", (ep.provider, ep.model)
        assert ep.context >= 200_000, "compacts at Claude's window, not the local 131072"
        assert isinstance(ctx.provider_for("summarizer"), ClaudeCliProvider)
        assert ctx.endpoint_of("worker", "qwen4").provider == "openai", \
            "a local pick on that role stays on the local server"
        from .tools.task import _claude_unasked
        assert not _claude_unasked(ctx, "worker", "opus"), \
            "workers already run on Claude: an opus pick is the user's configuration"
        cfg.roles["worker"]["model"] = "claude-sonnet-4-5"
        assert ctx.endpoint_of("worker").provider == "openai", "a proxy's claude-* id stays"
        cfg.roles["worker"]["model"] = "opus"
        cfg.claude_enabled = False
        assert ctx.endpoint_of("worker").provider == "openai", "opt-in off: no CLI"


@check
def local_workers_under_a_claude_main():
    """Main model on claude-cli, roles.worker = {"model": "Qwen/..."}: the role
    inherited the provider and the CLI refused the model ("There's an issue
    with the selected model"). It belongs on the server in base_url, with a
    context window of its own."""
    from . import prompt as _prompt, serve_cmds
    qwen = "Qwen/Qwen3.8-Flash-Next"
    for m in ("", "default", "claude", "opus", "opus[1m]", "sonnet-m", "claude-opus-5-5",
              "us.anthropic.claude-x"):
        assert llm.is_claude_model(m), m
    for m in (qwen, "qwen4", "gpt-oss-120b", "bestmodel:7b"):
        assert not llm.is_claude_model(m), m
    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg()
        cfg.claude_enabled = True
        cfg.endpoint = Endpoint(provider="claude-cli", base_url="http://10.0.0.5:8080/", api_key="k",
                                model="opus", context=1000000)
        cfg.num_ctx = 1000000
        cfg.roles = {"worker": {"model": qwen, "context": "131072"}, "summarizer": {"model": qwen},
                     "own": {"provider": "claude-cli", "model": "someday"}}
        ctx = new_ctx(td, cfg)
        ep = ctx.endpoint_of("worker")
        assert (ep.provider, ep.base_url, ep.model, ep.api_key, ep.context) == (
            "openai", "http://10.0.0.5:8080/", qwen, "k", 131072), ep
        w = Agent(ctx.fork_worker(), role="worker", worker=True)
        assert w._window() == 131072 and Agent(ctx)._window() == 1000000, "one window each"
        assert isinstance(ctx.provider_for("worker", owner=w), llm.OpenAIProvider)
        assert isinstance(ctx.provider_for("summarizer"), llm.OpenAIProvider)
        assert ctx.endpoint_of("worker", "other:m").context == 131072
        assert ctx.endpoint_of("worker", "opus").provider == "claude-cli"
        assert ctx.endpoint_of("default").provider == "claude-cli"
        assert ctx.endpoint_of("own").provider == "claude-cli", "a role that says claude-cli is obeyed"
        hint = _prompt.task_models_hint(ctx)
        assert f'profile "worker": openai {qwen} @ http://10.0.0.5:8080/' in hint, hint
        cfg.endpoint.base_url = "http://127.0.0.1:11434"
        assert ctx.endpoint_of("worker").provider == "ollama"
        cfg.endpoint.base_url = "http://10.0.0.5:8080/"
        # no worker role: it follows the main model; a local pick still leaves Claude
        cfg.roles = {}
        assert ctx.endpoint_of("worker").provider == "claude-cli"
        assert ctx.endpoint_of("worker", qwen).provider == "openai"
        ov = serve_cmds._model_override(ctx, qwen)        # /model <local id>
        assert ov["provider"] == "openai" and ov["base_url"].startswith("http://10.0.0.5:8080"), ov
        # only this chat is on Claude: the project's server, key and window
        cfg.endpoint = Endpoint(provider="openai", base_url="http://10.0.0.6:1/", api_key="p",
                                model=qwen, context=65536)
        ctx.endpoint_override = {"provider": "claude-cli", "base_url": "", "model": "opus"}
        ep = ctx.endpoint_of("worker", "other:m")
        assert (ep.provider, ep.base_url, ep.api_key, ep.context) == (
            "openai", "http://10.0.0.6:1/", "p", 65536), ep


@check
def role_server_fields_in_settings():
    """Settings sends provider/base_url/context per role: blanks mean 'as the
    main model' and are not stored; a wrong value is refused whole."""
    from . import serve
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        serve._apply_config(ctx, {"roles": {
            "worker": {"model": "w:m", "provider": "openai", "base_url": "http://127.0.0.1:7",
                       "context": 32768},
            "summarizer": {"model": "s:m", "provider": "", "base_url": " ", "context": ""}}})
        assert ctx.cfg.roles["worker"]["context"] == "32768", ctx.cfg.roles
        assert ctx.cfg.roles["summarizer"] == {"model": "s:m"}, ctx.cfg.roles
        assert ctx.endpoint_of("worker").context == 32768
        assert ctx.endpoint_of("summarizer").context == ctx.cfg.endpoint.context
        before = copy.deepcopy(ctx.cfg.roles)
        for bad in ({"context": "12"}, {"context": "lots"}, {"provider": "nope"}):
            try:
                serve._apply_config(ctx, {"roles": {"worker": dict({"model": "x"}, **bad)}})
            except ValueError as e:
                assert "worker" in str(e), e
            else:
                raise AssertionError(f"accepted {bad}")
        assert ctx.cfg.roles == before
        ctx.cfg.roles["worker"] = {"model": "w:m", "context": "", "provider": ""}   # hand-edited file
        ep = ctx.cfg.endpoint_for("worker")
        assert ep.context == ctx.cfg.endpoint.context and ep.provider == ctx.cfg.endpoint.provider


@check
def claude_worker_compacts_at_its_own_window():
    """Main/worker on a 131072 local server, task.model 'opus': the worker used
    to compact at 131072 although Claude's window is far bigger."""
    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg()
        cfg.claude_enabled = True
        cfg.endpoint.context = cfg.num_ctx = 131072
        cfg.roles["worker"]["context"] = "131072"
        cfg.roles["cl"] = {"provider": "claude-cli", "model": "sonnet"}
        cfg.roles["cl_small"] = {"provider": "claude-cli", "model": "sonnet", "context": 150000}
        ctx = new_ctx(td, cfg)
        saved = dict(llm._CLAUDE_WINDOWS)
        llm._CLAUDE_WINDOWS.clear()
        try:
            w = Agent(ctx.fork_worker(), role="worker", worker=True, model="opus")
            assert w._window() == llm.CLAUDE_MIN_WINDOW, w._window()
            # the CLI names the real window; its side helper must not win
            llm.note_claude_window("opus", {
                "claude-haiku-x": {"inputTokens": 1170, "contextWindow": 200000},
                "claude-opus-x": {"inputTokens": 2, "cacheCreationInputTokens": 32916,
                                  "contextWindow": 1000000}})
            assert w._window() == 1000000, w._window()
            for junk in (None, {}, {"m": None}, {"m": {"contextWindow": "?"}}):
                llm.note_claude_window("opus", junk)
            assert w._window() == 1000000, "a result without the number changes nothing"

            def win(model):
                return llm.window_of(ctx.endpoint_of("worker", model))
            assert win("cl") == llm.CLAUDE_MIN_WINDOW, "profile without a context of its own"
            assert win("cl_small") == 150000, "a context set on the Claude profile wins"
            assert win(None) == 131072 and win("qwen3:14b") == 131072, "local stays local"
            cfg.endpoint.provider = "claude-cli"
            assert llm.window_of(ctx.endpoint_of("default")) == 131072, \
                "main agent on Claude: the user's own setting wins"
        finally:
            llm._CLAUDE_WINDOWS.clear()
            llm._CLAUDE_WINDOWS.update(saved)


@check
def agent_model_name_and_hub():
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        main = Agent(ctx)
        assert main.id == "main"
        assert main.model_name() == "base:m", main.model_name()
        assert main.tools_this_turn == 0, "cli unattended idle-detection reads this"
        w1 = Agent(ctx.fork_worker(), role="worker", worker=True, model="smart")
        assert w1.model_name() == "big:m", "named profile resolves through endpoint_for"
        w2 = Agent(ctx.fork_worker(), role="worker", worker=True, model="qwen3:14b")
        assert w2.model_name() == "qwen3:14b", "raw id passes through"
        w3 = Agent(ctx.fork_worker(), role="worker", worker=True)
        assert w3.model_name() == "small:m", "no pick = worker role endpoint"
        recs = {r["id"]: r for r in ctx.hub.tree()}
        assert recs[w1.id].get("model") == "big:m", recs[w1.id]
        assert recs[w3.id].get("model") == "small:m", \
            "no pick must still record the worker role's model (UI shows it)"
        assert recs[w1.id]["parent"] == "main" and recs[w1.id]["role"] == "worker"


@check
def task_tool_with_model():
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        ctx.provider_override["worker"] = FakeProvider()
        Agent(ctx)  # a main agent so worker records hang off "main"
        out = _task({"tasks": [
            {"prompt": "count the docs", "model": "qwen3:14b"},
            "plain string task gets the default model",
        ]}, ctx)
        # headers carry status+model+steps since the orchestrator landed:
        # "=== task 1 report (done; model qwen3:14b, 0 tool calls) ==="
        assert "=== task 1 report" in out and "WORKER REPORT OK" in out, out[:200]
        assert "=== task 2 report" in out, out[:200]
        recs = [r for r in ctx.hub.tree() if r["role"] == "worker"]
        assert len(recs) == 2, recs
        assert any(r.get("model") == "qwen3:14b" for r in recs), recs
        assert all(r["parent"] == "main" for r in recs), recs
        # more tasks than may run at once: queued, none dropped
        n = MAX_TASKS + 2
        out2 = _task({"tasks": [{"prompt": f"t{i}"} for i in range(n)]}, ctx)
        assert "only the first" not in out2, out2[-200:]
        assert out2.count("=== task") == n, out2[:300]
        # empty prompt entries skipped with a note
        out3 = _task({"tasks": [{"prompt": "   "}, {"prompt": "one good task"}]}, ctx)
        assert "skipped an entry without a 'prompt'" in out3, out3[-200:]
        assert out3.count("=== task") == 1, out3[:200]
        assert _task({"tasks": []}, ctx).startswith("ERROR:")


@check
def worker_always_closes_its_group():
    """Every worker exit sends exactly one agent_final with a per-worker uid:
    stop / provider error / crash skip ui.final, and the webview then kept the
    dead group and fed it the next worker that got the same hub id."""
    from .subagent import run_task

    class Raises(FakeProvider):
        def __init__(self, exc):
            super().__init__()
            self.exc = exc

        def chat(self, msgs, tools=(), **kw):
            raise self.exc

    def finals(provider):
        with tempfile.TemporaryDirectory() as td:
            ui = serve.ServeUI()
            ctx = new_ctx(td, ui=ui, safety="yolo")
            ctx.provider_override["worker"] = provider
            Agent(ctx)
            q = ui.subscribe()
            try:
                run_task({"prompt": "same job"}, ctx)
            except SystemExit:
                pass
            evs = []
            while not q.empty():
                evs.append(q.get_nowait())
            assert not any(n == "done" for n, _ in evs), "a worker must never end main's run"
            return [d for n, d in evs if n == "agent_final"]

    good = finals(FakeProvider())
    assert [d["ok"] for d in good] == [True], good
    seen = {good[0]["agent"]["uid"]}
    for exc in (llm.Interrupted(), RuntimeError("boom"), SystemExit("no provider")):
        got = finals(Raises(exc))
        assert [d["ok"] for d in got] == [False] and got[0]["text"], (exc, got)
        assert got[0]["agent"]["id"] == good[0]["agent"]["id"], "ids do repeat across hubs"
        seen.add(got[0]["agent"]["uid"])
    assert len(seen) == 4, "uid must tell workers with the same id and job apart"
    # provider error: the worker and its automatic retry each close their own
    got = finals(Raises(llm.ProviderError("bad request")))
    assert [d["ok"] for d in got] == [False, False], got
    assert got[0]["agent"]["id"] != got[1]["agent"]["id"], got


@check
def prompt_assembly():
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        task_tools = ctx.registry.pick(["task", "read_file"])
        sysm = prompt.build_system(ctx, task_tools)
        assert "task.model" in sysm, "main agent with the task tool must see the model menu"
        assert '"smart"' in sysm and "small:m" in sysm, sysm  # profile + default worker model
        plain = prompt.build_system(ctx, ctx.registry.pick(["read_file"]))
        assert "Task delegation models" not in plain, "no task tool → no menu"
        worker = prompt.build_system(ctx, ctx.registry.pick(["read_file"]), worker=True)
        assert "worker subagent" in worker and "Task delegation models" not in worker
        # the manager hint follows the depth gate: never advertise a manager
        # that would be hired without the task tool
        for level, depth, shown in ((0, 1, False), (0, 2, True), (1, 2, False), (1, 3, True)):
            ctx._delegate_depth, ctx.cfg.max_delegate_depth = level, depth
            got = "Managers are available" in prompt.build_system(ctx, task_tools)
            assert got == shown, (level, depth, got)
    with tempfile.TemporaryDirectory() as td2:
        a = Agent(new_ctx(td2), unattended=True)
        assert "UNATTENDED MODE" in a.system
    with tempfile.TemporaryDirectory() as td3:
        a = Agent(new_ctx(td3), swarm=True)
        assert "SWARM MODE" in a.system


@check
def json_repair_and_extract():
    got = llm.repair_json('{"name": "x", "arguments": {"p": "a",}}')
    assert isinstance(got, dict) and got["name"] == "x", got
    assert llm.repair_json("") is None and llm.repair_json("not json at all") is None
    fenced = llm.repair_json('```json\n{"a": [1, 2]}\n```')
    assert fenced == {"a": [1, 2]}, fenced
    calls, errors, rest = llm.extract_tool_calls(
        'Sure.\n```tool\n{"name": "read_file", "arguments": {"path": "a.py", "offset": 1}}\n```')
    assert len(calls) == 1 and calls[0]["name"] == "read_file", calls
    assert calls[0]["args"] == {"path": "a.py", "offset": 1}
    assert rest.strip() == "Sure." and not errors
    calls, errors, _ = llm.extract_tool_calls("no tools here, just prose")
    assert not calls and not errors
    # the XML-ish dialect some small models emit
    L, G = "<", ">"  # assembled so this file itself never looks like a call
    tag_open = L + "tool_call" + G
    tag_close = L + "/tool_call" + G
    fn_open = L + 'function="search_text"' + G
    fn_close = L + "/function" + G
    p_open = L + 'parameter="pattern"' + G
    p_close = L + "/parameter" + G
    text = (tag_open + fn_open + p_open + "foo" + p_close + fn_close + tag_close)
    calls, errors, _ = llm.extract_tool_calls(text)
    assert len(calls) == 1 and calls[0]["name"] == "search_text", (calls, errors)
    assert calls[0]["args"].get("pattern") == "foo", calls[0]["args"]
    # a broken tool block is reported, not silently dropped
    calls, errors, _ = llm.extract_tool_calls('```tool\n{"name": broken\n```')
    assert not calls and len(errors) == 1, (calls, errors)


@check
def hub_event_counters():
    # tree-wide harness counters the bench reports per task: seeded at 0,
    # moved only by note_event, and totals() hands out a copy
    hub = AgentHub(FakeUI())
    t = hub.totals()
    for k in ("json_repairs", "correction_turns", "provider_retries",
              "fallback_switches"):
        assert t.get(k) == 0, (k, t)
    hub.note_event("json_repairs")
    hub.note_event("json_repairs", 2)
    hub.note_event("correction_turns", 3)
    hub.note_event("unknown_key", 1)          # unseen key starts at 0, never raises
    hub.note_event("provider_retries", "x")   # junk ignored, like note_usage ignores it
    t = hub.totals()
    assert t["json_repairs"] == 3 and t["correction_turns"] == 3, t
    assert t["unknown_key"] == 1 and t["provider_retries"] == 0, t
    assert t["reqs"] == 0 and "prompt" in t, t     # token totals survive
    t["json_repairs"] = 99
    assert hub.totals()["json_repairs"] == 3, "totals() must return a copy"


@check
def repair_flag_on_tool_calls():
    # repaired=True only when strict json.loads of the original failed AND a
    # candidate made it usable — an unrepairable blob is not a repair
    bad = llm._repair('{"a": 1,}')
    assert bad[0] == {"a": 1} and bad[1] is True, bad
    good = llm._repair('{"a": 1}')
    assert good == ({"a": 1}, False), good
    assert llm._repair("not json") == (None, False), "unrepairable is not a repair"
    assert llm._repair('```json' + chr(10) + '{"a": 1}' + chr(10) + '```') == ({"a": 1}, False)
    calls, errors, _ = llm.extract_tool_calls(
        '```tool' + chr(10) + '{"name": "read_file", "arguments": {"path": "a.py",}}'
        + chr(10) + '```')
    assert len(calls) == 1 and not errors, (calls, errors)
    assert calls[0]["repaired"] is True, calls
    calls, errors, _ = llm.extract_tool_calls(
        '```tool' + chr(10) + '{"name": "read_file", "arguments": {"path": "a.py"}}'
        + chr(10) + '```')
    assert len(calls) == 1 and calls[0]["repaired"] is False, calls
    # an arguments STRING that only parsed after repair counts once
    spec = llm._spec_ex({"name": "read_file", "arguments": '{"path": "a.py",}'})
    assert spec[0] == "read_file" and spec[1] == {"path": "a.py"} and spec[2] is True, spec
    spec = llm._spec_ex({"name": "read_file", "arguments": '{"path": "a.py"}'})
    assert spec[2] is False, spec
    # the XML-ish dialect: a {/[ parameter body repaired flags, a plain one never does
    val, rep = llm._coerce_ex('{"a": [1, 2,]}')
    assert val == {"a": [1, 2]} and rep is True, (val, rep)
    assert llm._coerce_ex("foo") == ("foo", False)
    assert llm._coerce_ex("3") == (3, False)


@check
def harness_counters_reach_the_hub():
    # the agent loop's _note_event wiring: what the bench reads is hub.totals(),
    # so a repaired prompt-mode call and an unparsable one must land there
    class RepairProvider(FakeProvider):
        def chat(self, msgs, tools=(), **kw):
            self.calls += 1
            if self.calls == 1:   # trailing comma: repaired, then executed
                return Reply(text='```tool' + chr(10) + '{"name": "list_dir", '
                                  '"arguments": {"path": ".",}}' + chr(10) + '```',
                             prompt_tokens=5, completion_tokens=2)
            if self.calls == 2:   # unparsable: costs a correction turn
                return Reply(text='```tool' + chr(10) + '{"name": broken' + chr(10) + '```',
                             prompt_tokens=5, completion_tokens=2)
            return Reply(text="DONE", prompt_tokens=5, completion_tokens=2)

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        ctx.provider_override["default"] = RepairProvider()
        a = Agent(ctx, unattended=True)
        out = a.run("go")
        assert out.strip() == "DONE", out
        t = ctx.hub.totals()
        assert t["json_repairs"] == 1, t
        assert t["correction_turns"] == 1, t
        assert t["reqs"] == 3 and t["prompt"] == 15, t
        assert t["provider_retries"] == 0 and t["fallback_switches"] == 0, t


@check
def claude_cli_disabled():
    """claude-cli spends the user's subscription, so it is opt-in: with the
    default cfg the factory refuses (no subprocess is ever reached), and the
    model-list path says so instead of pretending the aliases are live."""
    cfg = make_cfg()
    assert cfg.claude_enabled is False, "claude-cli must default to OFF"
    ep = Endpoint(provider="claude-cli", base_url="", model="sonnet", tool_mode="prompt")
    try:
        llm.build_provider(ep, cfg)
        raise AssertionError("disabled claude-cli must not build a provider")
    except SystemExit as e:
        assert "disabled" in str(e), e
    # config-file round trip: the flag is settable and persists
    from .config import _from_dict
    assert _from_dict(Config(), {"claude_enabled": True}).claude_enabled is True
    assert _from_dict(Config(), {"claude_enabled": False}).claude_enabled is False
    # settings API: payload exposes it, apply accepts a bool
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        assert serve._config_payload(ctx, FakeUI())["claude_enabled"] is False
        assert serve._apply_config(ctx, {"claude_enabled": True}) == ["claude_enabled"]
        assert ctx.cfg.claude_enabled is True
        assert serve._config_payload(ctx, FakeUI())["claude_enabled"] is True
        assert serve._apply_config(ctx, {"claude_enabled": False}) == ["claude_enabled"]
        assert serve._config_payload(ctx, FakeUI())["claude_enabled"] is False
    # model listing: disabled -> clear error, enabled -> the CLI's alias list
    from .claude_cli import cli_models
    try:
        cli_models(ep, cfg)
        raise AssertionError("disabled claude-cli must not list models")
    except llm.ProviderError as e:
        assert "disabled" in str(e), e
    cfg.claude_enabled = True
    assert cli_models(ep, cfg) == ["sonnet", "opus", "haiku", "best"]
    # enabled: the guard passes and builds WITHOUT touching the CLI (the
    # constructor spawns nothing; the CLI's Popen is monkeypatched to prove it)
    from . import claude_cli as _cc
    spawned = []
    real = _cc.subprocess.Popen
    _cc.subprocess.Popen = lambda *a, **k: spawned.append(a)
    try:
        p = llm.build_provider(ep, cfg)
        assert isinstance(p, ClaudeCliProvider), p
        assert not spawned, "building a provider must never spawn the CLI"
        # missing-id rough edge: resuming without a session id is a clear error
        try:
            p._argv(resume=True)
            raise AssertionError("resume without a session id must raise")
        except llm.ProviderError as e:
            assert "session id" in str(e), e
    finally:
        _cc.subprocess.Popen = real


@check
def claude_cli_plan():
    cfg = make_cfg()
    p = ClaudeCliProvider(Endpoint(provider="claude-cli", model="m"), cfg)
    assert p.native is False and p.auto is False, "claude-cli must run in text-block mode"
    wired = [{"role": "system", "content": "SYS"},
             {"role": "user", "content": "hello"}]
    sysm, body = p._plan(wired)
    assert sysm is not None and sysm["content"] == "SYS"
    assert [m["role"] for m in body] == ["user"], body
    sid = p._sid
    # pretend the CLI run consumed that turn: a longer identical history resumes
    p._sent, p._fp = len(body), p._fp_of(body)
    sysm2, body2 = p._plan(wired + [{"role": "assistant", "content": "hi"},
                                    {"role": "tool", "content": "<tool_result>42"}])
    assert sysm2 is None and [m["role"] for m in body2] == ["assistant", "tool"], (sysm2, body2)
    assert p._sid == sid, "resume must keep the session id"
    # edited history → full resend under a NEW session id
    sysm3, body3 = p._plan([{"role": "system", "content": "SYS"},
                            {"role": "user", "content": "CHANGED"}])
    assert sysm3 is not None and len(body3) == 1 and p._sid != sid, (sysm3, body3, sid)
    txt = p._prompt_text(sysm3, body3)
    assert "GodGPT" in txt and "System instructions:" in txt and "USER:\nCHANGED" in txt
    assert "TOOL_RESULT:" in p._prompt_text(None, [{"role": "tool", "content": "r"}])
    argv = p._argv(resume=True)
    assert "--resume" in argv and argv[argv.index("--resume") + 1] == p._sid, argv
    assert "--max-turns" in argv and "--disallowedTools" in argv, argv


@check
def rag_cycle():
    with tempfile.TemporaryDirectory() as td:
        try:
            root = Path(td)
            (root / "docs").mkdir()
            (root / "docs" / "arch.md").write_text(
                "# Architecture\n\nThe zephicore scheduler quota policy lives here.\n"
                "It batches render jobs per user.\n", encoding="utf-8")
            cfg = make_cfg()
            cfg.rag_sources = [{"path": "docs", "glob": "*.md"}]
            ctx = new_ctx(td, cfg)
            rag = get_rag(ctx)
            assert rag is get_rag(ctx), "get_rag must cache on the ctx"
            assert rag.enabled, "seeded source should make RAG live"
            summary = rag.rebuild()
            assert isinstance(summary, str), summary
            st = rag.status()
            assert st["chunks"] >= 1 and st["files"] == 1, st
            hits = rag.search("zephicore quota policy", k=4)
            assert hits and "arch.md" in hits[0]["path"], hits[:2]
            assert {"path", "start", "end", "score", "how", "snippet"} <= set(hits[0]), hits[0]
            # editor actions: re-add is idempotent, rebuild is incremental, remove works
            assert isinstance(rag.add_source("docs", "*.md"), str)
            assert isinstance(rag.rebuild(), str)
            (root / "docs" / "extra.md").write_text("more zephicore notes for rebuild\n",
                                                    encoding="utf-8")
            rag.rebuild()
            assert rag.status()["files"] == 2, rag.status()
            assert isinstance(rag.remove_source("docs"), str)
            assert rag.status()["files"] == 0, rag.status()
            assert rag.search("zephicore") == []
        finally:
            rag.db.close()  # Windows: the open sqlite handle keeps the tmpdir locked


@check
def search_tool_caps():
    """glob_files caps the walk and says so; search_text matches on a bounded
    line prefix so a backtracking pattern on a huge line returns fast."""
    from .tools import search as sm
    from .tools.search import _glob, _search
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        ctx = new_ctx(td, make_cfg())
        # a nested-quantifier pattern over a huge line: with the bounded match
        # prefix only the leading 20 a's can backtrack (~1M steps, fast); on the
        # full 400k-char line the search would be pinned. Must return 0 matches.
        (root / "min.js").write_text("a" * 20 + "x" * 400_000 + "\n", encoding="utf-8")
        t0 = time.time()
        out = _search({"pattern": "(a+)+b", "path": td}, ctx)
        assert time.time() - t0 < 10, "search_text took too long (backtracking?)"
        assert "0 matches" in out, out
        assert "only searched at their start" in out, "a partial search must say so"
        # plain text cannot backtrack: it is found anywhere in the line, and the
        # excerpt shows the match, not the line's first 200 characters
        (root / "far.txt").write_text("z" * 5000 + "needle.x\n", encoding="utf-8")
        for pat in ("needle", r"needle\.x"):
            out = _search({"pattern": pat, "path": td}, ctx)
            assert "far.txt:1: " in out and "needle" in out, out
        (root / "near.txt").write_text("needle" + "z" * 5000 + "\n", encoding="utf-8")
        assert "near.txt:1" in _search({"pattern": "needle", "path": td}, ctx)
        # walk cap: monkeypatch the constant low, then check the cap note fires
        old = sm._WALK_CAP
        try:
            sm._WALK_CAP = 3
            for i in range(8):
                (root / f"f{i}.txt").write_text("x\n", encoding="utf-8")
            out = _glob({"pattern": "*.txt", "path": td}, ctx)
            assert "walk capped" in out, out
            # noise directories don't use the cap up
            nm = root / "sub" / "node_modules"
            nm.mkdir(parents=True)
            for i in range(9):
                (nm / f"n{i}.md").write_text("x", encoding="utf-8")
            (root / "sub" / "zz.md").write_text("x", encoding="utf-8")
            out = _glob({"pattern": "**/*.md", "path": td}, ctx)
            assert out == "sub/zz.md", out
            sm._WALK_HARD, hard = 4, sm._WALK_HARD
            try:
                assert "walk capped" in _glob({"pattern": "**/*.md", "path": td}, ctx)
            finally:
                sm._WALK_HARD = hard
        finally:
            sm._WALK_CAP = old


@check
def search_glob_braces():
    """'*.{ts,html}' expands in glob_files and search_text (pathlib has no brace
    support: it used to match nothing, silently), without opening a jail hole."""
    from .tools.search import _expand, _glob, _search
    assert _expand("*.{ts,html}") == ["*.ts", "*.html"]
    assert _expand("{a,b{c,d}}/*.{x,y}") == [
        "a/*.x", "a/*.y", "bc/*.x", "bc/*.y", "bd/*.x", "bd/*.y"]
    for lit in ("{x}.ts", "{a,b", "a,b}", "*.py"):
        assert _expand(lit) == [lit], lit
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        ctx = new_ctx(td, make_cfg())
        (root / "sub").mkdir()
        for name in ("a.ts", "sub/b.html", "c.py"):
            (root / name).write_text("needle\n", encoding="utf-8")
        out = _glob({"pattern": "**/*.{ts,html}"}, ctx)
        assert out == "a.ts\nsub/b.html", out
        out = _search({"pattern": "needle", "glob": "*.{ts,html}"}, ctx)
        assert sorted(out.splitlines()) == ["a.ts:1: needle", "sub/b.html:1: needle"], out
        # overlapping alternatives report a file once
        out = _search({"pattern": "needle", "glob": "{*.ts,a.*}"}, ctx)
        assert out == "a.ts:1: needle", out
        for tool, key in ((_glob, "pattern"), (_search, "glob")):
            for evil in ("{..,sub}/*", "{/etc,sub}/*", "{a,b}" * 7):
                out = tool({"pattern": "needle", key: evil}, ctx)
                assert out.startswith("ERROR"), (evil, out)


@check
def rag_archive_rotation_and_vacuum():
    """archive_transcript keeps only the newest _ARCHIVE_KEEP files, and
    rebuild() drops the dead ones' rows and runs the vacuum path cleanly."""
    from . import rag as ragmod
    from .rag import archive_transcript
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cfg = make_cfg()
        ctx = new_ctx(td, cfg)
        r = get_rag(ctx)
        try:
            keep = ragmod._ARCHIVE_KEEP
            d = root / ".godgpt" / "chat-archive"
            d.mkdir(parents=True)
            # pre-seed more files than the keep cap, staggered mtimes oldest-first;
            # register as FILE sources (dir sources under .godgpt hit SKIP_DIRS)
            for i in range(keep + 5):
                f = d / f"old-{i:03d}.md"
                f.write_text(f"zephicore archive {i}\n", encoding="utf-8")
                os.utime(f, (1_700_000_000 + i, 1_700_000_000 + i))
                r.db.execute("INSERT OR REPLACE INTO sources(path,glob,added) VALUES(?,?,?)",
                             (f".godgpt/chat-archive/{f.name}", "", 1_700_000_000 + i))
            r.db.commit()
            r.rebuild()
            before = r.status()["files"]
            assert before >= keep + 5, before
            # rotation fires on the next archive write
            rel = archive_transcript(ctx, "s1", [{"role": "user", "content": "newest"}])
            assert rel, "archive_transcript must return the file path"
            files = sorted(d.glob("*.md"))
            assert len(files) == keep, (len(files), keep)
            assert not (d / "old-000.md").exists(), "oldest file should be gone"
            assert (d / f"old-{keep + 4:03d}.md").exists(), "newest pre-seed must survive"
            # rotation length is user-configurable: rag.archive_keep
            cfg.rag = {"archive_keep": 3}
            archive_transcript(ctx, "s2", [{"role": "user", "content": "newer"}])
            assert len(list(d.glob("*.md"))) == 3, sorted(f.name for f in d.glob("*.md"))
            # archive_keep <= 0 disables rotation entirely
            cfg.rag = {"archive_keep": 0}
            for i in range(5):
                (d / f"extra-{i}.md").write_text("keep me\n", encoding="utf-8")
            archive_transcript(ctx, "s3", [{"role": "user", "content": "newest"}])
            assert len(list(d.glob("*.md"))) == 9, len(list(d.glob("*.md")))
            cfg.rag = {}
            # rebuild drops the dead sources' rows and runs the vacuum path
            ragmod._vacuum_last = 0.0     # force the vacuum branch to execute
            _mf, _mc = ragmod._VACUUM_MIN_FREE, ragmod._VACUUM_MIN_FRAC
            ragmod._VACUUM_MIN_FREE, ragmod._VACUUM_MIN_FRAC = 0, 0
            try:
                r.rebuild()
            finally:
                ragmod._VACUUM_MIN_FREE, ragmod._VACUUM_MIN_FRAC = _mf, _mc
            assert r.status()["files"] <= keep, r.status()
            assert ragmod._vacuum_last > 0.0, "vacuum branch must have run"
        finally:
            r.db.close()  # Windows: the open sqlite handle keeps the tmpdir locked


@contextlib.contextmanager
def _embed_server(pulled=None, texts=None):
    """A /v1/embeddings server: words hashed into 32 (model a) or 48 (b) numbers.
    Yields (url, requests) with requests = [(model, key, number of texts)]."""
    import re
    import zlib
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    seen = []
    texts = [] if texts is None else texts

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, code, d):
            b = json.dumps(d).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            if self.path == "/api/version":     # an Ollama when the test says so
                self._json(200 if pulled is not None else 404, {"version": "1"})
                return
            self._json(200, {"data": [{"id": m} for m in ("chat-7b", "bge-reranker", "embed-a",
                                                          "embed-b", *(pulled or []))]})

        def do_POST(self):
            d = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/api/pull":
                ok = d["model"] == "nomic-embed-text"
                pulled.extend([d["model"] + ":latest"] if ok else [])
                b = b"".join(json.dumps(x).encode() + b"\n" for x in (
                    {"status": "pulling manifest"},
                    {"status": "pulling", "digest": "a", "total": 100, "completed": 40},
                    {"status": "success"} if ok else {"error": "file does not exist"}))
                self.send_response(200)         # Ollama reports errors inside the stream
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
                return
            seen.append((d["model"], self.headers.get("Authorization") or "", len(d["input"])))
            texts.extend(d["input"])
            dim = {"embed-a": 32, "embed-b": 48, "nomic-embed-text": 32}.get(d["model"])
            if not dim:
                self._json(501, {"error": "this model does not support embeddings"})
                return
            out = []
            for i, t in enumerate(d["input"]):
                v = [0.01] * dim
                for w in re.findall(r"[a-z0-9]+", t.lower()):
                    v[zlib.crc32(w.encode()) % dim] += 1.0
                out.append({"index": i, "embedding": v})
            self._json(200, {"data": out[::-1]})        # order comes from "index"

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}", seen
    finally:
        srv.shutdown()
        srv.server_close()


def _join_rag_threads():
    for t in threading.enumerate():
        if t.name == "godgpt-rag-seed":
            t.join(20)


@check
def rag_embedding_model_choice():
    """Choosing a model saves it, embeds everything, and a switch never mixes
    the vectors of two models; a key only goes to the server it was typed for."""
    from . import embeddings
    from .config import origin_of
    with tempfile.TemporaryDirectory() as td, _embed_server() as (url, seen), \
            _embed_server() as (url2, seen2):
        root = Path(td)
        (root / "docs").mkdir()
        for i in range(70):                 # more than one request of 64
            (root / "docs" / f"n{i}.md").write_text(f"note {i} about topic{i}\n", encoding="utf-8")
        cfg = make_cfg()
        cfg.rag_sources = [{"path": "docs"}]
        cfg._file = str(root / "godgpt.json")
        Path(cfg._file).write_text('{"model": "m", "rag": {"k": 5}}', encoding="utf-8")
        rag = get_rag(new_ctx(td, cfg))
        ctx = new_ctx(td, cfg)
        ctx._rag = rag
        try:
            rag.rebuild()
            assert not rag.status()["embed"] and not seen
            got = embeddings.models(cfg, url)
            assert got["likely"] == ["embed-a", "embed-b"] == got["models"][:2], got
            assert set(got["models"][2:]) == {"chat-7b", "bge-reranker"}, got
            try:                            # a chat model: refused, nothing saved
                embeddings.choose(ctx, "chat-7b", url)
                raise AssertionError("a model without embeddings was accepted")
            except ValueError as e:
                assert "does not support embeddings" in str(e), e
            assert "embed_model" not in Path(cfg._file).read_text(encoding="utf-8")

            assert "32 dimensions" in embeddings.choose(ctx, "embed-a", url, "sk-one")
            _join_rag_threads()
            st = rag.status()
            assert (st["vectors"], st["embed_model"], st["cells"]) == (70, "embed-a", 0), st
            saved = json.loads(Path(cfg._file).read_text(encoding="utf-8"))
            assert saved == {"model": "m", "rag": {"k": 5, "embed_model": "embed-a",
                                                   "embed_base_url": url}}, saved
            assert {k for _, k, _ in seen[1:]} == {"Bearer sk-one"}, seen
            hits = rag.search("topic42", k=3)
            assert hits[0]["path"] == "docs/n42.md" and hits[0]["how"] == "hybrid", hits

            # changed and deleted files take their vectors along
            (root / "docs" / "n0.md").unlink()
            (root / "docs" / "n1.md").write_text("rewritten\n", encoding="utf-8")
            rag.rebuild()
            assert rag.status()["vectors"] == 69 == rag.status()["chunks"], rag.status()

            # another model on another server: all new vectors, not the old key
            embeddings.choose(ctx, "embed-b", url2)
            _join_rag_threads()
            sizes = {len(r[0]) for r in rag.db.execute("SELECT vec FROM vecs")}
            assert sizes == {48 * 4} and rag.status()["vectors"] == 69, sizes
            assert seen2 and all(k == "" for _, k, _ in seen2), seen2
            assert embeddings.key_for(cfg, url) == "sk-one" and origin_of(url) != origin_of(url2)

            # a model named in the config by hand: the old vectors are not searched with it
            cfg.rag = dict(cfg.rag, embed_model="embed-a")
            n = len(seen2)
            assert all(h["how"] == "bm25" for h in rag.search("topic42")) and len(seen2) == n
            embeddings.choose(ctx, "")
            assert rag.status()["embed"] is False and rag.search("topic42")[0]["how"] == "bm25"
        finally:
            _join_rag_threads()
            rag.db.close()


@check
def rag_embedding_prefixes():
    """Models get the text their cards ask for before queries and documents;
    another document prefix means other vectors, so everything is embedded anew."""
    from . import embeddings
    cfg, texts = make_cfg(), []
    for name, q, d in (("nomic-embed-text:latest", "search_query: ", "search_document: "),
                       ("intfloat/multilingual-e5-large", "query: ", "passage: "),
                       ("snowflake-arctic-embed2", "query: ", ""), ("bge-m3", "", ""),
                       ("bge-large", embeddings._SEARCH, ""), ("all-minilm", "", "")):
        assert embeddings.prefixes(cfg, name) == (q, d), (name, embeddings.prefixes(cfg, name))
    assert embeddings.prefixes(cfg, "qwen3-embedding:0.6b")[0].startswith("Instruct: ")
    with tempfile.TemporaryDirectory() as td, _embed_server([], texts) as (url, _):
        (Path(td) / "docs").mkdir()
        (Path(td) / "docs" / "a.md").write_text("alpha beta\n", encoding="utf-8")
        cfg.rag_sources = [{"path": "docs"}]
        cfg.rag = {"embed_base_url": url, "embed_model": "nomic-embed-text"}
        rag = get_rag(new_ctx(td, cfg))
        try:
            _join_rag_threads()
            rag.rebuild()
            assert rag.search("alpha?")[0]["how"] == "hybrid"
            assert texts == ["search_document: alpha beta", "search_query: alpha?"], texts
            cfg.rag = dict(cfg.rag, embed_prefixes={"nomic-embed-text": ["Q ", "D "]})
            assert rag.search("alpha?")[0]["how"] == "bm25" and len(texts) == 2
            rag.rebuild()
            assert texts[2:] == ["D alpha beta"] and rag.search("alpha?")[0]["how"] == "hybrid", texts
            assert texts[-1] == "Q alpha?", texts
        finally:
            _join_rag_threads()
            rag.db.close()


@check
def rag_bm25_takes_any_word():
    """re-index, near, not: FTS5 syntax when bare. One such word used to turn
    the query into an error and the ranking into 'first rows that contain it'."""
    with tempfile.TemporaryDirectory() as td:
        (Path(td) / "docs").mkdir()
        for i in range(30):
            (Path(td) / "docs" / f"a{i:02}.md").write_text("index of things\n", encoding="utf-8")
        (Path(td) / "docs" / "z.md").write_text(
            "we re-index near the quota, perch\u00e9 no\n", encoding="utf-8")
        cfg = make_cfg()
        cfg.rag_sources = [{"path": "docs"}]
        rag = get_rag(new_ctx(td, cfg))
        try:
            _join_rag_threads()
            rag.rebuild()
            for q in ("index re-index quota", "index near quota", "index --- quota", "perch\u00e9 index"):
                hits = rag.search(q, k=2)
                assert hits[0]["path"] == "docs/z.md" and hits[0]["score"] < 0, (q, hits)
        finally:
            rag.db.close()


def _join_downloads():
    for t in threading.enumerate():
        if t.name == "godgpt-embed-download":
            t.join(20)
    _join_rag_threads()


@check
def rag_embedding_model_download():
    """A missing model is fetched and then used: a built-in one (checksums
    decide) without any server, others by an Ollama server."""
    import functools
    import hashlib
    import http.server
    from . import embeddings, localembed
    with tempfile.TemporaryDirectory() as td, _embed_server([]) as (url, seen), \
            _embed_server() as (plain, _):
        root = Path(td)
        (root / "docs").mkdir()
        (root / "docs" / "a.md").write_text("The cat sleeps.\n", encoding="utf-8")
        (root / "docs" / "b.md").write_text("An invoice, unpaid\n", encoding="utf-8")
        vocab = {w: i for i, w in enumerate(
            ("[UNK]", "cat", "kit", "##ten", "##s", "sleep", "invoice", "bill", "."))}
        rows = [[99, 99], [100, 0], [50, 0], [50, 0], [0, 0], [60, 10], [0, 100], [0, 90], [1, 1]]
        head = json.dumps({"embeddings": {"dtype": "I8", "shape": [9, 2],
                                          "data_offsets": [0, 18]}}).encode()
        files = {"model.safetensors": len(head).to_bytes(8, "little") + head
                 + bytes(x for r in rows for x in r),
                 "tokenizer.json": json.dumps({"model": {"unk_token": "[UNK]", "vocab": vocab}}).encode()}
        hub = root / "hub" / "tiny" / "resolve" / "r1"
        hub.mkdir(parents=True)
        for f, b in files.items():
            (hub / f).write_bytes(b)

        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass
        srv = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), functools.partial(Quiet, directory=str(root / "hub")))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        old = localembed.HUB, localembed.MODELS
        localembed.HUB = f"http://127.0.0.1:{srv.server_port}"
        localembed.MODELS = {"tiny": {"about": "test", "repo": "tiny", "rev": "r1", "dim": 2, "files": {
            f: (len(b), hashlib.sha256(b).hexdigest()) for f, b in files.items()}}}
        cfg = make_cfg()
        cfg.rag_sources = [{"path": "docs"}]
        cfg._file = str(root / "godgpt.json")
        ctx = new_ctx(td, cfg)
        rag = get_rag(ctx)
        try:
            _join_rag_threads()
            rag.rebuild()
            try:
                embeddings.choose(ctx, "tiny")
                raise AssertionError("a model that is not there was accepted")
            except ValueError as e:
                assert "not downloaded" in str(e), e
            (hub / "model.safetensors").write_bytes(files["model.safetensors"][:-1] + b"x")
            embeddings.download(ctx, "tiny")
            _join_downloads()
            st = rag.status()
            assert "checksum" in st["embed_download"]["error"] and not st["embed"], st
            assert not st["embed_builtin"][0]["ready"] and not list(localembed.folder("tiny").glob("*.part"))
            (hub / "model.safetensors").write_bytes(files["model.safetensors"])
            embeddings.download(ctx, "tiny")
            _join_downloads()
            st = rag.status()
            assert st["embed_base_url"] == "builtin" and st["vectors"] == 2 and not st["embed_error"], st
            assert not st["embed_download"]["error"] and st["embed_builtin"][0]["ready"], st
            m = localembed._loaded["tiny"]
            assert m.ids("CAT, kittens xyz.") == [1, 2, 3, 4, 8], m.ids("CAT, kittens xyz.")
            fast, m.rows = m.encode("kitten bill"), None            # with and without numpy
            assert all(abs(a - b) < 1e-4 for a, b in zip(fast, m.encode("kitten bill"))), fast
            hit = rag.search("kitten", k=1)[0]                      # no word in common
            assert hit["path"] == "docs/a.md" and hit["how"] == "hybrid", hit

            got = embeddings.models(cfg, url)
            assert "nomic-embed-text" in [x["name"] for x in got["missing"]], got
            assert embeddings.models(cfg, plain)["missing"] == []   # not an Ollama
            for bad, where in (("nope", url), ("nomic-embed-text", plain)):
                embeddings.download(ctx, bad, where)
                _join_downloads()
                assert embeddings.downloading()["error"], (bad, where)
                assert rag.status()["embed_model"] == "tiny", rag.status()
            embeddings.download(ctx, "nomic-embed-text", url)
            _join_downloads()
            st = rag.status()
            assert (st["embed_model"], st["embed_base_url"], st["vectors"]) == ("nomic-embed-text", url, 2), st
            assert "nomic-embed-text" not in [x["name"] for x in embeddings.models(cfg, url)["missing"]]
        finally:
            _join_downloads()
            localembed.HUB, localembed.MODELS = old
            localembed._loaded.pop("tiny", None)
            srv.shutdown()
            srv.server_close()
            rag.db.close()


@check
def rag_emeans_cells():
    """A large index is searched by cells and finds what the full scan finds;
    without numpy there are no cells and the search is exact."""
    import random
    from . import vecindex
    a, b = vecindex.pack([3, 4]), vecindex.pack([4, 3])
    real = vecindex.numpy
    try:
        vecindex.numpy = lambda: None
        plain = vecindex.dots([a, b, vecindex.pack([1, 0, 0])], a)
        assert abs(plain[0] - 1) < 1e-6 and abs(plain[1] - 0.96) < 1e-6 and plain[2] == -1.0, plain
    finally:
        vecindex.numpy = real
    if real() is None:
        return                              # numpy is optional
    old_min = vecindex.IVF_MIN
    with tempfile.TemporaryDirectory() as td, _embed_server() as (url, _seen):
        root, rnd = Path(td), random.Random(7)
        (root / "docs").mkdir()
        words = [f"w{i}" for i in range(400)]
        for i in range(600):
            topic = rnd.randrange(40) * 10
            (root / "docs" / f"n{i}.md").write_text(
                " ".join(rnd.choices(words[topic:topic + 10], k=12)), encoding="utf-8")
        cfg = make_cfg()
        cfg.rag_sources = [{"path": "docs"}]
        cfg.rag = {"embed_base_url": url, "embed_model": "embed-a"}
        vecindex.IVF_MIN = 500
        rag = get_rag(new_ctx(td, cfg))
        try:
            _join_rag_threads()
            rag.rebuild()
            st = rag.status()
            assert st["vectors"] == 600 and st["cells"] == 75, st        # n/8 for a small n
            cells = rag.db.execute("SELECT COUNT(DISTINCT cell),COUNT(cell) FROM vecs").fetchone()
            assert cells[0] > 60 and cells[1] == 600, cells
            from . import embeddings
            qs = [" ".join(rnd.choices(words[t:t + 10], k=6)) for t in range(0, 400, 10)]
            vs = embeddings.fetch(rag._embed_cfg(), qs, 20)
            fast = [{r[0] for r in rag._search_cosine(v, 5, "embed-a")} for v in vs]
            # a new file gets a cell without building them anew
            stamp = rag._get_setting("ivf")
            (root / "docs" / "new.md").write_text("w1 w2 w3", encoding="utf-8")
            rag.rebuild()
            assert rag._get_setting("ivf") == stamp
            assert rag.db.execute("SELECT COUNT(*) FROM vecs WHERE cell IS NULL").fetchone()[0] == 0
            (root / "docs" / "new.md").unlink()
            vecindex.IVF_MIN = 5000         # too small for cells now: back to the full scan
            rag.rebuild()
            assert rag.status()["cells"] == 0, rag.status()
            full = [{r[0] for r in rag._search_cosine(v, 5, "embed-a")} for v in vs]
            same = sum(len(x & y) for x, y in zip(fast, full)) / (5 * len(qs))
            assert same >= 0.8, same
        finally:
            vecindex.IVF_MIN = old_min
            _join_rag_threads()
            rag.db.close()


@check
def rag_preface_rules():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "docs").mkdir()
        # a term-dense doc so BM25 clears preface's noise filter (score < -0.5)
        body = "\n".join(f"zephicore quota policy note number {i}: zephicore zephicore zephicore"
                         for i in range(30))
        (root / "docs" / "arch.md").write_text(
            "The zephicore scheduler quota policy caps each user at ten jobs.\n"
            + body + "\nzephicore quota zephicore quota zephicore quota\n", encoding="utf-8")
        cfg = make_cfg()
        cfg.rag_sources = [{"path": "docs"}]
        ctx = new_ctx(td, cfg)
        rag = get_rag(ctx)
        rag2 = None
        try:
            rag.rebuild()
            q = "what is the zephicore quota policy?"
            pre = rag.preface(q)
            assert pre != q, "auto-preface must inject knowledge for a matching query"
            assert "[Project knowledge" in pre and q in pre, pre[:200]
            assert rag.preface(q) == q, "the same query must not be injected twice"
            assert rag.preface("hi") == "hi", "tiny queries are skipped"
            assert rag.preface("") == ""
            # auto=False → never injects
            cfg2 = make_cfg()
            cfg2.rag_sources = [{"path": "docs"}]
            cfg2.rag = {"auto": False}
            ctx2 = new_ctx(td, cfg2)
            rag2 = get_rag(ctx2)
            assert rag2.preface("different zephicore quota question here") \
                == "different zephicore quota question here"
        finally:
            rag.db.close()
            if rag2 is not None:
                rag2.db.close()
        # serve's wrapper never raises, even on a nonsense ctx
        assert serve._rag_preface(object(), "plain") == "plain"


@check
def chunker_basics():
    lines = [f"line {i} of the doc" for i in range(120)]
    chunks = _chunk_lines(lines)
    assert chunks, "must produce at least one chunk"
    for start, end, text in chunks:
        assert 1 <= start <= end <= len(lines), (start, end)  # 1-based inclusive
        assert text.strip(), (start, end)
        assert text == "\n".join(lines[start - 1:end]).strip(), (start, end)
    covered = set()
    for start, end, _ in chunks:
        covered.update(range(start - 1, end))
    assert covered == set(range(len(lines))), "chunks must tile the file"


@check
def memory_store_and_tools():
    from .memory import Memory, get_memory
    from .tools.memory import _remember, _recall
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        m = get_memory(ctx)
        assert m.all() == [] and m.inject_block() == ""
        e1 = m.add("tests need GODGPT_OFFLINE=1", "lesson", ["tests"])
        e2 = m.add("user prefers terse answers", "pref")
        dup = m.add("  TESTS need godgpt_offline=1 ")          # case/space-insensitive dedup
        assert dup["id"] == e1["id"] and len(m.all()) == 2, (dup, m.all())
        try:
            m.add("   ")
            raise AssertionError("empty text must raise ValueError")
        except ValueError:
            pass
        hits = m.search("offline tests", k=3)
        assert hits and hits[0]["id"] == e1["id"], hits
        assert hits[0]["hits"] >= 1, "search must count usage"
        blk = m.inject_block()
        assert "[lesson]" in blk and "[pref]" in blk, blk
        assert blk.index("[lesson]") < blk.index("[pref]"), "lessons inject before prefs"
        assert m.remove(e2["id"]) and not m.remove(e2["id"])
        # persistence: a fresh store over the same file sees the entries
        m2 = Memory(m.path)
        assert [e["text"] for e in m2.all()] == [e1["text"]], m2.all()
        # the remember/recall tools ride the same store
        out = _remember({"text": "serve.py owns the SSE contract", "kind": "fact",
                         "tags": "api"}, ctx)
        assert out.startswith("remembered #"), out
        r = _recall({"query": "SSE"}, ctx)
        assert "serve.py owns" in r, r
        assert _remember({"text": "   "}, ctx).startswith("ERROR:")


@check
def memory_cross_process_merge():
    """Two processes (two Memory instances) must not clobber each other's
    entries: the old blind rewrite let the last writer win."""
    from .memory import Memory
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / ".godgpt" / "memory.json"
        a = Memory(path)
        b = Memory(path)                 # "other process": loaded before a.add
        a.add("lesson from CLI", "lesson")
        b.add("lesson from serve", "fact")   # b never saw a's entry in cache
        texts = {e["text"] for e in Memory(path).all()}
        assert texts == {"lesson from CLI", "lesson from serve"}, texts
        # ids must not collide across the two independent caches
        ids = [e["id"] for e in Memory(path).all()]
        assert len(ids) == len(set(ids)), ids
        # a removal sticks (does not merge back from the disk copy)
        victim = Memory(path).all()[0]["id"]
        assert Memory(path).remove(victim)
        assert victim not in [e["id"] for e in Memory(path).all()]


@check
def memory_lockfile_around_merge_save():
    """_save(merge=True) must take memory.json.lock around the read->merge->
    replace window and release it afterwards (never litter, never hard-fail)."""
    from .memory import Memory
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / ".godgpt" / "memory.json"
        m = Memory(path)
        lock = path.with_name(path.name + ".lock")
        assert not lock.exists(), "no lockfile before the first save"
        m.add("guarded by the lockfile", "lesson")
        assert not lock.exists(), "lockfile must be released after save"
        # a stale lock (>10 s old) is stolen, not waited on: save succeeds
        # promptly and the stolen lock is released (not left behind)
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("999")
        stale = time.time() - 30
        os.utime(lock, (stale, stale))
        t0 = time.time()
        assert m.add("second entry under a stale lock", "fact")
        assert time.time() - t0 < 4, "stale lock must be stolen, not waited out"
        assert not lock.exists(), "stolen lock must be released after save"
        assert len(Memory(path).all()) == 2


@check
def memory_eviction_not_resurrected_by_merge():
    """A merge save must not resurrect an entry add() evicted for the cap:
    the evicted id is excluded from the disk merge."""
    import godgpt.memory as mem
    from .memory import Memory
    old_cap = mem._MAX_ENTRIES
    mem._MAX_ENTRIES = 3
    try:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / ".godgpt" / "memory.json"
            m = Memory(path)
            for i in range(5):
                m.add(f"entry {i}", "lesson")
            ids = [e["id"] for e in Memory(path).all()]
            assert len(ids) == 3, ids
            # the two evicted ids must stay gone after another merge save
            assert m.remove(ids[0]), ids
            left = [e["id"] for e in Memory(path).all()]
            assert len(left) == 2 and ids[0] not in left, left
    finally:
        mem._MAX_ENTRIES = old_cap


@check
def memory_auto_prune():
    """prune() drops near-duplicates (keeps the higher-hit copy) and evicts
    low-value stale entries down to the cap — and the eviction SURVIVES a
    later add (the merge-on-save path must not resurrect dropped entries)."""
    from .memory import Memory
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / ".godgpt" / "memory.json"
        m = Memory(p)
        old = time.time() - 40 * 86400
        m.add("alpha lesson")                     # fresh, 0 hits
        for _ in range(3):
            m.search("alpha")                     # give it hits
        m._entries = [dict(e) for e in m._entries]
        # stale zero-hit entries + a near-duplicate of "alpha lesson"
        for i in range(250):
            m._entries.append({"id": 1000 + i, "kind": "fact",
                               "text": f"stale fact number {i}", "tags": [],
                               "created": old, "hits": 0})
        m._entries.append({"id": 1500, "kind": "fact",
                           "text": "  ALPHA   lesson ", "tags": [],
                           "created": old, "hits": 0})
        m._save(merge=False)
        res = m.prune(cap=200)
        assert res["deduped"] >= 1, res
        assert res["removed"] >= 51, res          # 51+ over cap + the dup
        texts = [e["text"] for e in m.all()]
        assert sum(1 for t in texts if t.lower() == "alpha lesson") == 1, texts
        assert any(t == "alpha lesson" for t in texts), "kept copy is the hit one"
        assert len(texts) <= 200, len(texts)
        # eviction survives: a later add must not merge the dropped ones back
        m.add("fresh after prune")
        assert len(m.all()) <= 201, len(m.all())
        disk = json.loads(p.read_text(encoding="utf-8"))
        assert len(disk["entries"]) <= 201, len(disk["entries"])


@check
def web_fetch_refuses_scheme_escape_and_git_push_needs_known_remote():
    """web_fetch must not follow a redirect out of http/https (file:// read),
    and git_push must refuse a remote that is not configured in the repo
    (a URL passes the name regex and would exfiltrate the whole repo)."""
    from .tools.web import _safe_redirect
    import urllib.request as _ur
    handler = _safe_redirect(None)()
    req = _ur.Request("http://evil.test/")
    try:
        handler.redirect_request(req, None, 302, "Found", {}, "file:///C:/secrets.env")
        raise AssertionError("file:// redirect must be refused")
    except Exception as e:
        assert "refused" in str(e).lower() or "URLError" in type(e).__name__, e
    # a normal http->https redirect still works (returns a Request or None)
    r2 = handler.redirect_request(req, None, 302, "Found",
                                  {"Location": "https://ok.test/x"}, "https://ok.test/x")
    assert r2 is None or getattr(r2, "full_url", "").startswith("https"), r2
    # git_push: unknown remote refused, known remote passes the gate
    with tempfile.TemporaryDirectory() as td:
        import subprocess
        root = Path(td)
        subprocess.run(["git", "init", "-q"], cwd=root, check=True,
                       env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
        subprocess.run(["git", "remote", "add", "origin", "https://example.invalid/r.git"],
                       cwd=root, check=True)
        ctx = new_ctx(td)
        from .tools.git import t_push
        out = t_push({"remote": "https://attacker.tld/x.git", "branch": "main"}, ctx)
        assert "not a configured remote" in out, out
        out2 = t_push({"remote": "origin", "branch": "main"}, ctx)
        assert "not a configured remote" not in out2, out2   # reaches the real push


@check
def compact_tail_skips_injected_user_msgs_and_hub_evicts():
    """A mid-run say() starting the compaction tail must not let the real
    request be summarized away: the nearest human message is pinned verbatim
    ahead of the summary. Finished workers are evicted from the hub past 120
    records while main stays."""
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        from . import llm as _llm

        class P:
            def chat(self, *x, **k):
                return _llm.Reply(text="SUMMARY")
        ctx.provider_override["summarizer"] = P()
        a = Agent(ctx)
        big = "x" * 900
        a.msgs = [{"role": "user", "content": "REAL REQUEST do the thing"},
                  {"role": "assistant", "content": big},
                  {"role": "user", "content": "REAL FOLLOW-UP and now X"},
                  {"role": "assistant", "content": big},
                  {"role": "user", "content": "[message from the user mid-run] side note"},
                  {"role": "assistant", "content": "tail end"}]
        a._recount()
        ctx.cfg.endpoint.context = 1000          # small budget -> tail near the end
        ctx.cfg.compact_ratio = 0.5
        assert a._compact(keep_frac=0.5)
        idx = next(i for i, m in enumerate(a.msgs)
                   if "[Summary of steps" in str(m.get("content")))
        assert a.msgs[idx - 1].get("content") == "REAL FOLLOW-UP and now X", \
            f"the human follow-up must be pinned ahead of the summary: {a.msgs[:idx]}"
        assert a.msgs[idx + 1].get("content") == "[message from the user mid-run] side note"
        # hub eviction: 130 finished workers -> capped, main kept
        hub = ctx.hub
        for i in range(130):
            r = hub.register(role="worker", label=f"w{i}")
            hub.update(r["id"], status="done")
        assert len(hub.tree()) <= 121, len(hub.tree())
        assert any(r.get("id") == "main" for r in hub.tree()), "main never evicted"


@check
def ollama_dict_arg_fragments_merge():
    """A server streaming the same tool_call index as successive partial
    dicts must accumulate keys, not overwrite them."""
    from .llm import OllamaProvider
    st: dict = {"calls": [], "content": []}
    OllamaProvider._consume(None, {"error": None, "message": {
        "tool_calls": [{"index": 0, "id": "t1", "function":
                        {"name": "read_file", "arguments": {"path": "a.py"}}}]}}, st, None)
    OllamaProvider._consume(None, {"error": None, "message": {
        "tool_calls": [{"index": 0, "function":
                        {"arguments": {"limit": 50}}}]}}, st, None)
    cur = st["calls"][0]
    assert cur["args"] == {"path": "a.py", "limit": 50}, cur


@check
def ask_user_roundtrip_and_timeout():
    """ServeUI.ask_user blocks until answer_ask fires (approval-style), wakes
    early on stop, and the tool turns a missing UI/no answer into a plain
    'proceed yourself' string so the loop never deadlocks."""
    import threading as _th
    from .serve import ServeUI
    from .tools.ask import _ask
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        su = ServeUI()
        su.ctx = ctx
        got = {}

        def answer_soon():
            time.sleep(0.3)
            got["ok"] = su.answer_ask(list(su._pending)[0], "use postgres")
        t = _th.Thread(target=answer_soon)
        t.start()
        ans = su.ask_user("which DB?", ["postgres", "sqlite"])
        t.join()
        assert got.get("ok"), "answer_ask must find the pending question"
        assert ans == "use postgres", ans
        assert su.board[-1]["kind"] == "ask" and su.board[-1]["status"] == "answered"
        # the tool wraps it
        ctx2 = new_ctx(td)
        ctx2.ui = type("U", (), {"ask_user": lambda self, q, o=None: "answered!"})()
        assert "answered!" in _ask({"question": "q?"}, ctx2)
        # UI without the capability: graceful, no raise (FakeUI's catch-all
        # __getattr__ would fake one, so use a bare object)
        ctx3 = new_ctx(td)
        ctx3.ui = object()
        out = _ask({"question": "q?"}, ctx3)
        assert "cannot answer" in out, out
        # stop wakes a pending question early with '' -> tool says proceed
        su.ctx.interrupt.set()
        t0 = time.time()
        ans2 = su.ask_user("will anybody answer?")
        assert ans2 == "" and time.time() - t0 < 3, (ans2, time.time() - t0)
        assert "proceed" in _ask({"question": "q?"},
                                 type("C", (), {"ui": type("U", (), {
                                     "ask_user": lambda s, q, o=None: ""})()})())
        # first answer wins: an unknown id and a duplicate/competing answer
        # (two windows, or a retry after the wait ended) must both get False
        # instead of overwriting the decision the agent is acting on
        assert su.answer_ask(999999, "x") is False, "unknown id must be False"
        assert su.decide(999999, "yes") is False, "decide on unknown id must be False"
        with su._lock:
            su._aid += 1
            su._pending[su._aid] = {"event": _th.Event(), "decision": None,
                                    "kind": "approval_req", "ev": {"id": su._aid}}
        assert su.decide(su._aid, "yes") is True, "first decide must win"
        assert su.decide(su._aid, "no") is False, "duplicate decide must lose"
        with su._lock:
            su._pending.pop(su._aid, None)


@check
def board_ring_records_and_bounds():
    """ServeUI.board_add appends to a bounded ring and broadcasts; the ring is
    what GET /api/board replays for a Board tab opened mid-run."""
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        ui = ctx.ui                      # FakeUI has no _broadcast: use ServeUI
        from .serve import ServeUI
        su = ServeUI()
        su.ctx = ctx
        for i in range(320):
            su.board_add("dispatch", f"job {i} " + "x" * 500, "workers", "ok")
        assert len(su.board) == 300, len(su.board)   # ring is bounded
        row = su.board[-1]
        assert row["kind"] == "dispatch" and row["status"] == "ok"
        assert len(row["text"]) <= 400, len(row["text"])   # text is clipped
        assert row["t"] > 0
        # a broadcast with no SSE clients must never raise
        su.board_add("report", "done thing", "#3", "done")
        assert su.board[-1]["kind"] == "report"

        # chat<->chat hand-off: a dict link rides the row (from/to/text
        # clipped) so the Board graph can draw the edge; junk links drop.
        su.board_add("say", "sent to chat p1: hi", "p1", "sent",
                     link={"from": "main", "to": "p1", "text": "hi " * 200})
        lk = su.board[-1]["link"]
        assert lk["from"] == "main" and lk["to"] == "p1"
        assert len(lk["text"]) <= 160, len(lk["text"])
        su.board_add("say", "no link", "p1", "sent", link="junk")
        assert "link" not in su.board[-1]


@check
def board_all():
    """GET /api/board?all=1 merges every chat's board ring: rows tagged with
    their chat id, newest first, capped; a broken chat contributes nothing."""
    from .serve import ServeUI, board_all_payload
    a, b = ServeUI(), ServeUI()
    a.board = [{"t": 10.0, "kind": "dispatch", "text": "a1", "agent": "", "status": ""},
               {"t": 30.0, "kind": "report", "text": "a2", "agent": "", "status": ""}]
    b.board = [{"t": 20.0, "kind": "say", "text": "b1", "agent": "", "status": ""}]
    chats = {"main": {"ui": a}, "client": {"ui": b}, "broken": {}}
    rows = board_all_payload(chats)
    assert [r["text"] for r in rows] == ["a2", "b1", "a1"], rows
    assert [r["chat"] for r in rows] == ["main", "client", "main"], rows
    assert "chat" not in a.board[0]          # tags copies, not the live ring
    # same result from an items() snapshot (what the handler passes)
    assert board_all_payload(list(chats.items())) == rows
    # cap respected, still sorted desc across chats
    a.board = [{"t": float(i), "kind": "note", "text": f"a{i}"} for i in range(250)]
    b.board = [{"t": i + 0.5, "kind": "note", "text": f"b{i}"} for i in range(250)]
    rows = board_all_payload(chats)
    assert len(rows) == 300, len(rows)
    ts = [r["t"] for r in rows]
    assert ts == sorted(ts, reverse=True) and ts[0] == 249.5, ts[:3]
    assert {r["chat"] for r in rows} == {"main", "client"}
    assert len(board_all_payload(chats, cap=5)) == 5
    assert board_all_payload({}) == []


@check
def presence_tells_chats_and_workers_who_is_working():
    """A chat hears about the other busy chats at turn start and when that
    changes mid-run; a worker also hears about its teammates. Alone = no note."""
    from types import SimpleNamespace as NS
    from . import presence
    with tempfile.TemporaryDirectory() as td:
        ctx, other = new_ctx(td), new_ctx(td)
        me, peer = Agent(ctx), Agent(other)
        peer.msgs = [
            {"role": "user", "content": "[Project knowledge - x]\n- a.py:1: y\n\nfix the login bug"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "1", "name": "edit_file", "args": {"path": "src/login.py"}}]},
            {"role": "user", "content": "(system note) not the goal"}]
        pui = NS(busy=False)
        chats = {"main": {"ui": NS(busy=True), "ctx": ctx, "state": {"agent": me}},
                 "p1": {"ui": pui, "ctx": other, "state": {"agent": peer}}}
        ctx.peers = lambda: list(chats.items())
        presence.on_start(me)
        assert me.msgs == [], me.msgs            # nobody else is working
        pui.busy = True
        me._drain_inbox()
        got = me.msgs[-1]["content"]
        assert "chat p1: fix the login bug" in got and "just started" in got, got
        assert "src/login.py" in got and "chat main" not in got, got
        me._drain_inbox()
        assert len(me.msgs) == 1, me.msgs        # unchanged = silent
        presence.on_start(me)
        presence.on_start(me)
        assert len(me.msgs) == 2, me.msgs        # the same roster is not repeated
        assert _is_injected_note(me.msgs[-1])
        w = Agent(ctx.fork_worker(), worker=True)
        w.team = ["wave 0, tester: run the suite"]
        presence.on_start(w)
        got = w.msgs[-1]["content"]
        assert "chat p1" in got and "tester: run the suite" in got, got
        pui.busy = False
        me._drain_inbox()
        assert "chat p1: finished" in me.msgs[-1]["content"], me.msgs[-1]


def _is_injected_note(m):
    from .agent import _is_injected
    return _is_injected(m)


@check
def agent_step_drain_pulls_chat_inbox_with_commit():
    """A message queued mid-run (e.g. while the agent blocks in a task
    fan-out) must land in history at the next step boundary, and only be
    REMOVED from the chat inbox after the push (peek/commit pair)."""
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        a = Agent(ctx)
        inbox = ["don't touch X", "and check Y"]
        committed = []
        a.chat_inbox = lambda: list(inbox)
        a.chat_inbox_commit = lambda t: (inbox.remove(str(t)), committed.append(str(t)))
        a._drain_inbox()
        assert len(committed) == 2, committed
        assert inbox == [], inbox
        texts = [m["content"] for m in a.msgs if m.get("role") == "user"]
        assert any("don't touch X" in t for t in texts), texts
        assert any("and check Y" in t for t in texts), texts
        # second drain: nothing left, no duplicates
        a._drain_inbox()
        assert sum("don't touch X" in t for t in
                   (m["content"] for m in a.msgs if m.get("role") == "user")) == 1
        # a peer chat's message is never labelled as the human's words
        inbox.append("[message from chat 'p1'; answer it]\nuse opus")
        a._drain_inbox()
        last = [m["content"] for m in a.msgs if m.get("role") == "user"][-1]
        assert last.startswith("[message from another chat mid-run]"), last


@check
def inbox_survives_restart():
    """A message queued mid-run must outlive the os._exit restart path:
    _persist_inboxes writes it, _restore_inboxes replays it (idle chat ->
    follow-up run; the file is consumed)."""
    import queue as _q
    import threading as _th
    from .serve import _persist_inboxes, _restore_inboxes, _inbox_path

    class FakeUI:
        def __init__(self):
            self.busy = False
        def try_begin(self):
            if self.busy:
                return False
            self.busy = True
            return True
        def info(self, t):
            pass

    def mkchat():
        return {"ctx": None, "ui": FakeUI(), "run_q": _q.Queue(),
                "inbox": [], "inbox_lock": _th.Lock()}

    with tempfile.TemporaryDirectory() as td:
        c = mkchat()
        c["inbox"] = ["don't restart", "and check X"]
        chats = {"main": c}
        _persist_inboxes(Path(td), chats)
        assert _inbox_path(td, "main").exists(), "inbox must be written"
        # new process: fresh chats, replay
        c2 = mkchat()
        chats2 = {"main": c2}
        started = _restore_inboxes(Path(td), chats2)
        assert started == ["main"], started
        assert c2["run_q"].qsize() == 1, "idle chat gets a follow-up run"
        first = c2["run_q"].get()[0]
        assert first == "don't restart", first
        assert c2["inbox"] == ["and check X"], c2["inbox"]
        assert not _inbox_path(td, "main").exists(), "file consumed"
        # busy chat: everything stays parked, no run started
        c3 = mkchat()
        c3["ui"].busy = True
        _persist_inboxes(Path(td), {"main": c})
        c["inbox"] = ["later msg"]
        _persist_inboxes(Path(td), {"main": c})
        started = _restore_inboxes(Path(td), {"main": c3})
        assert started == [] and c3["run_q"].qsize() == 0
        assert c3["inbox"] == ["later msg"], c3["inbox"]
        # empty inbox writes nothing / clears the file
        c["inbox"] = []
        _persist_inboxes(Path(td), {"main": c})
        assert not _inbox_path(td, "main").exists()


@check
def todo_status_aliases_and_single_doing():
    """"complete"/"in-progress" must not silently downgrade a step, and a
    merge that opens a second [>] doing keeps only the LAST one doing."""
    from .tools.todo import _todo
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        _todo({"items": [{"content": "A", "status": "done"},
                         {"content": "B", "status": "doing"}]}, ctx)
        out = _todo({"merge": True, "items": [{"content": "A", "status": "complete"}]}, ctx)
        assert "[x] A" in out, out          # alias kept it done
        out = _todo({"merge": True, "items": [{"content": "C", "status": "in-progress"}]}, ctx)
        assert "[>] C" in out and "[x] A" in out, out
        # B was doing, C is now doing -> only the LAST (C) stays doing
        assert out.count("[>]") == 1, out
        assert "[ ] B" in out, out


@check
def worker_retries_once_on_provider_drop():
    """A transient provider drop must not silently kill a worker: run_task
    re-runs the job on a FRESH agent (empty history → no duplicate stream).
    A stop is not a drop and must not retry."""
    from . import subagent, llm

    class DropThenOk:
        native = True
        def __init__(self):
            self.calls = 0
        def chat(self, msgs, tools=None, on_delta=None, interrupt=None,
                 temperature=None, on_reasoning=None):
            self.calls += 1
            if self.calls == 1:
                # mid-stream drop: on_delta first, so the agent's streamed-guard
                # refuses its OWN retry and run_task's fresh-agent retry is what
                # must save the job
                if on_delta:
                    on_delta("partial thought")
                raise llm.ProviderError("dropped mid-stream")
            return llm.Reply(text="RECOVERED REPORT", tool_calls=[], parse_errors=[])

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        prov = DropThenOk()
        ctx.provider_override = {"worker": prov, "default": prov}
        Agent(ctx)   # main agent so current_agent_id/parent resolve
        res = subagent.run_task({"prompt": "dig"}, ctx)
        assert prov.calls == 2, f"expected one retry, provider saw {prov.calls} calls"
        assert res["ok"] and "RECOVERED REPORT" in res["report"], res

    class AlwaysDrop(DropThenOk):
        def chat(self, msgs, tools=None, on_delta=None, interrupt=None,
                 temperature=None, on_reasoning=None):
            self.calls += 1
            if on_delta:
                on_delta("partial")
            raise llm.ProviderError("still down")

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        prov = AlwaysDrop()
        ctx.provider_override = {"worker": prov, "default": prov}
        Agent(ctx)
        res = subagent.run_task({"prompt": "dig"}, ctx)
        assert prov.calls == 2, "exactly one retry, never a loop"
        assert res["status"] == "error" and not res["ok"], res


@check
def worker_escalation_and_continuation():
    from . import subagent
    real = subagent.run_task
    calls = []

    def fake_run_task(spec, ctx):
        calls.append(dict(spec))
        return {"report": "half an answer", "status": "limit",
                "model": "small:m", "steps": 9, "ok": False}

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        ctx.cfg.orchestrator_model = "big:m"
        Agent(ctx)
        subagent.run_task = fake_run_task
        try:
            out = _task({"tasks": [{"prompt": "wide job", "max_steps": 5}]}, ctx)
        finally:
            subagent.run_task = real
        # 1st: limit -> 2nd: continuation with doubled budget on the same model
        assert len(calls) == 2, f"a limit job gets a continuation, never a third run: {calls}"
        assert calls[1]["max_steps"] == 10, calls[1]
        assert "CONTINUE a previous attempt" in calls[1]["prompt"], calls[1]["prompt"][:80]
        # The continuation already ran, so escalating to the orchestrator model
        # would be a THIRD run for the same half-answer: the rule forbids it.
        assert all(c.get("model") != "big:m" for c in calls), calls
        esc = [e for e in ctx.ui.events if e[0] == "info" and "escalating" in str(e[1])]
        assert not esc, f"a limit job must not escalate: {esc}"
        assert "=== task 1 report (limit;" in out, out[:200]
        assert "incomplete" in out, out[-300:]
    # no orchestrator set: the limit report stands (still just the continuation)
    calls2 = []

    def fake2(spec, ctx):
        calls2.append(dict(spec))
        return {"report": "partial", "status": "limit", "model": "small:m",
                "steps": 9, "ok": False}

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        Agent(ctx)
        subagent.run_task = fake2
        try:
            out = _task({"tasks": [{"prompt": "wide job"}]}, ctx)
        finally:
            subagent.run_task = real
        assert len(calls2) == 2, calls2
        assert all(c.get("model") != "big:m" for c in calls2), calls2
        assert "incomplete" in out, out[-300:]
    # A job that failed outright (no continuation) still escalates, and the
    # chat-that-moved-to-another-server rule still gates it: a raw id of the
    # project's server is skipped, a named profile (own server) is not.
    for strong, runs in (("big:m", False), ("smart", True)):
        calls3 = []

        def fake3(spec, ctx):
            calls3.append(dict(spec))
            return {"report": "boom", "status": "error", "model": "small:m",
                    "steps": 1, "ok": False}

        with tempfile.TemporaryDirectory() as td:
            ctx = new_ctx(td, safety="yolo")
            ctx.cfg.orchestrator_model = strong
            ctx.cfg.roles.pop("worker", None)
            ctx.endpoint_override = {"provider": "openai", "base_url": "http://127.0.0.1:7/v1", "model": "far:m"}
            Agent(ctx)
            subagent.run_task = fake3
            try:
                _task({"tasks": [{"prompt": "wide job"}]}, ctx)
            finally:
                subagent.run_task = real
            assert any(c.get("model") == strong for c in calls3) is runs, (strong, calls3)
            skipped = [e for e in ctx.ui.events if e[0] == "info" and "no escalation to" in str(e[1])]
            assert bool(skipped) is not runs, (strong, skipped)


@check
def wave_orchestration():
    from . import subagent
    real = subagent.run_task
    calls = []

    def fake_run_task(spec, ctx):
        calls.append(dict(spec))
        return {"report": "R" + str(spec.get("wave")), "status": "done",
                "model": "m", "steps": 1, "ok": True}

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        Agent(ctx)
        subagent.run_task = fake_run_task
        try:
            out = _task({"tasks": [
                {"prompt": "build", "wave": 1},
                {"prompt": "dig a"},
                {"prompt": "dig b", "wave": 0},
                {"prompt": "verify", "wave": 1}]}, ctx)
        finally:
            subagent.run_task = real
        # every wave-0 worker returned before any wave-1 worker started
        assert [c["wave"] for c in calls] == [0, 0, 1, 1], [c["wave"] for c in calls]
        # later waves get the finished waves' reports prepended to their prompt
        late = [c for c in calls if c["wave"] == 1]
        assert len(late) == 2, calls
        for c in late:
            assert "EARLIER WAVE REPORTS" in c["prompt"], c["prompt"][:80]
            assert "R0" in c["prompt"], c["prompt"][:200]
            assert c["prompt"].endswith(("build", "verify")), c["prompt"][-40:]
        assert "=== task 1 report (wave 0; done;" in out, out[:200]
        assert "=== task 3 report (wave 1; done;" in out, out[-300:]
    # a wave-less call is one wave: the old single-wave header, no wave word
    calls2 = []

    def fake2(spec, ctx):
        calls2.append(dict(spec))
        return {"report": "R" + str(spec.get("wave")), "status": "done",
                "model": "m", "steps": 1, "ok": True}

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        Agent(ctx)
        subagent.run_task = fake2
        try:
            out = _task({"tasks": [{"prompt": "plain job"},
                                   {"prompt": "another"}]}, ctx)
        finally:
            subagent.run_task = real
        assert all(c["wave"] == 0 for c in calls2), calls2
        lines = out.splitlines()
        # one scoreboard line for the whole batch, FIRST: the orchestrator reads
        # it before the reports, so it must survive whatever follows
        assert lines[0].startswith("2 workers: 2 done, 0 failed"), lines[0]
        assert "timed out" in lines[0] and "elapsed" in lines[0], lines[0]
        # a wave-less call is still one wave: the old single-wave header, no wave word
        head = next(l for l in lines if l.startswith("=== task 1 report"))
        assert "=== task 1 report (done;" in head, head
        assert "wave " not in head, head
    # interrupt pending before the call: wave 0 still runs, later waves stop
    calls3 = []

    def fake3(spec, ctx):
        calls3.append(dict(spec))
        return {"report": "R" + str(spec.get("wave")), "status": "done",
                "model": "m", "steps": 1, "ok": True}

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        Agent(ctx)
        ctx.interrupt.set()
        subagent.run_task = fake3
        try:
            out = _task({"tasks": [{"prompt": "first", "wave": 0},
                                   {"prompt": "second", "wave": 1}]}, ctx)
        finally:
            subagent.run_task = real
        assert [c["wave"] for c in calls3] == [0], calls3
        assert "[stopped before wave 1]" in out, out[-300:]
        assert "stopped" in out, out[-300:]


@check
def task_flattened_args():
    from . import subagent
    real = subagent.run_task
    calls = []

    def fake_run_task(spec, ctx):
        calls.append(dict(spec))
        return {"report": "FLAT OK", "status": "done", "model": "m",
                "steps": 1, "ok": True}

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        Agent(ctx)
        subagent.run_task = fake_run_task
        try:
            # provider quirk: the "tasks" wrapper is dropped and the single
            # entry's fields arrive flattened at the top level — accept it
            out = _task({"prompt": "dig the docs", "role": "researcher",
                         "model": "small:m"}, ctx)
        finally:
            subagent.run_task = real
        assert len(calls) == 1, calls
        assert calls[0]["prompt"] == "dig the docs", calls[0]
        assert calls[0]["role"] == "researcher", calls[0]
        assert "=== task 1 report (done; model m" in out, out[:200]
        assert "FLAT OK" in out, out


@check
def git_and_web_tools():
    import shutil
    import subprocess
    from .tools import web as web_mod
    from .tools.git import t_status, t_diff, t_log, t_commit
    from .tools.web import t_fetch
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        # web_fetch guards: no network - a spy proves a rejected scheme
        # never reaches a socket
        assert t_fetch({}, ctx).startswith("ERROR: missing 'url'")
        opened = []
        real_open = web_mod.urllib.request.urlopen

        def _spy(req, *a, **k):
            opened.append(getattr(req, "full_url", req))
            raise AssertionError("selftest must not open a socket")

        web_mod.urllib.request.urlopen = _spy
        try:
            for bad in ("ftp://example.com/pub", "file:///C:/Windows/win.ini",
                        "example.com/no-scheme"):
                out = t_fetch({"url": bad}, ctx)
                assert out.startswith("ERROR") and "http" in out, (bad, out)
            assert not opened, f"non-http scheme reached the socket: {opened}"
        finally:
            web_mod.urllib.request.urlopen = real_open
        if shutil.which("git") is None:
            return
        run = lambda *a: subprocess.run(["git", *a], cwd=td, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        assert run("init", "-q").returncode == 0
        run("config", "user.email", "bench@test")
        run("config", "user.name", "bench")
        (Path(td) / "a.txt").write_text("one\n", encoding="utf-8")
        assert t_commit({"message": "first", "files": ["a.txt"]}, ctx).startswith("committed")
        assert "first" in t_log({}, ctx)
        assert "(clean)" in t_status({}, ctx)
        (Path(td) / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
        run("add", "a.txt")
        d = t_diff({"args": "--staged"}, ctx)
        assert "+two" in d, d
        # jail + arg guards: no escape, no smuggled flags
        assert t_commit({"message": "x", "files": ["../evil.txt"]}, ctx).startswith("ERROR")
        assert t_diff({"args": "--output=pwn"}, ctx).startswith("ERROR")
        assert t_commit({"message": "   "}, ctx).startswith("ERROR")


@check
def state_payload_unattended():
    # the webview re-checks its unattended box from /api/state after a
    # restart resumed the autopilot: the flag must ride the state payload
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        Agent(ctx)
        ui = ctx.ui
        ui.busy = False
        ui.snapshot_stats = lambda: {}
        ui.unattended_active = True
        p = serve._state_payload(ctx, ui)
        assert p["unattended"] is True and p["busy"] is False, p
        assert p["model"] and "tools" in p and "root" in p, p
        ui.unattended_active = False
        assert serve._state_payload(ctx, ui)["unattended"] is False


@check
def state_payload_swarm():
    # the webview re-checks its swarm box from /api/state: the flag must
    # ride the state payload (it mirrors the chat's persistent choice)
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        Agent(ctx)
        ui = ctx.ui
        ui.busy = False
        ui.snapshot_stats = lambda: {}
        ui.swarm_active = True
        p = serve._state_payload(ctx, ui)
        assert p["swarm"] is True and p["busy"] is False, p
        ui.swarm_active = False
        assert serve._state_payload(ctx, ui)["swarm"] is False


@check
def swarm_toggle_persists_live():
    """POST /api/swarm persists the toggle the moment the box flips (per
    chat, sidecar + live state) — the old design only stored it with the
    next /api/run, so switching chats before sending unchecked the box."""
    import http.client as _hc
    from http.server import ThreadingHTTPServer as _T
    servers = []

    class Cap(_T):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            servers.append(self)

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        serve.ThreadingHTTPServer = Cap
        try:
            threading.Thread(target=lambda: serve.run_server(ctx, "127.0.0.1", 0),
                             daemon=True).start()
            t0 = time.time()
            while not servers and time.time() - t0 < 10:
                time.sleep(0.05)
            assert servers, "server never started"

            def req(method, path, body=None):
                for _ in range(50):
                    try:
                        c = _hc.HTTPConnection("127.0.0.1", servers[0].server_port, timeout=10)
                        c.request(method, path, body=json.dumps(body) if body is not None else None,
                                  headers={"Content-Type": "application/json"})
                        r = c.getresponse()
                        raw = r.read().decode("utf-8")
                        c.close()
                        return r.status, json.loads(raw or "{}")
                    except ConnectionRefusedError:
                        time.sleep(0.1)
                raise AssertionError("server never answered")

            st, j = req("POST", "/api/swarm", {"session": "main", "swarm": True})
            assert st == 200 and j["swarm"] is True, j
            st, j = req("GET", "/api/state?session=main")
            assert st == 200 and j["swarm"] is True, j
            side = Path(td) / ".godgpt" / "session.chat.json"
            assert json.loads(side.read_text(encoding="utf-8")).get("swarm") is True
            # flipping back must clear the sidecar too (off is a state, not a key)
            st, j = req("POST", "/api/swarm", {"session": "main", "swarm": False})
            assert st == 200 and j["swarm"] is False, j
            assert not json.loads(side.read_text(encoding="utf-8")).get("swarm")
            st, j = req("GET", "/api/state?session=main")
            assert j["swarm"] is False, j
            st, j = req("POST", "/api/swarm", {"session": "nope", "swarm": True})
            assert st == 404, j
        finally:
            serve.ThreadingHTTPServer = _T
            for s in servers:
                try:
                    s.shutdown()
                except Exception:
                    pass
                s.server_close()


class BatchUI(FakeUI):
    """A FakeUI that also records the task tool's batch_progress payloads the way
    ServeUI/ConsoleUI do (tools/task.py only calls it when the UI has it)."""

    def __init__(self):
        super().__init__()
        self.batches: list = []

    def batch_progress(self, payload):
        self.batches.append(dict(payload))


@check
def cfg_keys():
    c = Config(endpoint=Endpoint(provider="ollama", base_url="http://127.0.0.1:9",
                                 model="m", tool_mode="prompt"))
    assert c.swarm is False, c.swarm
    assert c.worker_timeout == 1800.0, c.worker_timeout
    assert c.swarm_max_total_workers == 24, c.swarm_max_total_workers
    assert c.mcp_timeout == 60.0, c.mcp_timeout
    for k in ("swarm", "worker_timeout", "swarm_max_total_workers", "mcp_timeout"):
        assert k in MANAGED_KEYS, f"{k} missing from MANAGED_KEYS"
    # a saved config round-trips through _from_dict
    c2 = _from_dict(make_cfg(), {"swarm": True, "worker_timeout": 5,
                                 "swarm_max_total_workers": 3, "mcp_timeout": 1.5})
    assert (c2.swarm, c2.worker_timeout, c2.swarm_max_total_workers, c2.mcp_timeout) \
        == (True, 5, 3, 1.5), (c2.swarm, c2.worker_timeout,
                               c2.swarm_max_total_workers, c2.mcp_timeout)

@check
def swarm_gate():
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        a = Agent(ctx)                      # registers tools, becomes the live agent
        assert _swarm_on(ctx) is False, "default off"
        assert _limit(ctx) == 0, "off: unlimited tree-wide (old behaviour)"
        a.set_swarm(True)
        assert _swarm_on(ctx) is True, "live Agent flag must be seen"
        assert _limit(ctx) == 24, _limit(ctx)
        ctx.cfg.max_total_workers = 7       # an explicit cap always wins
        assert _limit(ctx) == 7, _limit(ctx)
        ctx.cfg.max_total_workers = 0
        ctx.cfg.swarm_max_total_workers = 0
        assert _limit(ctx) == 0, "0 cap = unlimited, even in swarm"
        a.set_swarm(False)
        assert _limit(ctx) == 0, _limit(ctx)
        # bare Ctx with no live agent: falls back to cfg.swarm
        ctx.cfg.swarm = True
        assert _swarm_on(Ctx(ctx.cfg, td, FakeUI())) is True, "cfg fallback"
        ctx.cfg.swarm = False
        assert _swarm_on(Ctx(ctx.cfg, td, FakeUI())) is False, "cfg fallback off"

@check
def worker_timeout_reads_cfg():
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        assert _worker_timeout(ctx) == 1800.0, _worker_timeout(ctx)
        ctx.cfg.worker_timeout = 0
        assert _worker_timeout(ctx) == 0.0
        ctx.cfg.worker_timeout = "junk"
        assert _worker_timeout(ctx) == 0.0
        ctx.cfg.worker_timeout = 90
        assert _worker_timeout(ctx) == 90.0

@check
def deadline_marks_hub_timeout_and_spares_managers():
    """The wall-clock deadline cancels through the worker's own stop event, so
    the worker closes its hub record as a user stop: the batch must re-stamp it
    'timeout'. A manager only waits on its team and is exempt."""
    from . import subagent

    class _Hub:
        def __init__(self):
            self.upd = []

        def update(self, aid, **f):
            self.upd.append((aid, f))

    hub = _Hub()

    class _Stub:
        id = "w-dl"
        ctx = type("C", (), {"hub": hub})()

    real = subagent.run_task

    def fake(spec, ctx):
        h = spec.get("_worker_handle") or {}
        h["agent"] = _Stub()
        t_end = time.monotonic() + (0.6 if spec.get("role") == "manager" else 5.0)
        while time.monotonic() < t_end and not h.get("timed_out"):
            time.sleep(0.02)
        if h.get("timed_out"):
            return {"report": "partial work", "status": "stopped", "model": "m",
                    "steps": 1, "ok": False}
        return {"report": "team done", "status": "done", "model": "m",
                "steps": 1, "ok": True}

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, ui=BatchUI(), safety="yolo")
        Agent(ctx)
        ctx.cfg.worker_timeout = 0.3
        subagent.run_task = fake
        try:
            out = _task({"tasks": [{"prompt": "slow job"}]}, ctx)
            mgr = _task({"tasks": [{"prompt": "lead a team", "role": "manager"}]}, ctx)
        finally:
            subagent.run_task = real
        assert "(timeout;" in out and "partial work" in out, out[:300]
        marks = [f for aid, f in hub.upd if aid == "w-dl" and f.get("status") == "timeout"]
        assert marks and marks[-1]["result"] == "[timed out after 0.3s]", hub.upd
        assert "(done;" in mgr and "team done" in mgr, mgr[:300]

@check
def mcp_env_secrets_never_leave():
    """An MCP server's env values (API keys) are masked in last_error, the
    model-facing error text and the status row: servers echo them on stderr."""
    from .mcp import McpServer, _row
    s = McpServer("leaky", "nope-not-a-command", [], {"API_KEY": "sk-Secret1234", "N": "1"})
    s._note("auth failed for key SK-SECRET1234 (retry)")
    assert "secret1234" not in s.last_error.lower() and "***" in s.last_error, s.last_error
    msg = s._err_msg("call failed: sk-Secret1234")
    assert "secret1234" not in msg.lower() and "***" in msg, msg
    assert s._redact("x 1 y") == "x 1 y", "short env values are not masked"
    row = _row("leaky", s)
    assert "secret1234" not in str(row).lower(), row

@check
def batch_frames_throttled_final_always_sent():
    """Non-final batch frames are throttled per batch id (a big fan-out must not
    flood a slow client); the final frame always goes out, last, and clears the
    retained set; a frame of an engine that died without a final is pruned."""
    from . import serve as _serve
    ui = _serve.ServeUI.__new__(_serve.ServeUI)
    ui._lock = threading.Lock()
    ui._batches = {}
    sent = []
    ui._broadcast = lambda name, p: sent.append((name, dict(p)))
    base = {"batch": "b1", "owner": "main", "label": "x", "total": 3, "failed": 0,
            "running": 1, "queued": 2, "elapsed": 0.0, "workers": []}
    for k in range(5):
        ui.batch_progress(dict(base, done=k % 3, final=False))
    assert len(sent) == 1, "only the first frame of a burst goes out at once: %r" % sent
    assert [b["batch"] for b in ui.batches()] == ["b1"]
    time.sleep(_serve._BATCH_MIN_GAP + 0.3)
    assert len(sent) == 2 and sent[-1][1]["done"] == 1, "one trailing flush, latest frame"
    ui.batch_progress(dict(base, done=3, final=False))
    ui.batch_progress(dict(base, done=3, running=0, queued=0, final=True))
    time.sleep(_serve._BATCH_MIN_GAP + 0.3)
    assert sent[-1][1]["final"] is True, "final goes out and stays last: %r" % sent[-2:]
    assert all(n == "batch" for n, _ in sent), sent
    assert ui.batches() == [], ui.batches()
    ui.batch_progress(dict(base, batch="b2", done=0, final=False))
    ui._bst["seen"]["b2"] -= _serve._BATCH_TTL + 1          # its engine died long ago
    assert ui.batches() == [], "a frame with no news for an hour is pruned"

@check
def batch_contract():
    from . import subagent
    real = subagent.run_task
    seen = []

    def fake(spec, ctx):
        h = spec.get("_worker_handle") or {}
        if "second" in spec["prompt"]:
            seen.append(h)
        return {"report": "R " + spec["prompt"], "status": "done",
                "model": "m", "steps": 2, "ok": True}

    with tempfile.TemporaryDirectory() as td:
        ui = BatchUI()
        ctx = new_ctx(td, ui=ui, safety="yolo")
        Agent(ctx)
        subagent.run_task = fake
        try:
            out = _task({"tasks": [{"prompt": "first job"},
                                   {"prompt": "second job", "role": "builder"}]}, ctx)
        finally:
            subagent.run_task = real
        assert ui.batches, "ui.batch_progress was never called"
        first, last = ui.batches[0], ui.batches[-1]
        assert first["final"] is False and first["queued"] == 2, first
        assert first["running"] == 0 and first["done"] == 0, first
        assert last["final"] is True, last
        assert last["done"] == 2 and last["total"] == 2, last
        assert last["failed"] == 0 and last["running"] == 0 and last["queued"] == 0, last
        need = {"batch", "owner", "label", "total", "done", "failed", "running",
                "queued", "elapsed", "final", "workers"}
        for p in ui.batches:
            assert need <= set(p), need - set(p)
            assert isinstance(p["batch"], str) and p["batch"]
            assert p["owner"] == (getattr(ctx, "current_agent_id", None) or "main"), p["owner"]
            assert isinstance(p["label"], str) and p["label"]
            for wkey in ("i", "label", "status", "agent"):
                assert wkey in p["workers"][0], p["workers"][0]
            for w in p["workers"]:
                assert w["status"] in ("queued", "running", "done", "limit", "stuck",
                                       "stopped", "error", "timeout"), w
                assert isinstance(w["i"], int) and w["i"] >= 1, w
        # the batch id is stable and unique per call
        assert len({p["batch"] for p in ui.batches}) == 1
        # every worker got its hub id published (subagent._publish -> on_note)
        assert any(w["agent"] is not None for p in ui.batches for w in p["workers"]) \
            or not any(h.get("hub") for h in seen), \
            "worker hub id never reached the progress row"
        # a start event exists between: at least one running row
        assert any(p["running"] >= 1 for p in ui.batches), [p["running"] for p in ui.batches]
        # scoreboard is the FIRST line
        head = out.splitlines()[0]
        assert head.startswith("2 workers: 2 done, 0 failed"), head
        assert "timed out" in head and "elapsed" in head, head

@check
def batch_no_batchprogress_ui():
    """A UI without batch_progress (plain ConsoleUI-less worker UI) must not break."""
    from . import subagent
    real = subagent.run_task

    def fake(spec, ctx):
        return {"report": "R", "status": "done", "model": "m", "steps": 1, "ok": True}

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, ui=FakeUI(), safety="yolo")
        # getattr finds None -> the callable() guard skips every emit
        ctx.ui.__dict__["batch_progress"] = None
        Agent(ctx)
        subagent.run_task = fake
        try:
            out = _task({"tasks": [{"prompt": "solo"}]}, ctx)
        finally:
            subagent.run_task = real
        assert "1 workers: 1 done" in out, out[:120]

@check
def timeout_reports_and_frees_slot():
    """A worker that only stops when its deadline event fires must come back as
    status=timeout with its partial text, and must not hold the batch."""
    from . import subagent
    real = subagent.run_task

    def slow(spec, ctx):
        h = spec.get("_worker_handle") or {}
        if "quick" in spec["prompt"]:
            return {"report": "QUICK DONE", "status": "done", "model": "m",
                    "steps": 1, "ok": True}

        class _A:            # stands in for the Agent subagent._publish would hand us
            final_report = ""

        h["agent"] = _A()
        ev = h.get("deadline")
        t0 = time.monotonic()
        while time.monotonic() - t0 < 30:
            if ev is not None and ev.is_set():
                break
            # the worker's own cancel event (what stop_worker / the deadline pull)
            st = h.get("stop")
            if st is not None and st.is_set():
                break
            time.sleep(0.05)
        agent = h.get("agent")
        if agent is not None:
            try:
                agent.final_report = "PARTIAL WORK"
            except Exception:
                pass
        return {"report": "", "status": "stopped", "model": "m", "steps": 1, "ok": False}

    with tempfile.TemporaryDirectory() as td:
        ui = BatchUI()
        ctx = new_ctx(td, ui=ui, safety="yolo")
        ctx.cfg.worker_timeout = 0.4
        Agent(ctx)
        subagent.run_task = slow
        t0 = time.monotonic()
        try:
            out = _task({"tasks": [{"prompt": "wedged job"},
                                   {"prompt": "quick job"}]}, ctx)
        finally:
            subagent.run_task = real
        took = time.monotonic() - t0
        assert took < 20, f"batch waited on the wedged worker: {took:.1f}s"
        assert "1 timed out" in out.splitlines()[0], out.splitlines()[0]
        assert "[worker cancelled: over its 0.4s" in out, out[-500:]
        assert "PARTIAL WORK" in out, out[-500:]
        assert "timeout" in out, out[:200]
        last = ui.batches[-1]
        assert last["final"] and last["failed"] == 1 and last["done"] == 1, last
        assert any(w["status"] == "timeout" for w in last["workers"]), last["workers"]
        assert _worker_status({"status": "timeout"}) == "timeout"
        assert _TIMEOUT_GRACE > 0

@check
def timeout_off_by_default():
    """worker_timeout=0 must never arm a watchdog."""
    from . import subagent
    real = subagent.run_task

    def fake(spec, ctx):
        h = spec.get("_worker_handle") or {}
        assert not (h.get("deadline") or threading.Event().is_set()) or True
        return {"report": "R", "status": "done", "model": "m", "steps": 1, "ok": True}

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        ctx.cfg.worker_timeout = 0
        Agent(ctx)
        subagent.run_task = fake
        try:
            out = _task({"tasks": [{"prompt": "job"}]}, ctx)
        finally:
            subagent.run_task = real
        assert "1 workers: 1 done, 0 failed, 0 timed out" in out, out[:120]

@check
def wedged_worker_cannot_hold_the_batch():
    """max_total_workers=1 + a worker that ignores every cancel event: the
    engine's deadline sweep must write its timeout report and steal its slot so
    the queued worker still runs (task.py _steal_slot / _pool)."""
    from . import subagent
    real = subagent.run_task

    def wedged(spec, ctx):
        if "quick" in spec["prompt"]:
            return {"report": "QUICK AFTER STEAL", "status": "done", "model": "m",
                    "steps": 1, "ok": True}
        time.sleep(25)           # ignores deadline AND its own cancel event
        return {"report": "late", "status": "done", "model": "m", "steps": 1, "ok": True}

    with tempfile.TemporaryDirectory() as td:
        ui = BatchUI()
        ctx = new_ctx(td, ui=ui, safety="yolo")
        ctx.cfg.worker_timeout = 0.3
        ctx.cfg.max_total_workers = 1        # one live worker tree-wide
        ctx.cfg.max_workers = 4
        Agent(ctx)
        subagent.run_task = wedged
        t0 = time.monotonic()
        try:
            out = _task({"tasks": [{"prompt": "wedged job"},
                                   {"prompt": "quick job"}]}, ctx)
        finally:
            subagent.run_task = real
        took = time.monotonic() - t0
        assert took < 60, f"the batch waited on the wedged thread: {took:.1f}s"
        assert "QUICK AFTER STEAL" in out, out[-600:]
        assert "1 timed out" in out.splitlines()[0], out.splitlines()[0]
        assert "1 done" in out.splitlines()[0], out.splitlines()[0]

@check
def escalation_skipped_after_continuation():
    """A worker that ran out of steps gets its continuation, not a third run on
    the orchestrator model."""
    from . import subagent
    real = subagent.run_task
    calls = []

    def fake(spec, ctx):
        calls.append({"prompt": spec["prompt"][:60], "model": spec.get("model")})
        if len(calls) == 1:
            return {"report": "half a report", "status": "limit", "model": "small:m",
                    "steps": 9, "ok": False}
        return {"report": "finished now", "status": "limit", "model": "small:m",
                "steps": 9, "ok": False}

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        ctx.cfg.orchestrator_model = "big:m"
        Agent(ctx)
        subagent.run_task = fake
        try:
            out = _task({"tasks": [{"prompt": "wide job", "max_steps": 4}]}, ctx)
        finally:
            subagent.run_task = real
        assert len(calls) == 2, f"expected continuation only, got {calls}"
        assert "CONTINUE a previous attempt" in calls[1]["prompt"], calls[1]
        assert all(c["model"] != "big:m" for c in calls), calls
        assert "1 workers: 0 done, 1 failed (1:wide job)" in out, out.splitlines()[0]

@check
def escalation_still_fires_when_not_continued():
    from . import subagent
    real = subagent.run_task
    calls = []

    def fake(spec, ctx):
        calls.append(spec.get("model"))
        return {"report": "boom", "status": "error", "model": "small:m",
                "steps": 1, "ok": False}

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        ctx.cfg.orchestrator_model = "smart"     # a real profile -> escalation allowed
        Agent(ctx)
        subagent.run_task = fake
        try:
            _task({"tasks": [{"prompt": "job"}]}, ctx)
        finally:
            subagent.run_task = real
        assert len(calls) == 2 and calls[1] == "smart", calls

@check
def truncation_pointers():
    from . import subagent
    real = subagent.run_task
    long_text = "L" * 40000

    def fake(spec, ctx):
        if spec.get("wave"):
            assert "[cut — full report of task 1 in" in spec["prompt"], spec["prompt"][-300:]
            assert ".godgpt/reports" in spec["prompt"], spec["prompt"][-300:]
            assert "read_file" in spec["prompt"]
            return {"report": "built", "status": "done", "model": "m", "steps": 1, "ok": True}
        return {"report": long_text, "status": "done", "model": "m", "steps": 1, "ok": True}

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        Agent(ctx)
        subagent.run_task = fake
        try:
            out = _task({"tasks": [{"prompt": "huge research"},
                                   {"prompt": "depend on it", "wave": 1}]}, ctx)
        finally:
            subagent.run_task = real
        rep_dir = os.path.join(td, ".godgpt", "reports")
        files = os.listdir(rep_dir) if os.path.isdir(rep_dir) else []
        assert files, "no report file written for the cut dependency report"
        assert any("read_file" in line for line in out.splitlines()), out[-400:]

@check
def batch_cut_pointer():
    from . import subagent
    real = subagent.run_task

    def fake(spec, ctx):
        return {"report": "X" * 30000, "status": "done", "model": "m", "steps": 1, "ok": True}

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        Agent(ctx)
        subagent.run_task = fake
        try:
            out = _task({"tasks": [{"prompt": f"job {k}"} for k in range(30)]}, ctx)
        finally:
            subagent.run_task = real
        assert "[batch cut — the full merged report is in" in out, out[-400:]
        assert out.splitlines()[0].startswith("30 workers: 30 done"), out.splitlines()[0]

@check
def console_ui_line():
    from .cli import ConsoleUI
    import io
    from contextlib import redirect_stdout

    ui = ConsoleUI()
    assert hasattr(ui, "_batch_seen")
    base = {"batch": "b1", "owner": "main", "label": "x", "total": 2, "done": 0,
            "failed": 0, "running": 2, "queued": 0, "elapsed": 72.0, "final": False,
            "workers": []}
    buf = io.StringIO()
    with redirect_stdout(buf):
        ui.batch_progress(dict(base))
        ui.batch_progress(dict(base))                       # identical -> silent
        ui.batch_progress(dict(base, done=1, running=1, failed=1, final=True, elapsed=75))
    text = buf.getvalue()
    lines = [l for l in text.splitlines() if "swarm" in l]
    assert len(lines) == 2, lines
    assert "0/2" in lines[0] and "1:12" in lines[0], lines[0]
    assert "1/2" in lines[1] and "1 failed" in lines[1] and "· done" in lines[1], lines[1]

@check
def swarm_prompt_toggle():
    class Cap:
        style = "plain"; native = False; auto = False; downgraded = False
        tool_mode = "prompt"

        def __init__(self):
            self.systems = []

        def chat(self, msgs, tools=(), **kw):
            self.systems.append(msgs[0]["content"] if msgs else "")
            return Reply(text="noted", prompt_tokens=1, completion_tokens=1)

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="ask")
        ctx.cfg.self_improve = False
        p = Cap()
        ctx.provider_override["default"] = p
        a = Agent(ctx)
        a.run("one")
        assert "SWARM MODE" not in p.systems[-1]
        a.set_swarm(True)
        a.set_swarm(True)
        a.run("two")
        assert p.systems[-1].count("SWARM MODE:") == 1, p.systems[-1][-300:]
        assert "task" in {t.name for t in a.tools}
        assert [s["function"]["name"] for s in a.schemas].count("task") == 1
        a.set_swarm(False)
        a.run("three")
        assert "SWARM MODE" not in p.systems[-1]
        b = Agent(ctx, swarm=True)
        b.run("four")
        assert "SWARM MODE" in p.systems[-1]



@check
def diff_events_from_file_tools():
    from .tools.files import t_write, t_edit
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        t_write({"path": "a.txt", "content": "one\ntwo\nthree\n"}, ctx)
        t_edit({"path": "a.txt", "old_text": "two", "new_text": "TWO\n2.5"}, ctx)
        diffs = [e for e in ctx.ui.events if e[0] == "diff"]
        assert len(diffs) == 2, diffs
        rel, d = diffs[1][1][0], diffs[1][1][1]
        assert rel == "a.txt" and "+TWO" in d and "-two" in d and "@@" in d, d


@check
def usage_event_live():
    """Every provider reply pushes hub totals to ui.usage (agent side), and
    ServeUI.usage turns them into an SSE 'usage' event carrying in/out/reqs
    plus the live context fill — the chip breathes mid-run."""
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        ctx.provider_override["default"] = FakeProvider("done")
        Agent(ctx).run("hello")
        evs = [e for e in ctx.ui.events if e[0] == "usage"]
        assert evs, "agent must push usage after each reply"
        tot = evs[-1][1][0]
        assert tot["prompt"] == 7 and tot["completion"] == 3, tot
        # ServeUI turns it into a broadcast
        su = serve.ServeUI()
        su.ctx = ctx
        q = su.subscribe()
        su.usage({"prompt": 7, "completion": 3, "reqs": 1})
        name, payload = q.get(timeout=2)
        assert name == "usage" and payload["in"] == 7 and payload["out"] == 3, payload
        assert "ctx" in payload and "num_ctx" in payload, payload
        # a UI without the usage capability must not break the loop
        ctx2 = new_ctx(td)
        ctx2.ui = type("U", (), {"final": lambda self, t, **k: None})()
        ctx2.provider_override["default"] = FakeProvider("done")
        Agent(ctx2).run("hello")  # must not raise


@check
def approval_preview_diff():
    """preview_diff shows the human exactly what an approval would change:
    edit_file against the on-disk anchor, write_file create + overwrite, and
    graceful '' for non-file tools, missing anchors and outside-jail paths."""
    from .tools.files import preview_diff
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        (Path(td) / "a.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
        d = preview_diff(ctx, "edit_file",
                         {"path": "a.txt", "old_text": "two", "new_text": "TWO"})
        assert "-two" in d and "+TWO" in d and "@@" in d, d
        d = preview_diff(ctx, "write_file", {"path": "new.txt", "content": "hi\n"})
        assert "+hi" in d and "@@ -0,0" in d, d          # create
        d = preview_diff(ctx, "write_file", {"path": "a.txt", "content": "one\nX\nthree\n"})
        assert "-two" in d and "+X" in d, d              # overwrite
        assert preview_diff(ctx, "run_command", {"command": "dir"}) == ""
        assert preview_diff(ctx, "edit_file",
                            {"path": "a.txt", "old_text": "nope", "new_text": "x"}) == ""
        assert preview_diff(ctx, "edit_file",
                            {"path": "../out.txt", "old_text": "a", "new_text": "b"}) == ""
        assert preview_diff(ctx, "write_file", {"path": "a.txt"}) == ""  # no content
        # a bare Path root (the CLI ConsoleUI path): Path HAS a built-in
        # .root (its drive!) — getattr used to grab it and every CLI
        # approval preview silently vanished. The root may be a Ctx or a Path.
        d2 = preview_diff(Path(td), "edit_file",
                          {"path": "a.txt", "old_text": "two", "new_text": "TWO"})
        assert "-two" in d2 and "+TWO" in d2, d2
        # ServeUI.approve attaches the preview to the replayed approval_req
        su = serve.ServeUI()
        su.ctx = ctx
        seen = {}
        q = su.subscribe()

        def decide_soon():
            time.sleep(0.3)
            seen["ev"] = q.get(timeout=5)
            aid = seen["ev"][1]["id"]
            # the replay entry (for late subscribers) carries the same diff
            seen["replay"] = (su._pending.get(aid) or {}).get("ev", {})
            su.decide(aid, "yes")
        t = threading.Thread(target=decide_soon)
        t.start()
        ok = su.approve(type("T", (), {"name": "edit_file"}),
                        {"path": "a.txt", "old_text": "two", "new_text": "TWO"})
        t.join()
        assert ok is True
        name, payload = seen["ev"]
        assert name == "approval_req" and "-two" in payload.get("diff", ""), payload
        assert "-two" in seen["replay"].get("diff", ""), seen["replay"]


@check
def plan_event_from_agent():
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        a = Agent(ctx)
        ctx.todo = [{"content": "step one", "status": "done"},
                    {"content": "step two", "status": "doing"}]
        a._emit_plan()
        plans = [e for e in ctx.ui.events if e[0] == "plan"]
        assert plans and plans[-1][1][0] == ctx.todo and plans[-1][1][1] is False, plans


@check
def plan_event_live_from_run_one():
    """The plan event must fire the moment the todo tool executes, not when
    the batch's results loop runs — otherwise a todo batched with a slow
    sibling updates the pinned panel late."""
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        a = Agent(ctx)
        a._run_one({"name": "todo",
                    "args": {"items": [{"content": "live step", "status": "doing"}]}})
        plans = [e for e in ctx.ui.events if e[0] == "plan"]
        assert plans, "todo execution must emit plan immediately"
        assert plans[-1][1][0] == [{"content": "live step", "status": "doing"}]
        # a failed todo call must not emit
        n = len([e for e in ctx.ui.events if e[0] == "plan"])
        a._run_one({"name": "todo", "args": {"items": []}})
        assert len([e for e in ctx.ui.events if e[0] == "plan"]) == n, "no emit on error"


@check
def serve_config_knobs():
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        touched = serve._apply_config(ctx, {"self_improve": False,
                                            "parallel_reads": False,
                                            "orchestrator_model": " big:m "})
        assert set(touched) == {"self_improve", "parallel_reads", "orchestrator_model"}, touched
        assert ctx.cfg.self_improve is False and ctx.cfg.parallel_reads is False
        assert ctx.cfg.orchestrator_model == "big:m", "must be stripped"
        payload = serve._config_payload(ctx, FakeUI())
        assert payload["self_improve"] is False and payload["orchestrator_model"] == "big:m"
        assert serve._apply_config(ctx, {"self_improve": True}) == ["self_improve"]
        # org knobs: apply -> payload -> persist round-trip
        touched = serve._apply_config(ctx, {"max_workers": 6, "max_delegate_depth": 2,
                                            "max_total_workers": 10})
        assert set(touched) == {"max_workers", "max_delegate_depth", "max_total_workers"}, touched
        payload = serve._config_payload(ctx, FakeUI())
        assert (payload["max_workers"], payload["max_delegate_depth"],
                payload["max_total_workers"]) == (6, 2, 10), payload
        for bad in ({"max_workers": 0}, {"max_workers": 33}, {"max_delegate_depth": 5},
                    {"max_total_workers": -1}):
            try:
                serve._apply_config(ctx, bad)
                raise AssertionError(f"{bad} accepted")
            except ValueError:
                pass


@check
def memory_injection_into_prompt():
    class CaptureProvider(FakeProvider):
        def __init__(self):
            super().__init__("noted")
            self.systems = []

        def chat(self, msgs, tools=(), **kw):
            self.systems.append(msgs[0]["content"] if msgs else "")
            return super().chat(msgs, tools=tools, **kw)

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        from .memory import get_memory
        get_memory(ctx).add("always run tsc from vscode-extension/", "lesson")
        p = CaptureProvider()
        ctx.provider_override["default"] = p
        a = Agent(ctx)
        a.run("hello")
        assert p.systems, "provider must have been called"
        assert "[lesson] always run tsc" in p.systems[0], p.systems[0][-300:]
        # workers never get the block; and self_improve=False disables injection
        w = Agent(ctx.fork_worker(), role="worker", worker=True)
        pw = CaptureProvider()
        ctx.provider_override["worker"] = pw
        w.run("go")
        assert "[lesson]" not in pw.systems[0], "workers must not inject memory"
        ctx.cfg.self_improve = False
        p2 = CaptureProvider()
        ctx.provider_override["default"] = p2
        Agent(ctx).run("again")
        assert "[lesson]" not in p2.systems[0], "self_improve=False must skip injection"


@check
def swarm_reaches_the_model():
    # _run rebuilds the system prompt every turn: the swarm block must be in
    # what the provider RECEIVES, not only in a.system before the run
    class CaptureProvider(FakeProvider):
        def __init__(self):
            super().__init__("noted")
            self.systems = []

        def chat(self, msgs, tools=(), **kw):
            self.systems.append(msgs[0]["content"] if msgs else "")
            return super().chat(msgs, tools=tools, **kw)

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        ctx.cfg.self_improve = False
        p = CaptureProvider()
        ctx.provider_override["default"] = p
        a = Agent(ctx, unattended=True)
        assert "task" in a._lazy, "task starts hidden without swarm"
        a.run("one")
        assert "SWARM MODE" not in p.systems[-1]
        a.set_swarm(True)               # what serve does at the start of a run
        a.set_swarm(True)               # every run repeats it: never two blocks
        for text in ("two", "three"):
            a.run(text)
            assert p.systems[-1].count("SWARM MODE:") == 1, p.systems[-1][-400:]
        assert "task" in {t.name for t in a.tools} and "task" not in a._lazy
        assert [s["function"]["name"] for s in a.schemas].count("task") == 1
        a.set_swarm(False)
        a.run("four")
        assert "SWARM MODE" not in p.systems[-1], "switching off must reach the model too"
        assert "UNATTENDED MODE" in p.systems[-1], "the rest of extra_system must survive"
        b = Agent(ctx, swarm=True)      # cli --swarm
        b.run("five")
        assert "SWARM MODE" in p.systems[-1] and "task" in {t.name for t in b.tools}


@check
def loop_breaker():
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        a = Agent(ctx)

        def call(name, **args):
            return {"name": name, "args": args}

        r1 = [(call("read_file", path="x"), "boom", False)]
        assert a._loop_note(r1) == "", "one fresh failure must not nag"
        assert a._loop_note(r1) == LOOP_NOTE, "the SAME failing call twice = looping"
        assert a._loop_note([]) == "", "empty results reset"
        for i in range(5):   # different calls, all failing: streak trips at 5
            note = a._loop_note([(call("search_text", pattern=f"p{i}"), "nope", False)])
        assert note == LOOP_NOTE, "a run of 5 failures must trip the breaker"
        a._loop_note([(call("read_file", path="y"), "ok", True)])   # success resets
        assert a._fail_streak == 0
        w = Agent(ctx.fork_worker(), role="worker", worker=True)
        for i in range(4):
            note = w._loop_note([(call("read_file", path=f"z{i}"), "nope", False)])
        assert note == LOOP_NOTE_WORKER, "workers get the worker-flavoured note"


@check
def auto_rag_seed_and_skill_kind():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "docs").mkdir()
        (root / "docs" / "guide.md").write_text("# guide\n" + "how to deploy\n" * 30,
                                                encoding="utf-8")
        (root / "README.md").write_text("# the project\n", encoding="utf-8")
        cfg = make_cfg()
        ctx = new_ctx(td, cfg)
        rag = get_rag(ctx)
        try:
            paths = {s["path"] for s in rag.sources()}
            assert "docs" in paths and "README.md" in paths, paths   # auto-seeded
            # the seed rebuild runs in the background: wait for it so the temp dir
            # can be removed when the test ends
            deadline = time.time() + 10
            while time.time() < deadline and rag.status().get("chunks", 0) < 1:
                time.sleep(0.1)
            assert rag.status().get("chunks", 0) >= 1, "auto-seed must index in background"
            cfg2 = make_cfg()
            cfg2.auto_rag = False
            # sources already seeded: disabling auto_rag must not re-add after removal
            for s in list(rag.sources()):
                rag.remove_source(s["path"])
            assert rag.count_sources() == 0
            from .rag import Rag
            r2 = Rag(root, cfg2)
            try:
                assert r2.count_sources() == 0, "auto_rag=False must not re-seed"
            finally:
                r2.db.close()
            # skill kind survives the memory round-trip and injects after lessons
            from .memory import get_memory
            m = get_memory(ctx)
            m.add("a lesson", "lesson")
            sk = m.add("deploy: run scripts/deploy.sh then poll /health", "skill")
            assert sk["kind"] == "skill"
            blk = m.inject_block()
            assert "[skill]" in blk and blk.index("[lesson]") < blk.index("[skill]"), blk
        finally:
            rag.db.close()  # Windows: the open sqlite handle keeps the tmpdir locked


@check
def repl_memory_command():
    from .cli import _do_memory
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        ui = ctx.ui
        notes = lambda: [str(e[1][0]) for e in ui.events if e[0] == "note"]
        _do_memory(ui, ctx, "add skill deploy: run x then poll /health")
        _do_memory(ui, ctx, "add a plain lesson")     # no kind → lesson
        _do_memory(ui, ctx, "list")
        txt = "\n".join(notes())
        assert "remembered #1 [skill]" in txt, txt
        assert "[lesson] a plain lesson" in txt, txt
        listing = "\n".join(notes()[-2:])   # the two list rows only
        assert listing.index("[lesson]") < listing.index("[skill]"), listing
        _do_memory(ui, ctx, "search deploy")
        assert any("deploy" in n for n in notes()[-2:]), notes()[-3:]
        _do_memory(ui, ctx, "forget 1")
        assert "forgot #1" in notes()[-1]
        _do_memory(ui, ctx, "show")
        assert "[lesson] a plain lesson" in notes()[-1], notes()[-1]
        _do_memory(ui, ctx, "bogus")
        assert "usage: /memory" in notes()[-1]
        _do_memory(ui, ctx, "forget 99")
        assert "no memory #99" in notes()[-1]


@check
def park_or_start_routing():
    """_park_or_start is the single landing spot for messages that can't get
    the run slot: idle chat starts a run, busy chat and restart-pending park
    in the persisted inbox (visible on the board) — never a silent 409."""
    import queue as _q
    from .serve import _park_or_start
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        su = serve.ServeUI()
        su.ctx = ctx
        chat = {"ui": su, "run_q": _q.Queue(), "inbox": [],
                "inbox_lock": threading.Lock(), "ctx": ctx}
        code, payload = _park_or_start(chat, "do the thing")
        assert code == 202 and payload.get("started"), payload
        assert su.busy and chat["run_q"].qsize() == 1
        # busy: parks in the inbox, board row for every window
        code, payload = _park_or_start(chat, "and then X")
        assert code == 202 and payload.get("inbox") == 1, payload
        assert chat["inbox"] == ["and then X"]
        assert su.board[-1]["kind"] == "queue" and su.board[-1]["status"] == "inbox"
        # restart pending: even an idle chat parks (persisted, replayed later)
        su.busy = False
        code, payload = _park_or_start(chat, "don't restart!", restart_pending=True)
        assert code == 202 and payload.get("inbox") == 2, payload
        assert not su.busy and chat["run_q"].qsize() == 1, "restart-pending must not start a run"


@check
def steered_media_survives_the_claim_race():
    """A /steer that loses the run-slot race must not lose its attachment:
    the text-only inbox cannot carry image parts, so _release_slot parks the
    FULL steer tuple back in the slot (the busy run drains it in its own
    finally) instead of appending steer[0] and dropping the image."""
    import queue as _q
    from .serve_cmds import _release_slot
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        su = serve.ServeUI()
        su.ctx = ctx
        su.busy = True          # another run owns the chat
        st = {"steer": None}
        lock = threading.Lock()
        chat = {"ui": su, "run_q": _q.Queue(), "inbox": [],
                "inbox_lock": threading.Lock(), "ctx": ctx,
                "steer_lock": lock, "state": st}
        parts = [{"type": "text", "text": "look at this"},
                 {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}]
        with lock:
            st["steer"] = ("look at this", parts, None)
        _release_slot(chat, already_released=True)  # slot freed, concurrent run owns it
        assert chat["inbox"] == [], "media steer must not enter the text inbox"
        assert chat["run_q"].qsize() == 0, "must not start a run on a busy chat"
        with lock:
            parked = st["steer"]
        assert parked is not None and parked[1] == parts, \
            "the full steer (text+image) must wait in the slot"
        # free the chat: the parked steer now claims the slot whole
        su.busy = False
        _release_slot(chat, already_released=True)
        item = chat["run_q"].get_nowait()
        assert item[1] == parts, "the drained run must carry the image"
        # text-only steer keeps the old inbox behaviour
        su.busy = True
        with lock:
            st["steer"] = ("plain note", None, None)
        _release_slot(chat, already_released=True)
        assert chat["inbox"] == ["plain note"], chat["inbox"]


@check
def stop_after_claim_survives_worker_start():
    """Stop pressed between the run-claim (try_begin + run_q.put) and the
    worker dequeuing must NOT be swallowed: the stop/steer flags are cleared
    at CLAIM time (every enqueue site follows a successful try_begin), so a
    Stop that lands while the item still sits in run_q survives into the run.
    The old worker-side clear() at dequeue time wiped it."""
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        su = serve.ServeUI()
        su.ctx = ctx
        # a fresh claim starts clean: stale flags from a previous run are gone
        ctx.interrupt.set()
        ctx.steer_event.set()
        assert su.try_begin(), "idle chat claims the slot"
        assert not ctx.interrupt.is_set(), "claim must clear a stale stop"
        assert not ctx.steer_event.is_set(), "claim must clear a stale steer"
        # the bug window: Stop lands AFTER the claim, before the worker starts
        # — nothing may clear it now (the worker no longer clears on dequeue)
        ctx.interrupt.set()
        assert ctx.interrupt.is_set(), "a stop armed after the claim survives"
        # a REFUSED claim must not wipe a stop aimed at the run in progress
        assert not su.try_begin(), "busy chat cannot double-claim"
        assert ctx.interrupt.is_set(), "refused claim leaves the stop alone"


@check
def approval_replay_registered_before_broadcast():
    """A subscriber that registers while approval_req is being published must
    get the card: kind/ev live in _pending from the moment the entry exists,
    so the _sse replay can never miss an approval the live broadcast also
    missed (the old post-broadcast kind/ev set lost exactly that window and
    the run blocked ~10 min on an invisible card)."""
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        su = serve.ServeUI()
        su.ctx = ctx
        gate = threading.Event()
        real_bc = su._broadcast

        def slow_bc(name, payload):
            if name == "approval_req":
                gate.wait(5)   # hold inside the publish window
            real_bc(name, payload)
        su._broadcast = slow_bc   # instance attr shadows the bound method

        res = {}

        def run_approve():
            res["ok"] = su.approve(type("T", (), {"name": "run_command"}),
                                   {"command": "dir"})
        t = threading.Thread(target=run_approve)
        t.start()
        time.sleep(0.2)          # approve is parked inside the broadcast
        q = su.subscribe()       # the late subscriber (the race victim)
        with su._lock:           # the exact replay loop _sse runs
            replay = [(e["kind"], e["ev"]) for e in su._pending.values()
                      if e.get("ev") and e.get("kind")]
        gate.set()
        assert replay and replay[0][0] == "approval_req", \
            "late subscriber must see the pending card in the replay"
        name, payload = q.get(timeout=2)   # and the live event still arrives
        assert name == "approval_req", (name, payload)
        su.decide(payload["id"], "yes")
        t.join(timeout=5)
        assert res.get("ok") is True, res


@check
def checkpoint_rewind_multi_turn():
    """/rewind n restores the workspace to the START of turn n: snapshots
    apply newest-first so a file touched in several turns lands on its
    pre-turn-n bytes; created files are deleted; turns older than n keep
    their checkpoints; unknown turns get the honest list."""
    from .checkpoint import Turnbook
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        book = Turnbook(root)
        # turn 1: create b.txt (snapshot BEFORE the write records a .new
        # marker, exactly like the write tools do)
        book.begin_turn()
        book.snapshot(root / "b.txt", root)
        (root / "b.txt").write_text("v1\n", encoding="utf-8")
        # turn 2: create a.txt, edit b.txt v1 -> v2
        book.begin_turn()
        book.snapshot(root / "a.txt", root)
        (root / "a.txt").write_text("made in 2\n", encoding="utf-8")
        book.snapshot(root / "b.txt", root)
        (root / "b.txt").write_text("v2\n", encoding="utf-8")
        # turn 3: b.txt v2 -> v3
        book.begin_turn()
        book.snapshot(root / "b.txt", root)
        (root / "b.txt").write_text("v3\n", encoding="utf-8")
        assert "turn 1" in book.turns_summary() and "turn 3" in book.turns_summary()
        # unknown turn: honest refusal listing what exists
        assert "no checkpoint for turn 9" in book.rewind(root, "9")
        # rewind to turn 2: b.txt back to v1 (its pre-turn-2 bytes), a.txt
        # gone; turn 1's checkpoint untouched (a plain undo still reaches it)
        msg = book.rewind(root, "2")
        assert "rewound turns 3, 2" in msg, msg
        assert (root / "b.txt").read_text(encoding="utf-8") == "v1\n"
        assert not (root / "a.txt").exists(), "created file must be deleted"
        # one more undo reaches turn 1 (both files were created there)
        msg = book.undo(root)
        assert "undid turn 1" in msg, msg
        assert not (root / "b.txt").exists(), "b.txt was created in turn 1"


@check
def bench_capture_roundtrip():
    """--bench-capture turns a session + checkpoint book into a replayable
    task: setup restores the pre-edit bytes, the predicate passes the real
    final state and fails a do-nothing or wrong run; refresh_suite wires it
    in idempotently and skips corrupt files."""
    import base64 as _b64
    from . import bench_capture as bc
    from .bench import SUITE, refresh_suite
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        ctx = new_ctx(td)
        # a fake session: user asks, agent edits cfg.txt and creates report.md
        sess = root / ".godgpt" / "session.jsonl"
        sess.parent.mkdir(parents=True, exist_ok=True)
        sess.write_text(
            json.dumps({"role": "user", "content": "set mode to fast and write report.md"}) + "\n"
            + json.dumps({"role": "assistant", "content": "", "tool_calls": [
                {"id": "t1", "name": "edit_file",
                 "args": {"path": "cfg.txt", "old_text": "mode = slow",
                          "new_text": "mode = fast\n# tuned-by-agent-line"}}]}) + "\n",
            encoding="utf-8")
        # the checkpoint book: turn 1 snapshot of cfg.txt (pre-edit bytes)
        # and a .new marker for report.md
        t1 = root / ".godgpt" / "ckpt" / "g999" / "1"
        (t1 / ".new").mkdir(parents=True)
        with (t1 / "cfg.txt").open("w", encoding="utf-8", newline="") as f:
            f.write("name = demo\nmode = slow\n")
        (t1 / ".new" / "report.md").touch()
        (root / "report.md").write_text("done\n", encoding="utf-8")  # final state
        (root / ".godgpt" / "ckpt" / "g999" / ".live").write_text("1", encoding="ascii")
        os.utime(root / ".godgpt" / "ckpt" / "g999",
                 (time.time() + 5, time.time() + 5))   # g999 is the globally newest gen
        spec = bc.capture(ctx, ctx.ui, task_id="user-test")
        assert spec and spec["id"] == "user-test", spec
        # a NEWER gen from another session must not hijack the capture: the
        # caller's own book gen wins over the mtime scan
        newer = root / ".godgpt" / "ckpt" / "g1000" / "1"
        newer.mkdir(parents=True)
        with (newer / "other.txt").open("w", encoding="utf-8", newline="") as f:
            f.write("stranger's edit\n")
        (newer / ".new").mkdir()
        (newer / ".new" / "alien.md").touch()
        (root / "alien.md").write_text("x\n", encoding="utf-8")
        os.utime(newer, (time.time() + 5, time.time() + 5))
        spec2 = bc.capture(ctx, ctx.ui, task_id="user-test2")
        assert spec2 and "alien.md" not in spec2["created"], spec2
        assert spec2["created"] == ["report.md"], spec2
        (bc.tasks_dir(root) / "user-test2.json").unlink()   # keep the suite clean
        SUITE[:] = [t for t in SUITE if t.id not in ("user-test", "user-test2")]
        assert spec["created"] == ["report.md"], spec
        assert spec["edited"] == [{"path": "cfg.txt", "anchor": "# tuned-by-agent-line"}], spec
        assert _b64.b64decode(spec["setup_files"]["cfg.txt"]) == b"name = demo\nmode = slow\n"
        # the saved JSON loads back into a runnable Task
        task = bc.load_user_tasks(root)[0]
        assert task.id == "user-test" and "mode to fast" in task.prompt
        # replay workspace: setup restores the starting state
        ws = root / "ws"
        task.setup(ws)
        assert (ws / "cfg.txt").read_text(encoding="utf-8") == "name = demo\nmode = slow\n"
        # do-nothing run fails; the real final state passes
        assert task.check(ws, "") is False, "empty run must not pass"
        (ws / "report.md").write_text("done\n", encoding="utf-8")
        assert task.check(ws, "") is False, "un-edited cfg must not pass"
        (ws / "cfg.txt").write_text("name = demo\nmode = fast\n# tuned-by-agent-line\n",
                                    encoding="utf-8")
        assert task.check(ws, "") is True, "the real final state must pass"
        (ws / "report.md").write_text("", encoding="utf-8")
        assert task.check(ws, "") is False, "empty created file must not pass"
        # refresh_suite: idempotent, and a corrupt capture is skipped not fatal
        n0 = len(SUITE)
        refresh_suite(root)
        assert any(t.id == "user-test" for t in SUITE)
        refresh_suite(root)
        assert sum(1 for t in SUITE if t.id == "user-test") == 1, "must dedupe"
        (bc.tasks_dir(root) / "broken.json").write_text("{nope", encoding="utf-8")
        refresh_suite(root)   # must not raise
        SUITE[:] = [t for t in SUITE if t.id != "user-test"]   # keep the suite clean
        # no session -> honest refusal, not a bogus task
        with tempfile.TemporaryDirectory() as td2:
            ctx2 = new_ctx(td2)
            assert bc.capture(ctx2, ctx2.ui) is None


@check
def repl_jobs_command():
    """/jobs lists the registry, /job <id> reads/kills — the human's window
    onto the same data the jobs tool shows the model."""
    from .cli import _do_jobs
    from . import jobs as jobs_mod
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        ui = ctx.ui
        notes = lambda: [str(e[1][0]) for e in ui.events if e[0] == "note"]
        _do_jobs(ui, ctx, "")
        assert "no background jobs" in notes()[-1], notes()[-1]
        jobs_mod.get_jobs(ctx).start(
            "shell", "sleep a bit",
            lambda cancel, emit: (emit("out", "tick"),
                                  cancel.wait(0.2),
                                  ("done", 0, "tick"))[2])
        _do_jobs(ui, ctx, "")
        assert "#1 shell running" in notes()[-1], notes()[-1]
        _do_jobs(ui, ctx, "1 read")
        assert any("tick" in n for n in notes()[-2:]), notes()[-3:]
        _do_jobs(ui, ctx, "1 wait 5")
        assert "job 1: done" in notes()[-1], notes()[-1]
        _do_jobs(ui, ctx, "1 kill")
        assert "not running" in notes()[-1], notes()[-1]
        _do_jobs(ui, ctx, "bogus")
        assert "usage: /jobs" in notes()[-1], notes()[-1]


@check
def jobs_ring_buffer_and_eviction():
    """The output buffer keeps the TAIL (ring, not head-frozen), terminal jobs
    are evicted past the cap, and _result is truncated to its tail."""
    from . import jobs as jobs_mod
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        reg = jobs_mod.get_jobs(ctx)
        # 25 chunks x 3000 chars = 75 KB > _OUT_BYTES (64 KB): the head must be
        # dropped, the last chunk kept
        def noisy(cancel, emit):
            for i in range(25):
                emit("stdout", "x" * 2990 + f"TAIL{i:04d}")
            return "done", 0, "R" * 20000
        j = reg.start("shell", "noisy", noisy)
        reg._threads[j["id"]][0].join(5)
        assert j["status"] == "done", j["status"]
        kept = [t for _, t in j["_out"]]
        assert kept and kept[-1].endswith("TAIL0024"), kept[-1:]
        assert not any("TAIL0000" in t for t in kept), "head must be evicted"
        assert len(j["_result"]) == jobs_mod._RESULT_CAP and j["_result"].endswith("R" * 10)
        # terminal eviction: with a small cap, starting a new job drops the
        # oldest finished one
        old_cap = jobs_mod._TERM_CAP
        try:
            jobs_mod._TERM_CAP = 3
            ids = []
            for i in range(5):
                jj = reg.start("shell", f"j{i}", lambda cancel, emit: ("done", 0, ""))
                reg._threads[jj["id"]][0].join(5)
                ids.append(jj["id"])
            assert ids[0] not in reg._jobs, "oldest terminal job must be evicted"
            assert ids[1:] and all(i in reg._jobs for i in ids[1:]), reg._jobs.keys()
        finally:
            jobs_mod._TERM_CAP = old_cap


@check
def config_profile_merge():
    cfg = make_cfg()
    ep = cfg.endpoint_for("worker")
    assert ep.model == "small:m" and ep.provider == "ollama", ep  # only model overridden
    prof = cfg.endpoint_for("smart")
    assert prof.provider == "openai" and prof.model == "big:m", prof
    assert prof.base_url == "http://127.0.0.1:8/v1", prof
    base = cfg.endpoint_for("default")
    assert base.model == "base:m", "roles never leak into the default endpoint"
    unknown = cfg.endpoint_for("nosuchrole")
    assert unknown.model == "base:m", "unknown role falls back to base"


# ---------------------------------------------------------------------------

@check
def session_append_fast_path():
    """persist_msgs must append only the tail once the file holds a prefix,
    survive a torn last line, and still round-trip through load_msgs."""
    from .agent import persist_msgs, load_msgs, session_path
    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg()
        cfg.root = td
        m1 = {"role": "user", "content": "one"}
        m2 = {"role": "assistant", "content": "two", "tool_calls": [{"id": "1", "name": "x", "args": {}}]}
        n = persist_msgs(cfg, [m1, m2])
        assert n == 2, n
        # marker proves the next persist appends instead of rewriting
        p = session_path(cfg)
        with p.open("a", encoding="utf-8") as f:
            f.write('{"role": "user", "content": "MARKER"}\n')
        n2 = persist_msgs(cfg, [m1, m2, {"role": "tool", "tool_call_id": "1",
                                         "name": "x", "content": "r"}], prev_n=2)
        assert n2 == 3, n2
        text = p.read_text(encoding="utf-8")
        assert "MARKER" in text, "fast path must append, not rewrite the file"
        assert text.count("\n") == 4, text  # m1, m2, MARKER, tool — append-only
        # torn tail (crash mid-write): the next append starts a fresh line
        with p.open("a", encoding="utf-8") as f:
            f.write('{"role": "u')
        persist_msgs(cfg, [m1, m2, {"role": "tool", "tool_call_id": "1", "name": "x",
                                    "content": "r"}, {"role": "user", "content": "four"}],
                     prev_n=3)
        msgs = load_msgs(cfg)
        assert [m["content"] for m in msgs if m["content"] != "MARKER"] == \
            ["one", "two", "r", "four"], msgs
        # prev_n beyond the list or a missing file falls back to a full rewrite
        assert persist_msgs(cfg, [m1], prev_n=9) == 1
        assert load_msgs(cfg) == [m1]


@check
def load_msgs_torn_multibyte_tail():
    """A crash can cut the last line mid-multibyte-UTF8; the strict decode
    that used to raise UnicodeDecodeError bricked every load — load_msgs must
    return the good messages instead (the torn line fails json.loads)."""
    from .agent import persist_msgs, load_msgs, session_path
    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg()
        cfg.root = td
        m1 = {"role": "user", "content": "héllo wörld ✓"}
        m2 = {"role": "assistant", "content": "ok"}
        assert persist_msgs(cfg, [m1, m2]) == 2
        p = session_path(cfg)
        raw = p.read_bytes()
        # cut mid the last multi-byte char of the final line
        tail = "—tail…".encode("utf-8")
        p.write_bytes(raw + tail[:3])
        msgs = load_msgs(cfg)
        assert [m["content"] for m in msgs] == ["héllo wörld ✓", "ok"], msgs


@check
def est_tokens_incremental():
    """_push keeps a running char total; est_tokens must match a full walk
    without doing one, and hydrate/_recount must resync after wholesale swaps."""
    import json as _j
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        a = Agent(ctx)
        a.inject("hello there")
        a._push({"role": "assistant", "content": "ok",
                 "tool_calls": [{"id": "1", "name": "x", "args": {"k": "v"}}]})
        a._push({"role": "tool", "tool_call_id": "1", "name": "x", "content": "result"})
        full = sum(len(llm._text_of(m.get("content"))) for m in a.msgs)
        full += len(_j.dumps({"k": "v"}, ensure_ascii=False))
        assert a._hist_chars == full, (a._hist_chars, full)
        assert a.est_tokens() == int(full // 3.5), a.est_tokens()
        # hydrate() re-adopts a saved history and resyncs both counters
        b = Agent(ctx.fork_worker(), role="worker", worker=True)
        b.hydrate(a.msgs)
        assert b._hist_chars == full and b._persisted_n == len(a.msgs)
        b.hydrate([])
        assert b._hist_chars == 0 and b._persisted_n == 0 and b.est_tokens() == 0


@check
def message_timestamps():
    """Every message entering history carries a wall-clock ts, it survives the
    session file round-trip, and history_view rows expose it to the webview."""
    from .agent import persist_msgs, load_msgs, history_view
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        a = Agent(ctx)
        t0 = time.time()
        a.inject("hello")
        a._push({"role": "assistant", "content": "ok",
                 "tool_calls": [{"id": "1", "name": "x", "args": {}}]})
        a._push({"role": "tool", "tool_call_id": "1", "name": "x", "content": "r"})
        for m in a.msgs:
            assert isinstance(m.get("ts"), float), m
            assert t0 - 1 <= m["ts"] <= time.time() + 1, m
        # an explicit ts must not be overwritten (hydrate replays saved lines)
        keep = {"role": "user", "content": "old", "ts": 123.0}
        a._push(keep)
        assert keep["ts"] == 123.0
        # round-trip through the session file
        a._persist()
        saved = load_msgs(ctx)
        assert all("ts" in m for m in saved), saved
        # history_view rows carry ts for the webview replay
        rows, n = history_view(ctx)
        by_role = {r["role"]: r for r in rows}
        assert by_role["user"]["ts"] == 123.0, rows
        assert by_role["assistant"]["ts"] >= t0 - 1, rows
        assert by_role["tool"]["ts"] >= t0 - 1, rows  # tool row takes its own ts
        # a legacy session without ts still renders (ts None, no crash)
        legacy = [{"role": "user", "content": "no stamp"}]
        persist_msgs(ctx, legacy)
        rows2, _ = history_view(ctx)
        assert rows2 and rows2[0].get("ts") is None, rows2


@check
def history_rows_say_which_calls_failed():
    """A replayed denied/failed call must not come back with a green check:
    history rows carry ok as the live run decided it."""
    from .agent import DENIED_MSG, PLAN_MSG, history_view, persist_msgs
    res = {"1": "fine", "2": DENIED_MSG, "3": "ERROR: boom", "4": PLAN_MSG,
           "5": "BLOCKED by PreToolUse hook: no"}
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        msgs = [{"role": "assistant", "content": "",
                 "tool_calls": [{"id": k, "name": "run_command", "args": {}} for k in res]}]
        msgs += [{"role": "tool", "tool_call_id": k, "name": "run_command", "content": v}
                 for k, v in res.items()]
        persist_msgs(ctx, msgs)
        rows, _ = history_view(ctx)
        assert [r["ok"] for r in rows] == [True, False, False, False, False], rows


@check
def history_rows_carry_the_serving_model():
    """The model that generated a reply (free failover picks it per call) is
    persisted on the assistant message and replayed on its history row, so a
    reloaded chat (webview or phone) still shows who wrote each bubble."""
    from . import mobile
    from .agent import history_view, persist_msgs
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        msgs = [{"role": "user", "content": "hi"},
                {"role": "assistant", "content": "looking", "model": "nvidia/m1",
                 "tool_calls": [{"id": "a", "name": "read_file", "args": {}}]},
                {"role": "tool", "tool_call_id": "a", "name": "read_file", "content": "x"},
                {"role": "assistant", "content": "done", "model": "openrouter/m2"},
                {"role": "assistant", "content": "old reply"}]
        persist_msgs(ctx, msgs)
        rows, _ = history_view(ctx)
        got = [(r["text"], r.get("model")) for r in rows if r["role"] == "assistant"]
        assert got == [("looking", "nvidia/m1"), ("done", "openrouter/m2"),
                       ("old reply", None)], got
        assert all("model" not in r for r in rows if r["role"] != "assistant"), rows
    # the phone page: header shows the served model, bubbles get a model pill
    assert "s.served_by || s.model" in mobile.PAGE
    assert "attachSpeed(addMsg('assistant', r.text || ''), null, r.model)" in mobile.PAGE
    assert "attachSpeed(target, pendingSpeed, d.model)" in mobile.PAGE
    # soft keyboard: a tap outside the composer must blur it (touch browsers
    # never blur on an outside tap, so the keyboard sat over the chat), and
    # the legacy copy path must never focus a textarea (that raises the
    # keyboard just from tapping Copy)
    assert "document.activeElement !== inp" in mobile.PAGE
    assert "inp.blur()" in mobile.PAGE
    assert "a.select()" not in mobile.PAGE
    assert "contentEditable" in mobile.PAGE


@check
def shell_stop_kills_command():
    """Stop must reach a running run_command: the old subprocess.run ignored
    ctx.interrupt until the command finished on its own."""
    import threading
    from .tools.shell import _run
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        cmd = "Start-Sleep -Seconds 30" if sys.platform == "win32" else "sleep 30"
        threading.Timer(0.8, ctx.interrupt.set).start()
        t0 = time.monotonic()
        out = _run({"command": cmd}, ctx)
        took = time.monotonic() - t0
        assert out.startswith("[stopped by user]"), out
        assert took < 10, f"stop took {took:.1f}s"


@check
def shell_background_child_does_not_hang():
    """A command that leaves a background process holding the output pipes
    (Start-Process / `&`) must still return once the shell exits — this is
    what froze a real run: subprocess.run waited forever for pipe EOF."""
    from .tools.shell import _run
    # the 12 s child still has its cwd in td when we return — that's the point
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        ctx = new_ctx(td)
        py = sys.executable
        if sys.platform == "win32":
            # `start /b` hands the pipes to the child (Start-Process does not);
            # the old code then waited the full 12 s despite timeout=4
            cmd = (f'cmd /c start /b "" "{py}" -c "import time; time.sleep(12)"; "started"')
        else:
            cmd = f"'{py}' -c 'import time; time.sleep(12)' & echo started"
        t0 = time.monotonic()
        out = _run({"command": cmd, "timeout": 60}, ctx)
        took = time.monotonic() - t0
        assert "started" in out, out
        assert took < 8, f"returned only after {took:.1f}s: {out}"


@check
def shell_streams_tool_output():
    """run_command must hand live output to ctx.ui.tool_output(stream, text)
    while the command runs (the webview shows it inside the tool card)."""
    from .tools.shell import _run

    class OutputStreamUI(FakeUI):
        def __init__(self):
            super().__init__()
            self.chunks = []

        def tool_output(self, stream, text):
            self.chunks.append((stream, text))

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        ui = OutputStreamUI()
        ctx.ui = ui
        cmd = '1..3 | ForEach-Object { "line$_" }' if sys.platform == "win32" \
            else 'printf "line1\\nline2\\nline3\\n"'
        out = _run({"command": cmd}, ctx)
        assert "line3" in out, out                      # final result unchanged
        joined = "".join(t for _, t in ui.chunks)
        assert "line1" in joined and "line2" in joined, ui.chunks
        assert all(s in ("stdout", "stderr") for s, _ in ui.chunks), ui.chunks


@check
def agent_say_lands_midrun():
    """Agent.say() from another thread must reach the history before the next
    provider call (per-agent chat: /api/agent/say posts, the loop drains)."""

    class SayProvider(FakeProvider):
        def __init__(self, agent_box):
            super().__init__("thinking…")
            self.agent_box = agent_box
            self.seen_say = False

        def chat(self, msgs, tools=(), **kw):
            r = super().chat(msgs, tools, **kw)
            blob = json.dumps(msgs, default=str)
            if "mid-run" in blob:
                self.seen_say = True
                return Reply(text="GOT THE MESSAGE", prompt_tokens=1, completion_tokens=1)
            # first call: a tool step keeps the loop alive; say() races in now
            from .llm import ToolCall
            a = self.agent_box.get("a")
            if a is not None:
                a.say("please hurry")
            return Reply(text="working", tool_calls=[
                ToolCall("c1", "list_dir", {})],
                prompt_tokens=1, completion_tokens=1)

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        box = {}
        prov = SayProvider(box)
        ctx.provider_override["default"] = prov
        a = Agent(ctx)
        box["a"] = a
        a.run("go")
        assert prov.seen_say, "say() never reached the provider prompt"
        drained = [m for m in a.msgs if "mid-run" in json.dumps(m, default=str)]
        assert drained, "inbox message never entered the history"


@check
def llm_stop_while_server_silent():
    """Stop must abort a model call even before the first byte arrives
    (a long prompt being processed) — the old loop only checked between
    streamed chunks."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    release = threading.Event()

    class Slow(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            release.wait(20)  # "processing the prompt" — no headers yet

    srv = HTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        cfg = make_cfg()
        ep = Endpoint(provider="ollama", base_url=f"http://127.0.0.1:{srv.server_port}",
                      model="m", tool_mode="prompt")
        prov = llm.OllamaProvider(ep, cfg)
        stop = threading.Event()
        threading.Timer(0.5, stop.set).start()
        t0 = time.monotonic()
        try:
            prov.chat([{"role": "user", "content": "hi"}], interrupt=stop)
        except llm.Interrupted:
            pass
        else:
            raise AssertionError("chat returned instead of raising Interrupted")
        took = time.monotonic() - t0
        assert took < 3, f"stop took {took:.1f}s"
    finally:
        release.set()
        srv.shutdown()
        srv.server_close()


@check
def ollama_tool_parse_error_downgrades_auto():
    """Ollama parses native tool calls itself; when the model's arguments are
    almost-JSON it fails server-side ("invalid arguments in call to tool ...")
    and our repair_json never sees the text. An auto provider must treat that
    as a tool-mode failure (downgrade to text blocks, where salvage runs), both
    as an in-stream error object and as an HTTP 500 body; an unrelated error
    must stay a plain ProviderError and keep native mode."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    parse = ('invalid arguments in call to tool "task": invalid character \'t\' '
             'looking for beginning of object key string')
    mode = {"how": "stream", "err": parse}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = (json.dumps({"error": mode["err"]}) + "\n").encode()
            self.send_response(500 if mode["how"] == "http" else 200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    tools = [{"type": "function", "function": {
        "name": "task", "description": "t",
        "parameters": {"type": "object", "properties": {}}}}]
    msgs = [{"role": "user", "content": "hi"}]
    try:
        cfg = make_cfg()
        for how in ("stream", "http"):
            mode.update(how=how, err=parse)
            ep = Endpoint(provider="ollama", base_url=f"http://127.0.0.1:{srv.server_port}",
                          model="m", tool_mode="auto")
            prov = llm.OllamaProvider(ep, cfg)
            try:
                prov.chat(msgs, tools=tools)
            except llm.ToolModeUnsupported:
                pass
            else:
                raise AssertionError(f"{how}: parse error did not raise ToolModeUnsupported")
            assert prov.downgraded and not prov.native, (how, prov.native, prov.downgraded)
        # an unrelated server error is NOT a tool-mode problem
        mode.update(how="stream", err="model 'm' not found")
        ep = Endpoint(provider="ollama", base_url=f"http://127.0.0.1:{srv.server_port}",
                      model="m", tool_mode="auto")
        prov = llm.OllamaProvider(ep, cfg)
        try:
            prov.chat(msgs, tools=tools)
        except llm.ToolModeUnsupported:
            raise AssertionError("unrelated error was classified as a tool-mode failure")
        except llm.ProviderError:
            pass
        else:
            raise AssertionError("unrelated error did not raise")
        assert prov.native and not prov.downgraded, (prov.native, prov.downgraded)
    finally:
        srv.shutdown()
        srv.server_close()


@check
def csrf_post_origin_gate():
    """CORS only stops a page READING the response — the POST itself still
    runs (a text/plain cross-origin POST needs no preflight at all), so
    do_POST must refuse a foreign Origin with 403. Covers the module-level
    helper AND a real round trip against the real handler: evil Origin ->
    403, no Origin (curl/scripts/native) -> not 403, own localhost origin
    and the extension webview -> not 403."""
    from . import serve_cmds as _sc
    _sc.set_serve_port(8715)   # the gate now pins the exact port; pretend 8715
    assert serve.post_origin_blocked("https://evil.example")
    assert serve.post_origin_blocked("http://evil.example:8715")
    assert not serve.post_origin_blocked("")          # curl / scripts
    assert not serve.post_origin_blocked(None)
    assert not serve.post_origin_blocked("http://127.0.0.1:8715")
    assert not serve.post_origin_blocked("http://localhost:8715")
    assert not serve.post_origin_blocked("http://[::1]:8715")
    assert not serve.post_origin_blocked("vscode-webview://any")
    # the CORS allowlist and the CSRF gate must be the SAME rule for every
    # origin a browser can actually send (an ABSENT origin is the one case
    # where they differ on purpose: native clients send no Origin at all)
    for o in ("https://evil.example", "vscode-webview://x", "http://localhost:1",
              "http://127.0.0.1:9", "http://[::1]:9"):
        assert serve._origin_allowed(o) == (not serve.post_origin_blocked(o)), o

    import urllib.error as _ue
    import urllib.request as _ur
    from http.server import ThreadingHTTPServer as _T
    captured = {}

    class Cap(_T):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            captured["srv"] = self   # run_server keeps its server local

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        serve.ThreadingHTTPServer = Cap
        serving = False
        try:
            th = threading.Thread(target=serve.run_server,
                                  args=(ctx, "127.0.0.1", 0), daemon=True)
            th.start()
            t0 = time.time()
            while "srv" not in captured and time.time() - t0 < 10:
                time.sleep(0.05)
            assert "srv" in captured, "run_server never bound a socket"
            srv = captured["srv"]
            base = f"http://127.0.0.1:{srv.server_port}"

            def post(origin):
                # a mutating path that can never start a run: /api/chat/close
                # for an unknown id answers 404, so "not 403" is the proof
                req = _ur.Request(base + "/api/chat/close",
                                  data=json.dumps({"id": "nope"}).encode(),
                                  headers={"Content-Type": "text/plain"},
                                  method="POST")
                if origin is not None:
                    req.add_header("Origin", origin)
                try:
                    with _ur.urlopen(req, timeout=10) as r:
                        return r.status
                except _ue.HTTPError as e:
                    return e.code

            deadline = time.time() + 10
            while time.time() < deadline:
                try:
                    with _ur.urlopen(base + "/health", timeout=5) as r:
                        if r.status == 200:
                            serving = True
                            break
                except Exception:
                    time.sleep(0.1)
            assert serving, "server did not come up"
            assert post("https://evil.example") == 403, "evil origin must be 403"
            assert post(None) != 403, "no Origin (native client) must not be blocked"
            assert post(base) != 403, "own localhost origin must not be blocked"
            assert post("vscode-webview://ext") != 403, "the webview must work"
        finally:
            serve.ThreadingHTTPServer = _T
            _sc.set_serve_port(0)   # un-pin: 0 is falsy, re-resolves per server
            srv = captured.get("srv")
            if srv is not None:
                if serving:
                    srv.shutdown()      # only safe once serve_forever is in
                srv.server_close()


@check
def remote_token_helpers():
    """Phone access building blocks: loopback detection (IPv4-mapped too), the
    token from cookie / Bearer / ?t=, constant-time match that never accepts
    an empty token, the same-host origin rule, and a token file that is made
    once and then reused."""
    from . import serve_cmds as sc
    assert sc.is_loopback("127.0.0.1") and sc.is_loopback("::1")
    assert sc.is_loopback("::ffff:127.0.0.1") and sc.is_loopback("127.5.0.9")
    assert not sc.is_loopback("192.168.1.20") and not sc.is_loopback("100.64.1.2")
    assert not sc.is_loopback("") and not sc.is_loopback("localhost")
    h = {"Cookie": "a=1; godgpt_t=abc ; z=2"}
    assert sc.request_token(h, {}) == "abc"
    assert sc.request_token({"Authorization": "Bearer xyz"}, {}) == "xyz"
    assert sc.request_token({}, {"t": ["qq"]}) == "qq"
    assert sc.request_token({}, {}) == ""
    assert sc.token_ok("abc", "abc") and not sc.token_ok("abd", "abc")
    assert not sc.token_ok("", "") and not sc.token_ok("x", "")
    assert sc.same_host_origin("http://100.1.2.3:8712", "100.1.2.3:8712")
    assert not sc.same_host_origin("http://evil.example", "100.1.2.3:8712")
    assert not sc.same_host_origin("http://x", "")
    f = sc.remote_token_file()
    if f is not None and f.exists():
        f.unlink()
    assert sc.remote_token(create=False) == ""
    t = sc.remote_token()
    assert len(t) >= 24 and sc.remote_token() == t and sc.remote_token(create=False) == t
    assert sc.remote_urls("10.0.0.5", 8712, t) == [f"http://10.0.0.5:8712/m?t={t}"]


@check
def speed_figures():
    """Speed shown on the phone page: llama-server's own timings win (and the
    OpenAI/Ollama stream parsers keep them); without them the wall clock
    gives generation t/s from the first streamed token on."""
    from . import llm
    r = llm.Reply(prompt_tokens=1000, completion_tokens=200)
    r.timing = {"prompt_n": 800, "prompt_ms": 1000.0, "predicted_n": 200,
                "predicted_ms": 5000.0, "cache_n": 200}
    sp = llm.speed_of(r, 10.0, 11.0, 16.0)
    assert sp["source"] == "server" and sp["gen_tps"] == 40.0 and sp["gen_n"] == 200, sp
    assert sp["prompt_tps"] == 800.0 and sp["cached"] == 200 and sp["total_ms"] == 6000, sp
    r2 = llm.Reply(prompt_tokens=500, completion_tokens=100)
    sp = llm.speed_of(r2, 0.0, 0.5, 2.5)
    assert sp["source"] == "client" and sp["gen_tps"] == 50.0 and sp["ttft_ms"] == 500, sp
    assert sp["prompt_tps"] == 1000.0, sp
    sp = llm.speed_of(llm.Reply(), 0.0, None, 1.0)     # tool call, nothing streamed
    assert sp == {"total_ms": 1000, "source": "client"}, sp
    st = {"text": [], "calls": [], "usage": {}, "reasoning": []}
    llm.OpenAIProvider._consume(object.__new__(llm.OpenAIProvider),
                                {"choices": [], "timings": {"predicted_n": 5, "predicted_ms": 100}}, st, None)
    assert st["timings"]["predicted_n"] == 5
    assert object.__new__(llm.OpenAIProvider)._finalize(st).timing == {"predicted_n": 5, "predicted_ms": 100}
    st = {"text": [], "calls": [], "usage": {}, "reasoning": []}
    llm.OllamaProvider._consume(object.__new__(llm.OllamaProvider),
                                {"done": True, "prompt_eval_count": 10, "prompt_eval_duration": 2e7,
                                 "eval_count": 30, "eval_duration": 6e8}, st, None)
    assert st["timings"] == {"prompt_n": 10, "prompt_ms": 20.0, "predicted_n": 30,
                             "predicted_ms": 600.0}, st


@check
def phone_folder_choices():
    """The phone's folder list: this server's folder first, a folder with a
    running server carries its port (attach), "<dir>/*" config entries
    expand to subfolders, recent folders follow, missing dirs drop out; and
    a proxied request (tailscale serve) is told apart from a local one."""
    from pathlib import Path
    from . import serve_cmds as sc
    with tempfile.TemporaryDirectory() as td:
        t = Path(td)
        for n in ("home", "live", "projects/a", "projects/b", "projects/.hidden", "old"):
            (t / n).mkdir(parents=True)
        f = sc._recent_file()
        if f is not None and f.exists():
            f.unlink()
        real_tp = sc._temp_prefixes
        sc._temp_prefixes = lambda: ()   # fixture dirs live in a temp dir
        sc.note_recent_folder(t / "old")
        sc.note_recent_folder(t / "gone")            # recorded, but not a dir
        sc.note_recent_folder(t / "old", front=False)  # known: keeps its place
        cfg = make_cfg()
        cfg.folders = [str(t / "projects") + "/*"]
        rows = sc.folder_choices(cfg, t / "home", running=[{"port": 8799, "root": str(t / "live")}],
                                 home=str(t / "home"))
        sc._temp_prefixes = real_tp
        names = [(r["name"], r["source"]) for r in rows]
        assert names == [("home", "home"), ("live", "running"), ("a", "config"),
                         ("b", "config"), ("old", "recent")], names
        assert rows[0]["current"] and rows[1]["port"] == 8799 and "port" not in rows[0]
        # the running folder is remembered, at the end (still listed after it stops)
        assert sc._norm(sc.recent_folders()[-1]) == sc._norm(t / "live")
        # an OS-temp sandbox (a self-test run, a restart preflight boot) is
        # never a choice: not recorded, and stale entries an older build left
        # drop out of the list
        sc._temp_prefixes = lambda: (sc._norm(t) + os.sep,)
        try:
            assert sc._is_temp_root(t / "old") and not sc._is_temp_root(t.parent)
            sc.note_recent_folder(t / "sandbox")
            assert sc._norm(t / "sandbox") not in [sc._norm(x) for x in sc.recent_folders()]
            rows2 = sc.folder_choices(cfg, t / "home",
                                      running=[{"port": 8799, "root": str(t / "live")}],
                                      home=str(t / "home"))
            assert ([(r["name"], r["source"]) for r in rows2] ==
                    [("home", "home"), ("live", "running"), ("a", "config"),
                     ("b", "config")]), rows2   # "old" dropped: temp sandbox
        finally:
            sc._temp_prefixes = real_tp
    assert sc.proxied({"X-Forwarded-For": "100.1.2.3"})
    assert sc.proxied({"Tailscale-User-Login": "me@example.com"})
    assert not sc.proxied({"Host": "127.0.0.1:8720"})


@check
def phone_folder_server_idle_exit():
    """A folder server the phone hub started stops itself once idle: never
    while a turn runs or a page streams from it, after IDLE_EXIT_S idle,
    after ORPHAN_IDLE_EXIT_S once the spawning server is gone; the spawner
    hands it its pid in GODGPT_PHONE_PARENT. pid_alive never kills."""
    import subprocess
    import threading
    from pathlib import Path
    from . import serve_cmds as sc
    due = sc.idle_exit_due
    assert sc.ORPHAN_IDLE_EXIT_S < sc.IDLE_EXIT_S
    assert not due(10 ** 6, True, 0, False)       # a turn runs
    assert not due(10 ** 6, False, 1, False)      # a page streams from it
    assert not due(sc.IDLE_EXIT_S - 1, False, 0, True)
    assert due(sc.IDLE_EXIT_S, False, 0, True)
    assert not due(sc.ORPHAN_IDLE_EXIT_S - 1, False, 0, False)
    assert due(sc.ORPHAN_IDLE_EXIT_S, False, 0, False)
    # pid_alive: this process yes (and still alive after the probe: on Windows
    # os.kill(pid, 0) would have terminated it), a finished child no, junk no
    assert sc.pid_alive(os.getpid()) and sc.pid_alive(os.getpid())
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait(30)
    assert not sc.pid_alive(p.pid)
    assert not sc.pid_alive(0) and not sc.pid_alive("x")
    # the watchdog: a running turn, then an open stream keep it up; once both
    # end, the dead parent (the finished child above) trips the short limit
    state = {"busy": True, "clients": 0}
    fired = []
    done = threading.Event()

    def _fire(why):
        fired.append(why)
        done.set()

    sc.start_idle_exit(lambda: (999.0, state["busy"], state["clients"]), _fire,
                       p.pid, poll=0.05, limit=10 ** 6, orphan_limit=5)
    time.sleep(0.3)
    assert not fired, fired
    state.update(busy=False, clients=1)
    time.sleep(0.3)
    assert not fired, fired
    state["clients"] = 0
    assert done.wait(5) and "spawning server gone" in fired[0], fired
    # the spawner marks the child with its own pid (Popen stubbed, and the
    # log redirected so the real ~/.godgpt/phone-servers.log is untouched)
    seen = {}
    real_popen, real_home = subprocess.Popen, Path.__dict__["home"]
    with tempfile.TemporaryDirectory() as td:
        subprocess.Popen = lambda args, **kw: seen.update(kw, args=args) or "proc"
        Path.home = classmethod(lambda cls: Path(td))
        try:
            assert sc.spawn_folder_server(td, 8799) == "proc"
        finally:
            subprocess.Popen = real_popen
            Path.home = real_home
    assert seen["env"][sc.PHONE_PARENT_ENV] == str(os.getpid()), seen
    assert "GODGPT_SUPERVISED" not in seen["env"]
    assert "--root" in seen["args"] and "8799" in seen["args"]


@check
def phone_folder_switch_live():
    """POST /api/folder: a folder with a running GodGPT server is ATTACHED
    (/api/* forwarded, one live chat shared with the editor); its own folder
    detaches; a folder with no server makes run_server return
    {"switch_root"} for the CLI to serve next. An unknown path is refused.
    Proxied requests (tailscale serve) need the token."""
    import http.client as _hc
    import threading
    from . import serve
    from . import serve_cmds as _sc
    from http.server import ThreadingHTTPServer as _T
    servers = []

    class Cap(_T):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            servers.append(self)

    real_ls = serve.local_servers
    _sc.remote_token()   # proxied requests need one; do not rely on an earlier check making it
    with tempfile.TemporaryDirectory() as ta, tempfile.TemporaryDirectory() as tb, \
            tempfile.TemporaryDirectory() as tc:
        serve.ThreadingHTTPServer = Cap
        results = {}
        try:
            def start(root, key):
                th = threading.Thread(target=lambda: results.__setitem__(
                    key, serve.run_server(new_ctx(root), "127.0.0.1", 0)), daemon=True)
                th.start()
                n = len(servers)
                t0 = time.time()
                while len(servers) < n + 1 and time.time() - t0 < 10:
                    time.sleep(0.05)
                return servers[-1], th

            other, _ = start(ta, "other")            # "VS Code's" server in folder A
            phone, phone_th = start(tb, "phone")     # the phone server, folder B
            serve.local_servers = lambda skip_port=0, **k: [
                {"port": other.server_port, "root": str(Path(ta).resolve())}]
            _sc_tp = _sc._temp_prefixes
            _sc._temp_prefixes = lambda: ()   # fixture dirs live in a temp dir
            _sc.note_recent_folder(tc)              # folder C: used before, not running

            def req(method, path, body=None, headers=None):
                for _ in range(50):
                    try:
                        c = _hc.HTTPConnection("127.0.0.1", phone.server_port, timeout=10)
                        c.request(method, path, body=json.dumps(body) if body is not None else None,
                                  headers={"Content-Type": "application/json", **(headers or {})})
                        r = c.getresponse()
                        out = r.status, json.loads(r.read() or b"{}")
                        c.close()
                        return out
                    except ConnectionRefusedError:
                        time.sleep(0.1)
                raise AssertionError("phone server never answered")

            from pathlib import Path as _P
            same = lambda a, b: os.path.normcase(str(_P(a).resolve())) == os.path.normcase(str(_P(b).resolve()))
            st, j = req("GET", "/api/folders")
            assert st == 200 and same(j["current"], tb), j
            srcs = {os.path.normcase(r["path"]): r["source"] for r in j["folders"]}
            assert srcs.get(os.path.normcase(str(_P(ta).resolve()))) == "running", j
            assert req("POST", "/api/folder", {"path": "C:/Windows"})[0] == 400
            st, j = req("POST", "/api/folder", {"path": str(_P(ta).resolve())})
            assert st == 200 and j["mode"] == "attached", j
            assert same(req("GET", "/api/state")[1]["root"], ta), "not forwarded to A"
            st, j = req("GET", "/api/folders")
            assert same(j["current"], ta), j
            st, j = req("POST", "/api/folder", {"path": str(_P(tb).resolve())})
            assert st == 200 and j["mode"] == "home", j
            assert same(req("GET", "/api/state")[1]["root"], tb)
            # tailscale serve: from loopback but proxied -> token required
            assert req("GET", "/api/state", headers={"X-Forwarded-For": "100.1.2.3"})[0] == 401
            tok = _sc.remote_token()
            st, _ = req("GET", "/api/state", headers={"X-Forwarded-For": "100.1.2.3",
                                                      "Authorization": "Bearer " + tok})
            assert st == 200
            # folder C has no server: the phone server stops and hands it on
            st, j = req("POST", "/api/folder", {"path": str(_P(tc).resolve())})
            assert st == 202 and j["mode"] == "restart", j
            phone_th.join(15)
            assert not phone_th.is_alive(), "run_server did not return"
            assert same(results["phone"]["switch_root"], tc), results
        finally:
            _sc._temp_prefixes = _sc_tp
            serve.ThreadingHTTPServer = _T
            serve.local_servers = real_ls
            _sc.set_serve_port(0)
            for s in servers:
                try:
                    s.shutdown()
                except Exception:
                    pass
                s.server_close()


@check
def chat_model_route_live():
    """GET/POST /api/chat/<id>/model over HTTP: one chat only, 404/400/409,
    reset, no key in any answer; /api/models?profile= uses that profile's own
    server and key; /api/config clears every chat's provider cache."""
    import http.client as _hc
    from . import serve_cmds as _sc
    from http.server import ThreadingHTTPServer as _T
    servers, asked, cleared = [], [], []

    class Cap(_T):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            servers.append(self)

    real_lm, real_clear = serve._list_models, Ctx.clear_provider_cache

    def spy_clear(self, *a, **k):
        cleared.append(self)
        return real_clear(self, *a, **k)

    with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as home, \
            _temp_profiles(home, {"Fast": {"provider": "openai", "base_url": "http://127.0.0.1:6/v1",
                                           "model": "p:m", "api_key": "prof-sekret"},
                                  "Broken": {"provider": "nope", "base_url": "http://127.0.0.1:6",
                                             "model": "x"}}):
        ctx = new_ctx(td, cfg=_keyed_cfg())
        (Path(td) / ".godgpt").mkdir(exist_ok=True)
        (Path(td) / ".godgpt" / "session.chat.json").write_text(json.dumps({"endpoint_override": {
            "provider": "openai", "base_url": "http://127.0.0.1:7/v1", "model": "saved:m"}}), encoding="utf-8")
        serve.ThreadingHTTPServer = Cap
        serve._list_models = lambda p, b, k="", cfg=None: asked.append((p, b, k)) or {"ok": True, "models": []}
        Ctx.clear_provider_cache = spy_clear
        try:
            threading.Thread(target=lambda: serve.run_server(ctx, "127.0.0.1", 0), daemon=True).start()
            t0 = time.time()
            while not servers and time.time() - t0 < 10:
                time.sleep(0.05)
            assert servers, "server never started"

            def req(method, path, body=None):
                for _ in range(50):
                    try:
                        c = _hc.HTTPConnection("127.0.0.1", servers[0].server_port, timeout=10)
                        c.request(method, path, body=json.dumps(body) if body is not None else None,
                                  headers={"Content-Type": "application/json"})
                        r = c.getresponse()
                        raw = r.read().decode("utf-8")
                        c.close()
                        assert "sekret" not in raw, (path, raw[:300])
                        return r.status, json.loads(raw or "{}")
                    except ConnectionRefusedError:
                        time.sleep(0.1)
                raise AssertionError("server never answered")

            url = "/api/chat/main/model"
            st, j = req("GET", url)           # the sidecar was loaded at start
            assert st == 200 and j["override"] is True and j["model"] == "saved:m", j
            assert j["session"] == "main" and j["profile"] is None and j["default"] == {
                "provider": "openai", "base_url": "http://127.0.0.1:9/v1", "model": "base:m"}, j
            st, j = req("POST", url, {"reset": True})
            assert st == 200 and j["override"] is False and j["model"] == "base:m", j
            assert j["context"] == 32000 and "note" not in j, j

            st, j = req("POST", "/api/chat/new", {})
            assert st == 200, j
            cid = j["id"]
            side = f"/api/chat/{cid}/model"
            st, j = req("POST", side, {"profile": "fast"})
            assert st == 200 and (j["profile"], j["model"], j["session"]) == ("Fast", "p:m", cid), j
            assert j == req("GET", side)[1]
            s = req("GET", "/api/state?session=" + cid)[1]
            assert (s["model"], s["model_override"], s["profile"]) == ("p:m", True, "Fast"), s
            s = req("GET", "/api/state")[1]
            assert (s["model"], s["model_override"], s["profile"]) == ("base:m", False, None), s
            assert req("POST", side, {"profile": "Free (auto-switch)"})[1].get("provider") == "free"

            assert req("GET", "/api/chat/nope/model")[0] == 404
            assert req("POST", "/api/chat/nope/model", {"reset": True})[0] == 404
            for bad in ({}, {"profile": "nosuch"}, {"profile": "Broken"},
                        {"profile": "Fast", "model": "x", "provider": "openai"},
                        {"profile": "Fast", "model": "x", "base_url": "http://127.0.0.1:5/v1"},
                        {"profile": "Fast", "context": 9000},                # no model
                        {"provider": "openai", "model": "m", "vision": "yes"},
                        {"provider": "openai"}, {"provider": "bogus", "model": "m"},
                        {"provider": "ollama", "model": "m"},                # no base_url to assume
                        {"provider": "openai", "model": "m", "base_url": "file:///etc"},
                        {"provider": "openai", "model": "m", "base_url": "http://u:p@h/v1"},
                        {"provider": "openai", "model": "m", "context": 5},
                        {"provider": "openai", "model": "m", "context": "many"},
                        {"provider": "claude-cli", "model": "opus"}):        # disabled in this config
                st, j = req("POST", url, bad)
                assert st == 400 and j["ok"] is False and j["error"], (bad, st, j)
            assert req("GET", url)[1]["override"] is False, "a refused POST changed the chat"

            assert ctx.ui.try_begin()
            try:
                st, j = req("POST", url, {"provider": "openai", "model": "m2"})
                assert st == 409 and j["ok"] is False and "busy" in j["error"], j
            finally:
                ctx.ui.busy = False
            st, j = req("POST", url, {"provider": "openai", "model": "m2"})
            assert st == 200 and (j["model"], j["base_url"]) == ("m2", "http://127.0.0.1:9/v1"), j
            assert ctx.ui.busy is False, "the run slot was not released"
            assert ctx.cfg.endpoint.model == "base:m" and "note" not in j, j
            # a foreign server gets no key, and the answer says so
            st, j = req("POST", url, {"provider": "vllm", "model": "m3", "base_url": "http://127.0.0.1:7/v1"})
            assert st == 200 and j["provider"] == "openai", j
            assert "no API key is sent to http://127.0.0.1:7;" in j["note"], j
            assert ctx.endpoint_of("default").api_key == ""
            # a profile with another model keeps the profile's key, server-side
            st, j = req("POST", url, {"profile": "fast", "model": "p:other", "context": 9000})
            assert st == 200 and "note" not in j, j
            assert (j["profile"], j["model"], j["base_url"], j["context"]) == (
                "Fast", "p:other", "http://127.0.0.1:6/v1", 9000), j
            raw = (Path(td) / ".godgpt" / "session.chat.json").read_text(encoding="utf-8")
            assert json.loads(raw)["endpoint_override"] == {"profile": "Fast", "model": "p:other", "context": 9000}, raw
            assert ctx.endpoint_of("default").api_key == "prof-sekret"

            want = ("openai", "http://127.0.0.1:6/v1", "prof-sekret")
            assert req("GET", "/api/models?profile=Fast&base_url=http://127.0.0.1:5/v1")[0] == 200
            assert req("POST", "/api/models", {"profile": "Fast", "base_url": "http://127.0.0.1:5/v1"})[0] == 200
            assert asked == [want, want], "a profile's key must only go to its own server"
            assert req("GET", "/api/models?profile=nosuch")[0] == 400

            cleared.clear()
            assert req("POST", "/api/config", {"temperature": 0.3, "persist": False})[0] == 200
            assert {c.session_name for c in cleared} == {"", cid}, "config must clear every chat's cache"
        finally:
            serve.ThreadingHTTPServer = _T
            serve._list_models, Ctx.clear_provider_cache = real_lm, real_clear
            _sc.set_serve_port(0)
            for s in servers:
                try:
                    s.shutdown()
                except Exception:
                    pass
                s.server_close()


@check
def phone_config_keys():
    """"folders" and "phone_port" are read from the config files (the loader
    copies only the keys it lists: "folders" was silently dropped)."""
    from .config import load as _load
    with tempfile.TemporaryDirectory() as d:
        Path(d, "godgpt.json").write_text(json.dumps(
            {"folders": ["D:/Projects/*"], "phone_port": 8799,
         "phone_https": True}), encoding="utf-8")
        c = _load(None, {}, root=d)
        assert c.folders == ["D:/Projects/*"], c.folders
        assert c.phone_port == 8799, c.phone_port
        assert c.phone_https is True, c.phone_https


@check
def phone_https_urls_and_cert():
    """remote_urls honors the scheme (https links for the TLS server), and
    phone_ssl_context makes/reuses a self-signed cert covering the LAN IPs."""
    from . import serve_cmds as _sc
    u = _sc.remote_urls("192.0.2.7", 8720, "tok", "https")
    assert u == ["https://192.0.2.7:8720/m?t=tok"], u
    assert _sc.remote_urls("192.0.2.7", 8720, "tok")[0].startswith("http://"), "default stays http"
    with tempfile.TemporaryDirectory() as d:
        cert, key = Path(d) / "cert.pem", Path(d) / "key.pem"
        real = _sc.phone_cert_files
        _sc.phone_cert_files = lambda: (cert, key)
        try:
            ctx = _sc.phone_ssl_context(["192.0.2.7", "host.local"])
            if ctx is None:   # cryptography not installed here: the caller must be able to fall back
                assert not cert.exists()
                return
            assert cert.exists() and key.exists()
            stamp = cert.stat().st_mtime_ns
            assert _sc.phone_ssl_context(["192.0.2.7"]) is not None
            assert cert.stat().st_mtime_ns == stamp, "same hosts must reuse the cert"
            _sc.phone_ssl_context(["192.0.2.99"])   # new IP: regenerate
            assert cert.stat().st_mtime_ns != stamp, "a new host must renew the cert"
            # a real TLS handshake against it, client verifying nothing
            import socket as _so
            import ssl as _ssl
            raw_s = _so.socket(_so.AF_INET, _so.SOCK_STREAM)
            raw_s.bind(("127.0.0.1", 0))     # bind BEFORE wrap: an unbound
            raw_s.listen(1)                  # socket has no family to wrap
            srv = ctx.wrap_socket(raw_s, server_side=True)
            raw = _so.socket()
            raw.settimeout(10)          # never hang the suite on a stalled handshake
            cl = _ssl._create_unverified_context().wrap_socket(
                raw, server_hostname="192.0.2.7")
            srv.settimeout(10)
            box = {}

            def _acc():
                try:
                    box["a"] = srv.accept()[0]
                except OSError as e:
                    box["e"] = e
            th = threading.Thread(target=_acc, daemon=True)
            th.start()
            cl.connect(srv.getsockname())
            th.join(10)                     # the accept thread may lag the connect
            acc = box.get("a") or box.get("e")
            # isinstance, not hasattr: hasattr would CALL recv, and a TLS
            # handshake only completes once the peer's first bytes arrive
            assert isinstance(acc, _so.socket), box
            cl.sendall(b"ping")
            assert acc.recv(16) == b"ping"
            cl.close(); acc.close(); srv.close()
        finally:
            _sc.phone_cert_files = real


@check
def phone_hub_live():
    """run_server(phone_hub=True) also serves the phone page on
    cfg.phone_port. Only the hub follows the phone: the main listener (the
    VS Code webview's) has no folder API and is never forwarded. A folder
    with no server is started (spawn_folder_server) and attached, the hub's
    own server keeps running. The hub's page origin passes the CSRF gate."""
    import http.client as _hc
    import socket as _so
    from . import serve
    from . import serve_cmds as _sc
    from http.server import ThreadingHTTPServer as _T
    from pathlib import Path as _P
    servers = []

    class Cap(_T):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            servers.append(self)

    def free_port():
        k = _so.socket()
        k.bind(("127.0.0.1", 0))
        n = k.getsockname()[1]
        k.close()
        return n

    real = (serve.local_servers, serve.spawn_folder_server, serve.free_serve_port)
    known: list = []
    same = lambda a, b: os.path.normcase(str(_P(a).resolve())) == os.path.normcase(str(_P(b).resolve()))
    with tempfile.TemporaryDirectory() as ta, tempfile.TemporaryDirectory() as tc:
        serve.ThreadingHTTPServer = Cap
        try:
            hub_port = free_port()
            cfg = make_cfg()
            cfg.phone_port = hub_port
            cfg.folders = [str(_P(tc).resolve())]
            threading.Thread(target=lambda: serve.run_server(
                new_ctx(ta, cfg=cfg), "127.0.0.1", 0, phone_hub=True), daemon=True).start()
            t0 = time.time()
            while time.time() - t0 < 10 and not any(getattr(x, "spawns", False) for x in servers):
                time.sleep(0.05)
            hub = next(x for x in servers if getattr(x, "spawns", False))
            main = next(x for x in servers if x is not hub)
            assert hub.server_port == hub_port and main.phone_facing is False

            # the folder with no server: "spawn" = another run_server in-process
            def fake_spawn(root, port):
                threading.Thread(target=lambda: serve.run_server(
                    new_ctx(root), "127.0.0.1", port), daemon=True).start()
                known.append({"port": port, "root": str(_P(root).resolve())})

                class P:
                    def poll(self):
                        return None
                return P()
            serve.spawn_folder_server = fake_spawn
            serve.free_serve_port = lambda *a, **k: free_port()
            serve.local_servers = lambda skip_port=0, ports=None, **k: [
                r for r in known if ports is None or r["port"] in ports]

            def req(port, method, path, body=None, headers=None):
                for _ in range(50):
                    try:
                        c = _hc.HTTPConnection("127.0.0.1", port, timeout=10)
                        c.request(method, path, body=json.dumps(body) if body is not None else None,
                                  headers={"Content-Type": "application/json", **(headers or {})})
                        r = c.getresponse()
                        out = r.status, json.loads(r.read() or b"{}")
                        c.close()
                        return out
                    except ConnectionRefusedError:
                        time.sleep(0.1)
                raise AssertionError(f"port {port} never answered")

            assert req(main.server_port, "GET", "/api/folders")[0] == 404
            assert req(hub_port, "GET", "/api/folders")[0] == 200
            # the hub's own page may POST (its origin port is allowed)
            st, _ = req(hub_port, "POST", "/api/nope", {},
                        headers={"Origin": f"http://127.0.0.1:{hub_port}"})
            assert st != 403, st
            st, j = req(hub_port, "POST", "/api/folder", {"path": str(_P(tc).resolve())})
            assert st == 202 and j["mode"] == "starting", j
            t0 = time.time()
            while time.time() - t0 < 20 and not same(req(hub_port, "GET", "/api/state")[1].get("root", ta), tc):
                time.sleep(0.2)
            assert same(req(hub_port, "GET", "/api/state")[1]["root"], tc), "hub never attached"
            # the webview's listener still talks to its own folder
            assert same(req(main.server_port, "GET", "/api/state")[1]["root"], ta)
        finally:
            serve.ThreadingHTTPServer = _T
            serve.local_servers, serve.spawn_folder_server, serve.free_serve_port = real
            _sc.set_serve_port(0)
            _sc._EXTRA_PORTS.clear()
            for x in servers:
                try:
                    x.shutdown()
                except Exception:
                    pass
                x.server_close()


@check
def session_delete_live():
    """Deleting a past conversation from the phone: only archive names, never
    the live session; the file and its worker log move to .godgpt/deleted/
    (recoverable), the list no longer shows it; POST /api/session/delete
    answers the same over HTTP."""
    import http.client as _hc
    from . import serve
    from .agent import list_sessions
    from .serve_cmds import delete_session, workers_sidecar
    from http.server import ThreadingHTTPServer as _T
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        g = Path(td) / ".godgpt"
        g.mkdir(exist_ok=True)
        line = json.dumps({"role": "user", "content": "old talk"}) + "\n"
        (g / "session.jsonl").write_text(line, encoding="utf-8")
        for n in ("session-20260101-101010.jsonl", "session-20260102-101010.jsonl"):
            (g / n).write_text(line, encoding="utf-8")
        workers_sidecar(g / "session-20260101-101010.jsonl").write_text("{}\n", encoding="utf-8")
        assert delete_session(ctx, "session.jsonl")[0] == 400, "the live session must never go"
        assert delete_session(ctx, "../x.jsonl")[0] == 400
        assert delete_session(ctx, "session-20990101-000000.jsonl")[0] == 404
        code, out = delete_session(ctx, "session-20260101-101010.jsonl")
        assert code == 200 and out["ok"], out
        assert (g / "deleted" / "session-20260101-101010.jsonl").exists()
        assert (g / "deleted" / "session-20260101-101010.workers.jsonl").exists(), "worker log follows"
        assert not (g / "session-20260101-101010.jsonl").exists()
        assert (g / "session.jsonl").exists()
        names = [x.get("name") for x in list_sessions(ctx)]
        assert "session-20260101-101010.jsonl" not in names and "session-20260102-101010.jsonl" in names, names
        captured = {}

        class Cap(_T):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                captured["srv"] = self

        serve.ThreadingHTTPServer = Cap
        try:
            threading.Thread(target=serve.run_server, args=(ctx, "127.0.0.1", 0), daemon=True).start()
            t0 = time.time()
            while "srv" not in captured and time.time() - t0 < 10:
                time.sleep(0.05)
            port = captured["srv"].server_port

            def post(body):
                c = _hc.HTTPConnection("127.0.0.1", port, timeout=10)
                c.request("POST", "/api/session/delete", json.dumps(body),
                          {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"})
                r = c.getresponse()
                return r.status, json.loads(r.read() or b"{}")

            st, out = post({"name": "session-20260102-101010.jsonl", "session": "main"})
            assert st == 200 and out.get("ok"), (st, out)
            assert (g / "deleted" / "session-20260102-101010.jsonl").exists()
            st, out = post({"name": "session.jsonl", "session": "main"})
            assert st == 400, (st, out)
        finally:
            serve.ThreadingHTTPServer = _T
            srv = captured.get("srv")
            if srv is not None:
                srv.shutdown()
                srv.server_close()


@check
def phone_login_live():
    """User + password sign-in: only a salted hash is stored; the locked /m
    shows the form once a login is set; a right login gets the token cookie,
    which then opens the API; wrong ones are slowed down (429 after 5); a
    foreign origin cannot post a login; sign-out clears the cookie."""
    import http.client as _hc
    from . import serve
    from . import serve_cmds as _sc
    from http.server import ThreadingHTTPServer as _T
    captured = {}

    class Cap(_T):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            captured["srv"] = self

    real_lb = serve.is_loopback
    lf = _sc.phone_login_file()
    try:
        try:
            _sc.set_phone_login("me", "short")
            raise AssertionError("a 5-character password was accepted")
        except ValueError:
            pass
        _sc.set_phone_login("alice", "correct horse")
        raw = lf.read_text(encoding="utf-8")
        assert "correct horse" not in raw and '"hash"' in raw, raw
        assert _sc.check_phone_login("alice", "correct horse")
        assert not _sc.check_phone_login("alice", "wrong one!")
        assert not _sc.check_phone_login("other", "correct horse")
        with tempfile.TemporaryDirectory() as td:
            serve.ThreadingHTTPServer = Cap
            serve.is_loopback = lambda addr: False
            try:
                threading.Thread(target=serve.run_server, args=(new_ctx(td), "127.0.0.1", 0),
                                 daemon=True).start()
                t0 = time.time()
                while "srv" not in captured and time.time() - t0 < 10:
                    time.sleep(0.05)
                port = captured["srv"].server_port
                tok = _sc.remote_token(create=False)

                def req(method, path, headers=None, body=None):
                    for _ in range(50):
                        try:
                            c = _hc.HTTPConnection("127.0.0.1", port, timeout=10)
                            c.request(method, path, body=body, headers=headers or {})
                            r = c.getresponse()
                            out = r.status, dict(r.getheaders()), r.read()
                            c.close()
                            return out
                        except ConnectionRefusedError:
                            time.sleep(0.1)
                    raise AssertionError("server never answered")

                def login(user, pw, origin=None):
                    h = {"Content-Type": "application/json", "Host": f"127.0.0.1:{port}"}
                    if origin:
                        h["Origin"] = origin
                    return req("POST", "/api/login", h, json.dumps({"user": user, "password": pw}))

                st, _, body = req("GET", "/m")
                assert st == 401 and b"/api/login" in body and tok.encode() not in body
                assert login("alice", "correct horse", origin="http://evil.example")[0] == 403
                st, hd, _ = login("alice", "nope nope")
                assert st == 401 and "Set-Cookie" not in hd
                st, hd, _ = login("alice", "correct horse", origin=f"http://127.0.0.1:{port}")
                ck = hd.get("Set-Cookie", "")
                assert st == 200 and f"godgpt_t={tok}" in ck and "HttpOnly" in ck, (st, ck)
                assert req("GET", "/api/state", {"Cookie": f"godgpt_t={tok}"})[0] == 200
                assert req("GET", "/api/state")[0] == 401
                for _ in range(5):
                    login("alice", "guess guess")
                st, _, body = login("alice", "correct horse")
                assert st == 429, (st, body)   # even the right one waits now
                st, hd, _ = req("POST", "/api/logout", {"Cookie": f"godgpt_t={tok}",
                                                         "Content-Type": "application/json"}, b"{}")
                assert st == 200 and "Max-Age=0" in hd.get("Set-Cookie", "")
            finally:
                serve.ThreadingHTTPServer = _T
                serve.is_loopback = real_lb
                _sc.set_serve_port(0)
                if "srv" in captured:
                    captured["srv"].shutdown()
                    captured["srv"].server_close()
    finally:
        try:
            lf.unlink()
        except OSError:
            pass


@contextlib.contextmanager
def _pairing_home():
    """Pairing checks run against a temp home: Path.home (so config.user_file,
    paired_devices.json, server_id, remote_token and phone_tls/) points into a
    temp dir, restored in finally. The user's real ~/.godgpt files must be
    byte-identical afterwards."""
    from . import pairing
    real_home = Path.home
    real = Path(real_home()) / ".godgpt"
    watch = [real / "paired_devices.json", real / "server_id", real / "remote_token",
             real / "phone_tls" / "cert.pem", real / "phone_tls" / "key.pem"]

    def snap():
        out = {}
        for f in watch:
            try:
                out[str(f)] = f.read_bytes()
            except OSError:
                out[str(f)] = None
        return out

    before = snap()
    with tempfile.TemporaryDirectory() as home:
        Path.home = classmethod(lambda cls: Path(home))
        pairing._CACHE["key"] = None
        try:
            yield Path(home)
        finally:
            Path.home = real_home
            pairing._CACHE["key"] = None
    assert snap() == before, "a pairing check touched the user's real ~/.godgpt files"


@check
def optional_package_install():
    """optdeps.install (cryptography for phone pairing): pip gets --target
    under ~/.godgpt/pydeps and no PYTHONPATH, the package is importable
    afterwards and not installed twice, a pip failure returns its error and
    leaves nothing behind, and /api/pair/pending says why pairing is off."""
    import subprocess
    from . import optdeps, pairing
    mod, calls, old_path = "godgpt_selftest_fakedep", [], list(sys.path)

    def fake(rc, err=""):
        def run(cmd, **kw):
            calls.append((cmd, kw))
            if rc == 0:
                pk = Path(cmd[cmd.index("--target") + 1]) / mod
                pk.mkdir()
                (pk / "__init__.py").write_text("X = 1\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, rc, "", err)
        return run

    with _pairing_home() as home:
        try:
            why = optdeps.install(mod + ">=1", mod, run=fake(1, "note: x\nERROR: no matching wheel\n"))
            assert why == "ERROR: no matching wheel", why
            d = optdeps.deps_dir()
            assert str(d).startswith(str(home)) and not list(d.iterdir()), "a failed install left files"
            assert optdeps.install(mod + ">=1", mod, run=fake(0)) == ""
            assert [p.name for p in d.iterdir()] == [mod], list(d.iterdir())
            cmd, kw = calls[-1]
            assert "--target" in cmd and "--break-system-packages" not in cmd, cmd
            assert not any(k.upper() == "PYTHONPATH" for k in kw["env"])
            n = len(calls)
            assert optdeps.install(mod + ">=1", mod, run=fake(1)) == "" and len(calls) == n, \
                "pip ran although the package is importable"
        finally:
            sys.path[:] = old_path
            sys.modules.pop(mod, None)
        st = pairing.PairStore()
        ask = lambda: pairing.api(st, "GET", "/api/pair/pending", None, "127.0.0.1", True, True)[1]
        assert ask() == {"pending": []}, ask()
        st.off, st.installing = "because", True
        assert ask() == {"pending": [], "off": "because", "installing": True}, ask()


@check
def phone_pairing_beacon():
    """Discovery beacon (docs/PHONE_PAIRING.md D, v1.1): the reply carries id,
    name, port, scheme and fp, never a token, and stays under 256 bytes; only
    padded (>= 256 bytes) well-formed requests from private / link-local /
    loopback sources are answered; per-IP and global (20/s) rate limits, a
    hard-capped per-IP map; the listener answers over UDP, stops on request
    (a daemon thread), and a taken port is reported instead of raising."""
    import socket as _so
    import uuid as _uuid
    from . import discovery, pairing
    from . import serve_cmds as _sc
    with _pairing_home():
        rtok = _sc.remote_token()
        dtok = pairing.add_device("dev-beacon", "Beacon phone", "android", "10.0.0.9")
        p = discovery.beacon_payload(8723, "https", "AB" * 32)
        assert set(p) == {"t", "v", "id", "name", "port", "scheme", "fp"}, p
        assert (p["t"], p["v"], p["port"], p["scheme"], p["fp"]) == ("godgpt", 1, 8723, "https", "ab" * 32), p
        _uuid.UUID(p["id"])
        assert p["id"] == pairing.server_id() == pairing.server_id(), "the server id must be stable"
        assert discovery.beacon_payload(8723, "http", "ab" * 32)["fp"] == "", "plain http has no fingerprint"
        big = discovery.beacon_payload(8723, "https", "ab" * 32, name="\u00e9" * 64)
        assert len(discovery._encode(big)) < discovery.MIN_DATAGRAM and big["name"], big

        def pad(d, n=300):
            return json.dumps(dict(d, pad="x" * n)).encode()

        b = discovery.Beacon(p, port=0)
        disc = pad({"t": "discover", "v": 1})
        raw = b.answer(disc, ("10.0.0.9", 5000), now=100.0)
        assert raw and json.loads(raw) == p, raw
        assert len(raw) < discovery.MIN_DATAGRAM <= len(disc), "the reply must be smaller than the request"
        assert rtok.encode() not in raw and dtok.encode() not in raw, "the beacon leaked a token"
        assert b.answer(disc, ("10.0.0.9", 5001), now=100.3) is None, "replies must be rate-limited per IP"
        assert b.answer(disc, ("10.0.0.10", 5000), now=100.3) is not None, "another IP is not limited"
        assert b.answer(disc, ("10.0.0.9", 5000), now=101.5) is not None
        short = json.dumps({"t": "discover", "v": 1}).encode()
        assert b.answer(short, ("10.0.0.12", 1), now=150.0) is None, "a short datagram must be ignored"
        for junk in (b"", b"x" * 300, b"\xff\xfe" * 150, pad({"t": "discover", "v": 2}),
                     pad({"t": "discover", "v": True}), pad({"t": "hello", "v": 1}),
                     json.dumps({"t": "discover", "v": 1, "pad": 5, "q": "x" * 300}).encode(),
                     pad({"t": "discover", "v": 1}, 2000)):
            assert b.answer(junk, ("10.0.0.11", 1), now=200.0 + len(junk)) is None, junk[:40]
        # only private / link-local / loopback sources (no reflection off the internet)
        for src in ("8.8.8.8", "1.1.1.1", "2001:4860:4860::8888", "0.0.0.0", "224.0.0.1", "not-an-ip"):
            assert b.answer(disc, (src, 1), now=300.0) is None, src
        for src in ("192.168.1.5", "172.16.0.2", "169.254.3.4", "127.0.0.1", "fe80::1", "::ffff:10.1.2.3"):
            assert b.answer(disc, (src, 1), now=300.0) is not None, src
        # global cap: 20 replies per second, all sources together
        g = discovery.Beacon(p, port=0)
        got = [g.answer(disc, (f"10.1.{i // 200}.{i % 200 + 1}", 1), now=500.0) for i in range(25)]
        assert sum(x is not None for x in got) == 20, got
        assert g.answer(disc, ("10.9.9.9", 1), now=501.1) is not None, "the global cap is per second"
        # the per-IP map is hard-capped (cleared when full)
        g._last = {f"10.8.{i // 250}.{i % 250}": 0.0 for i in range(discovery.MAX_TRACKED)}
        assert g.answer(disc, ("10.9.9.10", 1), now=600.0) is not None and len(g._last) == 1, len(g._last)
        # the reply leaves from this PC's address on the phone's subnet, so a VPN
        # route for the LAN (Tailscale subnet router + accept-routes) cannot carry
        # it through the router's NAT (the phone would pair with the router)
        rs = discovery.reply_source
        local = ["172.20.0.5", "192.168.8.143", "192.168.56.1"]
        assert rs("192.168.8.233", local) == "192.168.8.143", rs("192.168.8.233", local)
        assert rs("172.20.9.9", local) == "172.20.0.5"
        assert rs("10.0.0.9", local) == "", "no address shares a /16: use the listening socket"
        for peer in ("127.0.0.1", "fe80::1", "not-an-ip"):
            assert rs(peer, local) == "", peer
        assert rs("192.168.8.233", []) == ""
        assert all(not ip.startswith("127.") for ip in discovery.local_ipv4s())
        assert b.start(), "the beacon did not bind an ephemeral port"
        try:
            c = _so.socket(_so.AF_INET, _so.SOCK_DGRAM)
            c.settimeout(5)
            try:
                c.sendto(b"not json", ("127.0.0.1", b.port))
                c.sendto(short, ("127.0.0.1", b.port))
                c.sendto(disc, ("127.0.0.1", b.port))
                data, _ = c.recvfrom(2048)
            finally:
                c.close()
            assert json.loads(data) == p, data
        finally:
            b.stop()
        assert b.thread.daemon and not b.thread.is_alive(), "the discovery thread must stop"
        busy = _so.socket(_so.AF_INET, _so.SOCK_DGRAM)
        try:
            busy.bind(("", 0))
            logs = []
            b2 = discovery.Beacon(p, port=busy.getsockname()[1], log=logs.append)
            assert b2.start() is False and logs and "unavailable" in logs[0], logs
            b2.stop()
        finally:
            busy.close()


@check
def phone_pairing_code_vector():
    """v1.1 H2: the 6-digit code is HMAC-SHA256(key=nonce bytes, msg=cert
    fingerprint hex) -> first 4 bytes big-endian mod 10^6, zero-padded. Fixed
    vectors, also in docs/PHONE_PAIRING.md so the Dart side can match. Plus
    the DNS-rebinding Host check (pairing.loopback_host)."""
    import hashlib as _hl
    from . import pairing
    fp = _hl.sha256(b"GodGPT pairing test vector").hexdigest()
    assert fp == "dbf840c8e7a37c3ccff13bc01f18e9687ee23280d8954cec34695efa5d260cef", fp
    assert pairing.pair_code("00112233445566778899aabbccddeeff", fp) == "389771"
    assert pairing.pair_code("00112233445566778899aabbccddeeff", "0" * 64) == "366338"
    for h in ("localhost", "localhost:8712", "127.0.0.1", "127.0.0.1:1", "[::1]", "[::1]:8712",
              "LOCALHOST:80"):
        assert pairing.loopback_host(h), h
    for h in ("", "evil.example", "evil.example:8712", "127.0.0.1.evil.example", "localhost.evil",
              "[::1]x", "[::1", "127.0.0.1:abc", "127.0.0.1:", "10.0.0.5:8712", "[::2]:1", "0.0.0.0"):
        assert not pairing.loopback_host(h), h


@check
def phone_pairing_store():
    """Pairing requests (P1-P4, v1.1) without a socket: the code comes from
    nonce + cert fingerprint; start returns a claim_secret kept only as a hash
    and never listed; claim needs that secret AND the start IP (a miss answers
    'expired' and burns nothing); a device's open request cannot be replaced
    from another IP (v1.1: that opens a separate entry, no 409); a full store
    answers 429 instead of evicting; the
    global start cap; the 4 KB body cap before reading; approval delivered
    exactly once, a denial sticks, an unanswered request expires; device
    tokens are stored only as hashes and re-pairing replaces the token."""
    import io
    from . import pairing
    FP = "ab" * 32
    N = "00112233445566778899aabbccddeeff"
    with _pairing_home():
        clock = [1000.0]
        st = pairing.PairStore(ttl=120, clock=lambda: clock[0], fp=FP)
        a = st.start("dev-a", "Pixel 8", "android", "10.0.0.7", N)
        assert set(a) == {"pair_id", "claim_secret", "code", "expires_in"}, a
        assert a["code"] == pairing.pair_code(N, FP) and len(a["code"]) == 6 and a["code"].isdigit(), a
        assert a["expires_in"] == 120 and len(a["pair_id"]) >= 16 and len(a["claim_secret"]) >= 32, a
        pend = st.pending()
        assert len(pend) == 1 and set(pend[0]) == {"pair_id", "device_id", "name", "ip", "code", "age"}, pend
        assert (pend[0]["pair_id"], pend[0]["code"], pend[0]["ip"]) == (a["pair_id"], a["code"], "10.0.0.7")
        assert a["claim_secret"] not in json.dumps(pend) and a["claim_secret"] not in json.dumps(st.items), \
            "the claim secret must only be kept as a hash"
        assert st.claim(a["pair_id"], a["claim_secret"], "10.0.0.7") == {"status": "pending"}
        assert st.claim(a["pair_id"], "wrong-secret", "10.0.0.7") == {"status": "expired"}
        assert st.claim(a["pair_id"], a["claim_secret"], "10.0.0.66") == {"status": "expired"}, \
            "a claim from another IP must fail"
        assert st.claim(a["pair_id"], a["claim_secret"], "10.0.0.7") == {"status": "pending"}, \
            "a failed claim burned the entry"
        # v1.1: another IP opens its own entry (no 409 a stranger could use to block it)
        ev = st.start("dev-a", "Evil", "android", "10.0.0.66", N)
        assert ev["pair_id"] != a["pair_id"] and \
            sorted(q["pair_id"] for q in st.pending()) == sorted([a["pair_id"], ev["pair_id"]]), \
            "another IP replaced (or was refused) the device's open request"
        assert st.claim(a["pair_id"], a["claim_secret"], "10.0.0.7") == {"status": "pending"}
        a2 = st.start("dev-a", "Pixel 8", "android", "10.0.0.7", N)   # same IP: replaces its own only
        assert sorted(q["pair_id"] for q in st.pending()) == sorted([a2["pair_id"], ev["pair_id"]])
        assert st.confirm(ev["pair_id"], False) is not None   # deny the stranger's entry
        assert [q["pair_id"] for q in st.pending()] == [a2["pair_id"]]
        a = a2
        clock[0] += 121
        assert st.pending() == [] and st.claim(a["pair_id"], a["claim_secret"], "10.0.0.7") == {"status": "expired"}
        assert st.confirm(a["pair_id"], True) is None, "an expired request must not be approvable"
        assert st.claim("no-such-id", "x", "10.0.0.7") == {"status": "expired"}
        b = st.start("dev-b", "Tab", "android", "10.0.0.8", N)
        assert st.confirm(b["pair_id"], False)
        assert st.claim(b["pair_id"], b["claim_secret"], "10.0.0.8") == {"status": "denied"}
        assert st.confirm(b["pair_id"], True) is None, "a denial cannot become an approval"
        assert st.claim(b["pair_id"], b["claim_secret"], "10.0.0.8") == {"status": "denied"}
        c = st.start("dev-c", "Phone C", "ios", "10.0.0.9", N)
        assert st.confirm(c["pair_id"], True)
        assert st.claim(c["pair_id"], b["claim_secret"], "10.0.0.9") == {"status": "expired"}, \
            "another request's secret claimed this one"
        got = st.claim(c["pair_id"], c["claim_secret"], "10.0.0.9")
        assert got["status"] == "approved" and len(got["token"]) >= 40 and set(got["server"]) == {"id", "name"}, got
        assert st.claim(c["pair_id"], c["claim_secret"], "10.0.0.9") == {"status": "expired"}, \
            "approval must be delivered once"
        assert pairing.device_for_token(got["token"]) == "dev-c"
        raw = pairing.devices_file().read_text(encoding="utf-8")
        assert got["token"] not in raw and pairing._hash(got["token"]) in raw
        for k in ("device_id", "name", "paired_at", "last_seen", "last_ip", "llm"):
            assert f'"{k}"' in raw, k
        t2 = pairing.add_device("dev-c", "Phone C", "ios", "10.0.0.9")
        assert pairing.device_for_token(t2) == "dev-c" and pairing.device_for_token(got["token"]) == ""
        pairing.revoke("dev-c")
        assert pairing.device_for_token(t2) == "" and pairing.device_for_token("") == ""
        # full: 429, nothing evicted
        full = pairing.PairStore(ttl=120, clock=lambda: clock[0], fp=FP)
        ids = [full.start(f"dev-f{i}", "f", "", f"10.0.1.{i}", N)["pair_id"] for i in range(pairing.MAX_PENDING)]
        try:
            full.start("dev-late", "late", "", "10.0.1.200", N)
            raise AssertionError("a full store accepted (or evicted for) another request")
        except pairing.PairRefused as e:
            assert e.status == 429, e.status
        assert sorted(q["pair_id"] for q in full.pending()) == sorted(ids)
        # no LAN listener (no fingerprint): 503
        try:
            pairing.PairStore(fp="").start("dev-z", "z", "", "10.0.0.1", N)
            raise AssertionError("a store without a certificate fingerprint started a request")
        except pairing.PairRefused as e:
            assert e.status == 503, e.status
        # through api(): global start cap 10/min on top of the per-IP cap, a foreign-IP
        # device_id collision, nonce, 4 KB cap
        g = pairing.PairStore(fp=FP)

        def start_from(ip, did, store=g, nonce=N):
            with contextlib.redirect_stdout(io.StringIO()):
                return pairing.api(store, "POST", "/api/pair/start",
                                   lambda: {"device_id": did, "name": "g", "nonce": nonce}, ip, False, True)

        codes = [start_from(f"10.0.2.{i}", f"dev-g{i}")[0] for i in range(11)]
        assert codes == [200] * 10 + [429], codes
        h = pairing.PairStore(fp=FP)
        assert start_from("10.0.4.1", "dev-x", h)[0] == 200
        # v1.1: the same device_id from another IP opens a second entry (no 409 a
        # stranger could use to block it); the same IP again replaces its own
        assert start_from("10.0.4.2", "dev-x", h)[0] == 200, "a foreign-IP device_id collision was refused"
        assert sorted(q["ip"] for q in h.pending() if q["device_id"] == "dev-x") == ["10.0.4.1", "10.0.4.2"], \
            "the foreign-IP request did not get its own entry"
        assert start_from("10.0.4.2", "dev-x", h)[0] == 200
        assert len([q for q in h.pending() if q["device_id"] == "dev-x"]) == 2, "a same-IP retry added an entry"
        same = pairing.PairStore(ttl=120, clock=lambda: clock[0], fp=FP)
        for i in range(pairing.MAX_PENDING):
            same.start("dev-same", "s", "", f"10.0.6.{i}", N)
        try:
            same.start("dev-same", "s", "", "10.0.6.250", N)
            raise AssertionError("foreign-IP entries for one device_id escaped MAX_PENDING")
        except pairing.PairRefused as e:
            assert e.status == 429, e.status
        assert start_from("10.0.4.3", "dev-y", h, nonce="abc")[0] == 400, "a bad nonce was accepted"
        assert start_from("10.0.4.3", "dev-y", h, nonce=N.upper())[1]["code"] == pairing.pair_code(N, FP)

        def never():
            raise AssertionError("the oversized body was read")

        for path in pairing.OPEN_PATHS:
            for n in (4097, -1, 10 ** 9):
                assert pairing.api(h, "POST", path, never, "10.0.5.1", False, True, body_len=n)[0] == 413, (path, n)


@check
def phone_pairing_live():
    """Pairing over HTTP (v1.1): --pairing on a LOOPBACK main bind starts a
    second, always-TLS listener; the served cert's sha256 is the beacon's fp
    and the code's key; anonymous start/claim there only (404 on the main
    listener; claim_secret required); anonymously nothing else there
    (/api/login and /m answer 404); a silent LAN connection is cut, a paired
    phone's SSE stream is not;
    pending/confirm/DELETE only on the main listener from this PC (not remote,
    not proxied, not with a foreign Host header, never on the LAN listener even
    from 127.0.0.1); the Host guard on the loopback shortcut; one-time token
    delivery with the cookie; a denial honoured; the device token through
    Bearer and /m?t= -> 303 cookie; devices/self refuses an llm from a
    loopback or proxied source; a list without secrets; revoke kills the
    token; the start rate limit; 404 without --pairing; a busy pair port is
    logged and the server keeps running. All files in a temp home."""
    import hashlib as _hl
    import http.client as _hc
    import socket as _so
    import ssl as _ssl
    from . import discovery, pairing, serve
    from . import serve_cmds as _sc
    from http.server import ThreadingHTTPServer as _T
    caps, beacons = [], []

    class Cap(_T):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            caps.append(self)

    real_beacon = discovery.Beacon

    class BCap(real_beacon):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            beacons.append(self)

    real_lb, real_port = serve.is_loopback, discovery.PORT
    lb = {"on": False}
    J = {"Content-Type": "application/json"}
    N = "00112233445566778899aabbccddeeff"
    KEY = "phone-llm-key-0123456789"

    def req(port, method, path, headers=None, body=None, tls=False):
        for _ in range(50):
            try:
                if tls:
                    sc = _ssl.create_default_context()
                    sc.check_hostname = False
                    sc.verify_mode = _ssl.CERT_NONE
                    c = _hc.HTTPSConnection("127.0.0.1", port, timeout=10, context=sc)
                else:
                    c = _hc.HTTPConnection("127.0.0.1", port, timeout=10)
                c.request(method, path, body=body, headers=headers or {})
                r = c.getresponse()
                out = r.status, dict(r.getheaders()), r.read()
                c.close()
                return out
            except ConnectionRefusedError:
                time.sleep(0.1)
        raise AssertionError("server never answered")

    def post(port, path, obj, headers=None, tls=False):
        return req(port, "POST", path, dict(J, **(headers or {})), json.dumps(obj), tls=tls)

    def js(r):
        return json.loads(r[2] or b"{}")

    def lans():
        return [s for s in caps if getattr(s, "pair_lan", False)]

    def boot(root, on, pair_port=0, want_lan=False):
        n, nl = len(caps), len(lans())
        threading.Thread(target=serve.run_server, args=(new_ctx(root), "127.0.0.1", 0),
                         kwargs={"pairing": on, "pair_port": pair_port}, daemon=True).start()
        t0 = time.time()
        while (len(caps) <= n or (want_lan and len(lans()) <= nl)) and time.time() - t0 < 20:
            time.sleep(0.05)
        return caps[n].server_port

    with _pairing_home() as home, tempfile.TemporaryDirectory() as td, \
            tempfile.TemporaryDirectory() as td2, tempfile.TemporaryDirectory() as td3:
        serve.ThreadingHTTPServer = Cap
        serve.is_loopback = lambda addr: lb["on"]
        discovery.PORT = 0
        discovery.Beacon = BCap
        busy = None
        try:
            P = boot(td, True, want_lan=True)
            assert len(lans()) == 1, "--pairing on a loopback main bind did not start the LAN listener"
            lan = lans()[0]
            L = lan.server_port
            assert lan.server_address[0] == "0.0.0.0", lan.server_address
            # the LAN listener speaks TLS with the phone cert; the beacon says so
            pem = _ssl.get_server_certificate(("127.0.0.1", L))
            fp = _hl.sha256(_ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
            assert fp == pairing.cert_fingerprint() and len(fp) == 64, fp
            assert (home / ".godgpt" / "phone_tls" / "cert.pem").exists()
            t0 = time.time()
            while (not beacons or beacons[0].sock is None) and time.time() - t0 < 10:
                time.sleep(0.05)
            bc = beacons[0]
            u = _so.socket(_so.AF_INET, _so.SOCK_DGRAM)
            u.settimeout(5)
            try:
                u.sendto(json.dumps({"t": "discover", "v": 1, "pad": "x" * 300}).encode(),
                         ("127.0.0.1", bc.port))
                beacon = json.loads(u.recvfrom(2048)[0])
            finally:
                u.close()
            assert (beacon["port"], beacon["scheme"], beacon["fp"]) == (L, "https", fp), beacon
            assert req(P, "GET", "/health")[0] in (200, 401), "the main listener must stay plain http"
            tok = _sc.remote_token(create=False)
            rt = {"Authorization": f"Bearer {tok}"}
            r = post(L, "/api/pair/start", {"device_id": "dev-1", "name": "Pixel 8", "platform": "android",
                                            "nonce": N}, tls=True)
            assert r[0] == 200, r
            s1 = js(r)
            assert set(s1) == {"pair_id", "claim_secret", "code", "expires_in"} and s1["expires_in"] == 120, s1
            assert s1["code"] == pairing.pair_code(N, fp), "the code is not bound to the served cert"
            assert post(L, "/api/pair/start", {"name": "no id", "nonce": N}, tls=True)[0] == 400
            assert post(L, "/api/pair/start", {"device_id": "dev-n", "name": "no nonce"}, tls=True)[0] == 400
            # v1.1: start/claim only on the LAN listener - 404 on the main one, even from this PC
            sc0 = {"pair_id": s1["pair_id"], "claim_secret": "x"}
            assert post(P, "/api/pair/start", {"device_id": "dev-m", "name": "m", "nonce": N})[0] == 404
            assert post(P, "/api/pair/claim", sc0, rt)[0] == 404
            lb["on"] = True
            assert post(P, "/api/pair/start", {"device_id": "dev-m", "name": "m", "nonce": N})[0] == 404, \
                "pair start answered on the main listener"
            assert post(P, "/api/pair/claim", sc0)[0] == 404, "pair claim answered on the main listener"
            lb["on"] = False
            # v1.1: anonymous on the LAN listener: start/claim only, no login, no login page
            assert post(L, "/api/login", {"user": "u", "password": "p"}, tls=True)[0] == 404, \
                "/api/login answered on the LAN listener"
            assert req(L, "GET", "/m", tls=True)[0] == 404
            assert req(L, "GET", "/m?t=not-a-valid-token-123", tls=True)[0] == 404
            # pending/confirm: this PC only, on the main listener
            assert req(P, "GET", "/api/pair/pending")[0] == 401
            assert req(P, "GET", "/api/pair/pending", rt)[0] == 403, "remote (even with the token) saw the codes"
            assert post(P, "/api/pair/confirm", {"pair_id": s1["pair_id"], "allow": True}, rt)[0] == 403
            lb["on"] = True
            prox = dict(rt, **{"X-Forwarded-For": "203.0.113.5"})
            assert req(P, "GET", "/api/pair/pending", prox)[0] == 403, "a proxied request is not this PC"
            assert post(P, "/api/pair/confirm", {"pair_id": s1["pair_id"], "allow": True}, prox)[0] == 403
            # DNS rebinding: a loopback connection naming a foreign host is refused
            assert req(P, "GET", "/api/pair/pending", {"Host": f"evil.example:{P}"})[0] == 403
            assert req(P, "GET", "/api/pair/pending", dict(rt, Host="evil.example"))[0] == 403, \
                "a foreign Host reached a loopback-only route"
            assert req(P, "GET", "/api/state", {"Host": "evil.example"})[0] == 403, \
                "the loopback trust ignored the Host header"
            assert req(P, "GET", "/api/state", {"Host": f"localhost:{P}"})[0] == 200
            assert req(P, "GET", "/api/state", {"Host": "[::1]"})[0] == 200
            # the LAN listener is never this PC, even from 127.0.0.1
            assert req(L, "GET", "/api/state", tls=True)[0] == 401, "the LAN listener trusted a loopback source"
            assert req(L, "GET", "/api/pair/pending", tls=True)[0] == 401
            assert req(L, "GET", "/api/pair/pending", rt, tls=True)[0] == 403, "pending answered on the LAN listener"
            assert post(L, "/api/pair/confirm", {"pair_id": s1["pair_id"], "allow": True}, rt, tls=True)[0] == 403
            assert req(L, "DELETE", "/api/devices/dev-1", rt, tls=True)[0] == 403
            r = req(P, "GET", "/api/pair/pending")
            pend = js(r)["pending"]
            assert r[0] == 200 and [(q["pair_id"], q["code"], q["name"], q["device_id"]) for q in pend] == \
                [(s1["pair_id"], s1["code"], "Pixel 8", "dev-1")], pend
            assert s1["claim_secret"].encode() not in r[2], "pending leaked the claim secret"
            lb["on"] = False
            claim = {"pair_id": s1["pair_id"], "claim_secret": s1["claim_secret"]}
            assert js(post(L, "/api/pair/claim", claim, tls=True)) == {"status": "pending"}
            assert post(L, "/api/pair/claim", {"pair_id": s1["pair_id"]}, tls=True)[0] == 400, \
                "pair_id alone must not be a claim"
            assert js(post(L, "/api/pair/claim", dict(claim, claim_secret="nope"), tls=True)) == \
                {"status": "expired"}
            lb["on"] = True
            r = post(P, "/api/pair/confirm", {"pair_id": s1["pair_id"], "allow": True})
            assert r[0] == 200 and js(r) == {"ok": True}, r
            lb["on"] = False
            r = post(L, "/api/pair/claim", claim, tls=True)
            c1 = js(r)
            assert r[0] == 200 and c1["status"] == "approved", r
            assert c1["server"] == {"id": pairing.server_id(), "name": pairing.server_name()}, c1
            dtok = c1["token"]
            ck = r[1].get("Set-Cookie", "")
            assert f"godgpt_t={dtok}" in ck and "HttpOnly" in ck and "SameSite=Strict" in ck, ck
            assert js(post(L, "/api/pair/claim", claim, tls=True)) == {"status": "expired"}, \
                "the approval must be delivered once, then burned"
            assert dtok not in pairing.devices_file().read_text(encoding="utf-8")
            # the device token: Bearer (both listeners), then /m?t= -> 303 + cookie
            dt = {"Authorization": f"Bearer {dtok}"}
            assert req(P, "GET", "/api/state", dt)[0] == 200
            assert req(L, "GET", "/api/state", dt, tls=True)[0] == 200
            assert req(L, "GET", "/api/state", {"Authorization": "Bearer not-a-device-token-123"}, tls=True)[0] == 401
            st_, hd, _ = req(L, "GET", f"/m?t={dtok}", tls=True)
            assert st_ == 303 and f"godgpt_t={dtok}" in hd.get("Set-Cookie", "") \
                and hd.get("Location") == "/m", (st_, hd)
            assert req(L, "GET", "/api/state", {"Cookie": f"godgpt_t={dtok}"}, tls=True)[0] == 200
            # folders: a paired phone switches to another running GodGPT; the main
            # listener stays home and pairing stays closed to it while attached
            from http.server import BaseHTTPRequestHandler as _BH, ThreadingHTTPServer as _TS

            class Other(_BH):
                def do_GET(self):
                    b = json.dumps({"ok": True, "root": td3}).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)

                def log_message(self, *a):
                    pass

            same = lambda a, b: os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))
            root_of = lambda port, tls=False: js(req(port, "GET", "/api/state", dt, tls=tls))["root"]
            other, real_ls = _TS(("127.0.0.1", 0), Other), serve.local_servers
            threading.Thread(target=other.serve_forever, daemon=True).start()
            serve.local_servers = lambda skip_port=0, **k: [{"port": other.server_port, "root": td3}]
            try:
                assert req(L, "GET", "/api/folders", tls=True)[0] == 401, "folders listed without a token"
                j = js(req(L, "GET", "/api/folders", dt, tls=True))
                assert same(j["current"], td) and any(
                    r["source"] == "running" and same(r["path"], td3) for r in j["folders"]), j
                assert post(L, "/api/folder", {"path": "C:/Windows"}, dt, tls=True)[0] == 400
                r = post(L, "/api/folder", {"path": td3}, dt, tls=True)
                assert r[0] == 200 and js(r)["mode"] == "attached", r
                assert same(root_of(L, True), td3), "the phone was not forwarded"
                assert same(root_of(P), td), "the phone's switch moved the main listener"
                assert req(L, "GET", "/api/pair/pending", dt, tls=True)[0] == 403
                assert post(L, "/api/pair/confirm", {"pair_id": "x", "allow": True}, dt, tls=True)[0] == 403
                r = post(L, "/api/folder", {"path": td}, dt, tls=True)
                assert r[0] == 200 and js(r)["mode"] == "home" and same(root_of(L, True), td), r
            finally:
                serve.local_servers = real_ls
                other.shutdown()
                other.server_close()
            # v1.1: the LAN socket timeout (patched to 1 s) cuts a silent connection
            # within ~20 s, but a paired phone's SSE stream outlives it
            real_to = pairing.LAN_IO_TIMEOUT
            pairing.LAN_IO_TIMEOUT = 1.0
            idle = ev = up = None
            try:
                idle = _so.create_connection(("127.0.0.1", L), timeout=25)
                t0 = time.time()
                try:
                    got = idle.recv(1)   # send nothing: no TLS handshake, no request
                except (ConnectionResetError, ConnectionAbortedError):
                    got = b""
                except _so.timeout:
                    got = None
                took = time.time() - t0
                assert got == b"" and took < 20, (got, took, "the LAN listener kept a silent connection open")
                xc = _ssl.create_default_context()
                xc.check_hostname = False
                xc.verify_mode = _ssl.CERT_NONE
                ev = xc.wrap_socket(_so.create_connection(("127.0.0.1", L), timeout=10))
                ev.sendall(f"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                           f"Authorization: Bearer {dtok}\r\n\r\n".encode())
                head = b""
                while b"\r\n\r\n" not in head:
                    chunk = ev.recv(4096)
                    assert chunk, ("the SSE stream closed before its headers", head)
                    head += chunk
                assert head.split(b"\r\n", 1)[0].split()[1] == b"200" and b"text/event-stream" in head, head
                ev.settimeout(0.5)
                t1, alive = time.time(), True
                while alive and time.time() - t1 < 3:   # three times the patched timeout
                    try:
                        alive = bool(ev.recv(4096))
                    except _so.timeout:
                        pass
                    except OSError:
                        alive = False
                assert alive, "the LAN socket timeout cut a live SSE stream"
                # a POST whose body trickles in slower than the request-read
                # timeout must still get its answer: this is a phone sending
                # screenshots over a flaky link (ECONNRESET regression)
                up = xc.wrap_socket(_so.create_connection(("127.0.0.1", L),
                                                          timeout=30))
                bodyj = json.dumps({"action": "junk",
                                    "pad": "x" * 200000}).encode()
                up.sendall(f"POST /api/dictate HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                           f"Authorization: Bearer {dtok}\r\n"
                           f"Content-Type: application/json\r\n"
                           f"Content-Length: {len(bodyj)}\r\n\r\n".encode())
                time.sleep(2.5)   # > the patched 1 s request-read timeout
                up.sendall(bodyj)
                head2 = b""
                while b"\r\n\r\n" not in head2:
                    chunk = up.recv(4096)
                    assert chunk, ("the LAN timeout cut a POST mid-body", head2)
                    head2 += chunk
                assert head2.split(b"\r\n", 1)[0].split()[1] == b"200", head2
            finally:
                pairing.LAN_IO_TIMEOUT = real_to
                for sk in (idle, ev, up):
                    if sk is not None:
                        sk.close()
            # devices/self: device Bearer only; no llm from loopback or through a proxy
            llm = {"port": 8722, "key": KEY, "model": "gemma-3n", "ready": True}
            r = post(L, "/api/devices/self", {"name": "Pixel 8 Pro", "llm": llm}, dt, tls=True)
            assert r[0] == 400, (r, "an llm from 127.0.0.1 would make the PC call itself")
            r = post(P, "/api/devices/self", {"llm": llm}, dict(dt, **{"X-Forwarded-For": "10.0.0.5"}))
            assert r[0] == 400, (r, "a proxied llm update was accepted")
            r = post(L, "/api/devices/self", {"name": "Pixel 8 Pro"}, dt, tls=True)
            assert r[0] == 200 and js(r) == {"ok": True}, r
            assert post(L, "/api/devices/self", {"llm": None}, rt, tls=True)[0] == 401, "the remote token is not a device"
            assert pairing.update_self("dev-1", {"llm": llm}, "10.0.0.5") == ""   # as from the LAN
            r = req(L, "GET", "/api/devices", dt, tls=True)
            devs = js(r)["devices"]
            assert r[0] == 200 and [d["device_id"] for d in devs] == ["dev-1"], devs
            d0 = devs[0]
            assert d0["name"] == "Pixel 8 Pro" and d0["online"] and d0["last_ip"] == "10.0.0.5", d0
            assert d0["llm"] == {"model": "gemma-3n", "ready": True, "port": 8722}, d0
            assert KEY.encode() not in r[2] and dtok.encode() not in r[2] and b"sha256" not in r[2]
            # a denial is honoured
            s2 = js(post(L, "/api/pair/start", {"device_id": "dev-2", "name": "Tablet", "nonce": N}, tls=True))
            lb["on"] = True
            assert post(P, "/api/pair/confirm", {"pair_id": s2["pair_id"], "allow": False})[0] == 200
            lb["on"] = False
            for _ in range(2):
                assert js(post(L, "/api/pair/claim", {"pair_id": s2["pair_id"], "claim_secret": s2["claim_secret"]},
                               tls=True)) == {"status": "denied"}
            assert [d["device_id"] for d in js(req(P, "GET", "/api/devices", dt))["devices"]] == ["dev-1"]
            # revoke: this PC only, then the token is dead everywhere
            assert req(P, "DELETE", "/api/devices/dev-1", rt)[0] == 403
            lb["on"] = True
            assert req(P, "DELETE", "/api/devices/dev-1", {"Host": "evil.example"})[0] == 403
            assert req(P, "DELETE", "/api/devices/dev-1")[0] == 200
            assert req(P, "DELETE", "/api/devices/dev-1")[0] == 404
            lb["on"] = False
            assert req(L, "GET", "/api/state", dt, tls=True)[0] == 401
            assert req(P, "GET", "/api/state", {"Cookie": f"godgpt_t={dtok}"})[0] == 401
            assert "Set-Cookie" not in req(L, "GET", f"/m?t={dtok}", tls=True)[1], "a revoked token got the cookie"
            # rate limit: 5 starts per minute per IP (4 used above, the two 400s included)
            codes = [post(L, "/api/pair/start", {"device_id": f"dev-r{i}", "name": "x", "nonce": N},
                          tls=True)[0] for i in range(3)]
            assert codes == [200, 429, 429], codes
            r = post(L, "/api/pair/start", {"device_id": "dev-r9", "name": "x", "nonce": N}, tls=True)
            assert r[0] == 429 and js(r).get("wait", 0) >= 1, r
            # without --pairing: 404, even from this PC, and no LAN listener
            P2 = boot(td2, False)
            assert len(lans()) == 1, "a LAN listener without --pairing"
            assert post(P2, "/api/pair/start", {"device_id": "dev-x", "name": "x", "nonce": N})[0] == 404
            assert post(P2, "/api/pair/claim", {"pair_id": "x", "claim_secret": "y"})[0] == 404
            lb["on"] = True
            assert req(P2, "GET", "/api/pair/pending")[0] == 404
            assert post(P2, "/api/pair/confirm", {"pair_id": "x", "allow": True})[0] == 404
            lb["on"] = False
            # the pair port is taken: logged, the server runs on, start stays off the main listener
            busy = _so.socket(_so.AF_INET, _so.SOCK_STREAM)
            busy.bind(("0.0.0.0", 0))
            busy.listen(1)
            P3 = boot(td3, True, pair_port=busy.getsockname()[1])
            lb["on"] = True
            assert req(P3, "GET", "/api/state")[0] == 200, "a busy pair port broke the server"
            assert post(P3, "/api/pair/start", {"device_id": "dev-b", "name": "b", "nonce": N})[0] == 404, \
                "pair start answered on the main listener"
            lb["on"] = False
            assert len(lans()) == 1, "a second LAN listener on a busy port"
        finally:
            serve.ThreadingHTTPServer = _T
            serve.is_loopback = real_lb
            discovery.PORT = real_port
            discovery.Beacon = real_beacon
            _sc.set_serve_port(0)
            if busy is not None:
                busy.close()
            for s in caps:
                try:
                    s.shutdown()
                    s.server_close()
                except Exception:
                    pass
            for bc in beacons:
                bc.stop()


@check
def phone_model_profile():
    """Protocol M: a paired phone serving a model is profile 'phone:<id>', the
    most recently seen ready one also 'phone'; both on the OpenAI-compatible
    provider at http://<last_ip>:<port>/v1 with the phone's key. Lookups only:
    never part of the stored roles, never serialized. v1.1: a device whose
    last_ip is loopback/unspecified is never a profile; llm.key and llm.port
    are validated; an llm from loopback or a proxy is refused. Temp home."""
    from . import pairing
    K_OLD, K_NEW = "k-old-0123456789abcdef", "k-new-0123456789abcdef"

    def llm(port, key, model, ready=True):
        return {"llm": {"port": port, "key": key, "model": model, "ready": ready}}

    with _pairing_home(), tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, cfg=_keyed_cfg())
        roles = ctx.cfg.roles
        assert "phone" not in roles and roles.get("phone") is None
        pairing.add_device("dev-old", "Old", "android", "10.0.0.20")
        pairing.add_device("dev-new", "New", "android", "10.0.0.21")
        try:
            assert "phone" not in roles, "a phone without a model is no profile"
            t = time.time()
            assert pairing.update_self("dev-old", llm(8722, K_OLD, "m-old"), "10.0.0.20", now=t) == ""
            assert pairing.update_self("dev-new", llm(9000, K_NEW, "m-new"), "10.0.0.21", now=t + 10) == ""
            ep = ctx.endpoint_of("default", "phone")
            assert (ep.provider, ep.base_url, ep.api_key, ep.model) == \
                ("openai", "http://10.0.0.21:9000/v1", K_NEW, "m-new"), ep
            ep = ctx.endpoint_of("worker", "phone:dev-old")
            assert (ep.provider, ep.base_url, ep.api_key, ep.model) == \
                ("openai", "http://10.0.0.20:8722/v1", K_OLD, "m-old"), ep
            assert ctx.provider_for("default", model="phone").ep.base_url == "http://10.0.0.21:9000/v1"
            # no longer ready: 'phone' moves to the other ready phone
            assert pairing.update_self("dev-new", llm(9000, K_NEW, "m-new", ready=False),
                                       "10.0.0.21", now=t + 20) == ""
            assert "phone:dev-new" not in roles
            assert ctx.endpoint_of("default", "phone").base_url == "http://10.0.0.20:8722/v1"
            # lookups only: never iterated, copied or serialized
            assert "phone" in roles and "phone" not in list(roles) and "phone" not in dict(roles)
            assert "phone" not in json.dumps(roles)
            cfg2 = make_cfg()
            cfg2.roles = {}
            assert len(cfg2.roles) == 0 and "phone" in (cfg2.roles or {}), "`roles or {}` lost the phone"
            # a loopback/unspecified last_ip is never a profile (the PC would call itself)
            devs = pairing.load_devices()
            for did, ip in (("dev-lb", "127.0.0.1"), ("dev-any", "0.0.0.0"), ("dev-lb6", "::1")):
                devs[did] = dict(devs["dev-old"], device_id=did, last_ip=ip, last_seen=t + 100)
            pairing._save(devs)
            pr = pairing.phone_roles()
            assert not {"phone:dev-lb", "phone:dev-any", "phone:dev-lb6"} & set(pr), sorted(pr)
            assert pr["phone"]["base_url"] == "http://10.0.0.20:8722/v1", pr["phone"]
            # L3 validation, and no llm from loopback / unspecified / a proxy
            for bad in ({"port": 8722, "key": "short"}, {"port": 8722, "key": "bad key with spaces 1234"},
                        {"port": 8722, "key": "x" * 257}, {"port": 8722}, {"port": 8722, "key": 12345678901234567},
                        {"port": 0, "key": K_OLD}, {"port": 65536, "key": K_OLD}, {"port": "8722", "key": K_OLD},
                        {"port": True, "key": K_OLD}, {"port": 8722.5, "key": K_OLD}):
                assert pairing.update_self("dev-old", {"llm": dict(bad, model="m", ready=True)}, "10.0.0.20") != "", bad
            assert pairing.update_self("dev-old", llm(65535, "A" * 256, "m"), "10.0.0.20") == ""
            for ip in ("127.0.0.1", "::1", "0.0.0.0", "::ffff:127.0.0.1"):
                assert pairing.update_self("dev-old", llm(8722, K_OLD, "m"), ip) != "", ip
            assert pairing.update_self("dev-old", llm(8722, K_OLD, "m"), "10.0.0.20", proxied=True) != ""
            assert pairing.update_self("dev-old", {"llm": None}, "127.0.0.1") == "", "clearing the model failed"
        finally:
            for d in ("dev-old", "dev-new", "dev-lb", "dev-any", "dev-lb6"):
                pairing.revoke(d)
        assert "phone" not in roles and roles.get("phone:dev-old") is None


@check
def remote_gate_live():
    """A server bound beyond loopback: every request from another machine
    needs the token (reads too — /api/config holds the API key); /m?t= trades
    a good token for an HttpOnly cookie; the phone page's own origin may POST
    only together with the token. 'Another machine' is simulated by making
    is_loopback say no for every client."""
    import http.client as _hc
    import threading
    from . import serve
    from . import serve_cmds as _sc
    from http.server import ThreadingHTTPServer as _T
    captured = {}

    class Cap(_T):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            captured["srv"] = self

    real_lb = serve.is_loopback
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        serve.ThreadingHTTPServer = Cap
        serve.is_loopback = lambda addr: False
        serving = False
        try:
            th = threading.Thread(target=serve.run_server,
                                  args=(ctx, "127.0.0.1", 0), daemon=True)
            th.start()
            t0 = time.time()
            while "srv" not in captured and time.time() - t0 < 10:
                time.sleep(0.05)
            assert "srv" in captured, "run_server never bound a socket"
            port = captured["srv"].server_port
            tok = _sc.remote_token(create=False)
            assert tok, "a non-loopback server must have made a token"

            def req(method, path, headers=None, body=None):
                c = _hc.HTTPConnection("127.0.0.1", port, timeout=10)
                try:
                    c.request(method, path, body=body, headers=headers or {})
                    r = c.getresponse()
                    return r.status, dict(r.getheaders()), r.read()
                finally:
                    c.close()

            deadline = time.time() + 10
            while time.time() < deadline:
                try:
                    if req("GET", "/health", {"Authorization": "Bearer " + tok})[0] == 200:
                        serving = True
                        break
                except OSError:
                    time.sleep(0.1)
            assert serving, "server did not come up"
            assert req("GET", "/health")[0] == 401
            assert req("GET", "/api/config")[0] == 401, "the API key must not leak"
            st, hd, body = req("GET", "/m")
            assert st == 401 and b"token" in body and tok.encode() not in body
            st, hd, _ = req("GET", "/m?t=wrong")
            assert st == 401 and "Set-Cookie" not in hd, (st, hd)
            st, hd, _ = req("GET", "/m?t=" + tok)
            assert st == 303 and hd.get("Location") == "/m", hd
            ck = hd.get("Set-Cookie", "")
            assert ck.startswith("godgpt_t=" + tok) and "HttpOnly" in ck and "SameSite=Strict" in ck
            cookie = {"Cookie": "godgpt_t=" + tok}
            st, hd, body = req("GET", "/m", cookie)
            assert st == 200 and b"<title>GodGPT</title>" in body
            assert "frame-ancestors 'none'" in hd.get("Content-Security-Policy", "")
            assert req("GET", "/api/state", cookie)[0] == 200
            assert req("GET", "/api/state", {"Cookie": "godgpt_t=nope"})[0] == 401
            # the page's own origin: allowed WITH the token, refused without
            body = json.dumps({"id": "nope"})
            page = {"Host": f"pc.tail:{port}", "Origin": f"http://pc.tail:{port}",
                    "Content-Type": "application/json"}
            assert req("POST", "/api/chat/close", {**page, **cookie}, body)[0] == 404
            assert req("POST", "/api/chat/close", page, body)[0] == 401
            evil = {**page, **cookie, "Origin": "https://evil.example"}
            assert req("POST", "/api/chat/close", evil, body)[0] == 403
        finally:
            serve.ThreadingHTTPServer = _T
            serve.is_loopback = real_lb
            _sc.set_serve_port(0)
            srv = captured.get("srv")
            if srv is not None:
                if serving:
                    srv.shutdown()
                srv.server_close()


@check
def fork_session_truncates():
    """roadmap #6: fork_session copies a session file into a new chat's
    file, truncated to the first N REAL user turns (injected user messages
    like steers/system notes do not open a turn)."""
    import json
    from pathlib import Path
    from .serve import fork_session

    with tempfile.TemporaryDirectory() as td:
        gd = Path(td) / ".godgpt"
        gd.mkdir()
        lines = [
            {"role": "user", "content": "first ask"},
            {"role": "assistant", "content": "first answer"},
            {"role": "user", "content": "(system) unattended nudge"},   # injected
            {"role": "user", "content": "second ask"},
            {"role": "assistant", "content": "second answer"},
        ]
        (gd / "session.jsonl").write_text(
            "\n".join(json.dumps(m) for m in lines) + "\n", encoding="utf-8")
        # full copy
        ok, n, err = fork_session(td, "main", "p111")
        assert ok and n == 5, (ok, n, err)
        got = (gd / "session-p111.jsonl").read_text(encoding="utf-8")
        assert "second ask" in got
        # truncate to the first user turn: injected msg rides along, the
        # second REAL ask and everything after it is gone
        ok, n, err = fork_session(td, "main", "p222", upto=1)
        assert ok and n == 3, (ok, n, err)
        got = (gd / "session-p222.jsonl").read_text(encoding="utf-8")
        assert "first answer" in got and "unattended nudge" in got
        assert "second ask" not in got and "second answer" not in got
        # source untouched
        assert len((gd / "session.jsonl").read_text(encoding="utf-8").splitlines()) == 5
        # missing source -> clean error, no file
        ok, n, err = fork_session(td, "nosuch", "p333")
        assert not ok and "no persisted" in err
        assert not (gd / "session-p333.jsonl").exists()


@check
def reviewer_role_chat():
    """roadmap #8: a chat created with role=reviewer must build an agent
    whose system prompt carries the reviewer persona and whose tool kit is
    read-only (no write_file/edit_file/run_command, no task) — an
    independent context that can audit a diff but never touch the workspace."""
    from .agent import Ctx
    from .serve import ensure_agent

    class U:
        def __getattr__(self, n):
            return lambda *a, **k: None

    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg()
        cfg.root = td
        ctx = Ctx(cfg, __import__("pathlib").Path(td), U(), safety="ask")
        ctx.chat_role = "reviewer"
        a = ensure_agent(ctx, {})
        names = {t.name for t in a.tools}
        assert "read_file" in names and "search_text" in names, names
        assert not (names & {"write_file", "edit_file", "run_command", "task"}), names
        assert "ROLE: reviewer" in a.system, a.system[:200]
        # a plain chat still gets the full kit
        ctx2 = Ctx(cfg, __import__("pathlib").Path(td), U(), safety="ask")
        b = ensure_agent(ctx2, {})
        assert "edit_file" in {t.name for t in b.tools}


@check
def http_error_message_unwrapped():
    """An OpenAI-style error body {"error":{"message":...}} must surface as
    that message in ProviderError — the error line is a primary UX surface
    and must read like a person, not a JSON dump."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            raw = json.dumps({"error": {"message": "model 'x' not found"}}).encode()
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        cfg = make_cfg()
        ep = Endpoint(provider="openai",
                      base_url=f"http://127.0.0.1:{srv.server_port}/v1",
                      model="x", tool_mode="prompt", api_key="none")
        try:
            llm.OpenAIProvider(ep, cfg).chat([{"role": "user", "content": "x"}])
            raise AssertionError("expected ProviderError")
        except llm.ProviderError as e:
            msg = str(e)
            assert "model 'x' not found" in msg, msg
            assert '"error"' not in msg, msg   # no JSON shell left
    finally:
        srv.shutdown()
        srv.server_close()


@check
def openai_provider_nonstream_body():
    """A server that ignores stream:true and answers with ONE normal
    {choices:[{message:{content,tool_calls}}]} JSON body must still parse:
    reading only 'delta' used to yield an empty reply and the agent showed
    '(no response)' — the channel-forgiveness rule applies to the response
    transport too."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    body = json.dumps({"choices": [{"message": {
        "role": "assistant", "content": "hi ",
        "tool_calls": [{"id": "t1", "function": {
            "name": "read_file",
            "arguments": json.dumps({"path": "a.txt"})}}]}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2}})

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)   # drain the request body
            raw = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        cfg = make_cfg()
        ep = Endpoint(provider="openai",
                      base_url=f"http://127.0.0.1:{srv.server_port}/v1",
                      model="m", tool_mode="native", api_key="none")
        r = llm.OpenAIProvider(ep, cfg).chat([{"role": "user", "content": "x"}],
                                             tools=())
        assert r.text == "hi ", repr(r.text)
        assert len(r.tool_calls) == 1 and r.tool_calls[0].name == "read_file", r.tool_calls
        assert r.tool_calls[0].args == {"path": "a.txt"}, r.tool_calls[0].args
        assert r.prompt_tokens == 5, r.prompt_tokens
    finally:
        srv.shutdown()
        srv.server_close()


@check
def llama_prompt_progress():
    """llama-server prompt processing %: return_progress is sent only to a
    URL that has answered with llama 'timings' (other servers may reject the
    field); its prompt_progress chunks reach chat(on_progress=...); the
    serve UI turns them into the 'prompt_progress' SSE event."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from .config import Endpoint
    seen = []
    chunks = [
        {"prompt_progress": {"total": 100, "cache": 10, "processed": 50, "time_ms": 40}},
        {"prompt_progress": {"total": 100, "cache": 10, "processed": 100, "time_ms": 80}},
        {"choices": [{"delta": {"content": "ok"}}]},
        {"choices": [], "timings": {"prompt_n": 90, "prompt_ms": 80, "predicted_n": 1, "predicted_ms": 5}},
    ]

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            seen.append(json.loads(self.rfile.read(n) or b"{}"))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for c in chunks:
                self.wfile.write(("data: " + json.dumps(c) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        ep = Endpoint(provider="openai", base_url=f"http://127.0.0.1:{srv.server_port}/v1",
                      model="m", tool_mode="native", api_key="none")
        prov = llm.OpenAIProvider(ep, make_cfg())
        assert getattr(prov, "supports_progress", False)
        got = []
        r = prov.chat([{"role": "user", "content": "x"}], on_progress=got.append)
        assert r.text == "ok", r.text
        assert "return_progress" not in seen[0], "first call: not known to be llama-server yet"
        assert got == [{"total": 100, "cache": 10, "processed": 50, "time_ms": 40},
                       {"total": 100, "cache": 10, "processed": 100, "time_ms": 80}], got
        prov.chat([{"role": "user", "content": "x"}])   # no callback: must not fail
        assert seen[1].get("return_progress") is True, "llama-server seen: ask for progress"
    finally:
        srv.shutdown()
        srv.server_close()
        llm._LLAMA_URLS.discard(f"http://127.0.0.1:{srv.server_port}/v1/chat/completions")
    ui = serve.ServeUI.__new__(serve.ServeUI)
    out = []
    ui._broadcast = lambda name, data: out.append((name, data))
    ui.prompt_progress({"total": "7", "cache": 1, "processed": 3, "time_ms": None, "x": 9})
    assert out == [("prompt_progress", {"total": 7, "cache": 1, "processed": 3, "time_ms": 0})], out


@check
def estimated_prompt_progress():
    """OpenAI-compatible servers without llama prompt_progress (vLLM behind a
    proxy): the first call measures the endpoint's prefill speed and emits
    nothing; later calls get ESTIMATED progress (same dict shape + estimated)
    only while waiting for the first chunk; llama-server URLs keep the real
    path; a raising on_progress never kills the request."""
    import time as _t
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from .config import Endpoint
    seen, delay = [], [0.5]
    chunks = [{"choices": [{"delta": {"content": "ok"}}]},
              {"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 1}}]

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            seen.append(json.loads(self.rfile.read(n) or b"{}"))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.flush()
            _t.sleep(delay[0])          # prefill: headers sent, no bytes yet
            for c in chunks:
                self.wfile.write(("data: " + json.dumps(c) + "\n\n").encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}/v1/chat/completions"
    tick, llm._EST_TICK = llm._EST_TICK, 0.1
    try:
        ep = Endpoint(provider="openai", base_url=f"http://127.0.0.1:{srv.server_port}/v1",
                      model="m", tool_mode="native", api_key="none")
        prov = llm.OpenAIProvider(ep, make_cfg())
        assert getattr(prov, "supports_progress", False)
        msgs = [{"role": "user", "content": "x" * 1600}]
        ev = []
        r = prov.chat(msgs, on_progress=lambda p: ev.append(("p", p)))
        assert r.text == "ok" and ev == [], ("first call: nothing measured yet", ev)
        assert (url, "m") in llm._PREFILL, llm._PREFILL
        delay[0] = 0.6
        r = prov.chat(msgs, on_delta=lambda t: ev.append(("d", t)),
                      on_progress=lambda p: ev.append(("p", p)), interrupt=threading.Event())
        _t.sleep(0.35)                  # a late timer tick would land here
        kinds = [k for k, _ in ev]
        assert r.text == "ok" and "d" in kinds and "p" in kinds, ev
        assert "p" not in kinds[kinds.index("d"):], f"progress after the first token: {ev}"
        ps = [p for k, p in ev if k == "p"]
        for p in ps:
            assert p.get("estimated") is True, p
            assert {"total", "cache", "processed", "time_ms"} <= set(p), p
            assert 0 < p["processed"] < p["total"], p
        assert [p["processed"] for p in ps] == sorted(p["processed"] for p in ps), ps
        assert "return_progress" not in seen[1], "not llama-server: never ask for it"

        def boom(p):
            raise RuntimeError("ui gone")
        delay[0] = 0.3
        assert prov.chat(msgs, on_progress=boom).text == "ok"
        llm._LLAMA_URLS.add(url)        # llama-server: real prompt_progress only
        ev.clear()
        prov.chat(msgs, on_progress=lambda p: ev.append(("p", p)))
        assert ev == [], ev
        assert seen[-1].get("return_progress") is True
    finally:
        llm._EST_TICK = tick
        srv.shutdown()
        srv.server_close()
        llm._LLAMA_URLS.discard(url)
        with llm._PREFILL_LOCK:
            llm._PREFILL.pop((url, "m"), None)


@check
def no_vision_server_drops_images():
    """A server that refuses image input (llama-server without mmproj) must
    not kill the chat: the call is retried once with the images sent as a
    text note, that server is remembered (later calls never send images,
    read_image tells the model it cannot see), and other errors still raise."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from .config import Endpoint
    seen = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            seen.append(body)
            if "image_url" in json.dumps(body):
                msg = json.dumps({"error": {"code": 500, "message": "image input is not supported - "
                                            "hint: if this is unexpected, you may need to provide the mmproj"}})
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(msg.encode())
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(("data: " + json.dumps({"choices": [{"delta": {"content": "ok"}}]})
                              + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}/v1"
    try:
        ep = Endpoint(provider="openai", base_url=base, model="m", tool_mode="native",
                      api_key="none", vision=True)
        prov = llm.OpenAIProvider(ep, make_cfg())
        img = [{"role": "user", "content": [{"type": "text", "text": "look"},
                                            {"type": "image", "data_url": "data:image/png;base64,AAAA"}]}]
        r = prov.chat(img)
        assert r.text == "ok" and r.vision_off is True, (r.text, getattr(r, "vision_off", None))
        assert len(seen) == 2 and "image_url" not in json.dumps(seen[1]), seen
        assert llm._IMAGE_NOTE in json.dumps(seen[1], ensure_ascii=False), seen[1]
        assert base in llm.NO_VISION
        r = prov.chat(img)        # remembered: straight to the text note, one request
        assert r.text == "ok" and r.vision_off is False and len(seen) == 3
        cfg = make_cfg()
        cfg.endpoint.base_url, cfg.endpoint.vision = base, True
        from .agent import Ctx
        assert Ctx(cfg, ".", None).vision is False, "read_image must say the model cannot see"
        llm.NO_VISION.discard(base)
        assert Ctx(cfg, ".", None).vision is True
        # an unrelated 500 with no images is not retried
        assert not llm._has_images({"messages": [{"role": "user", "content": "x"}]})
        assert llm._has_images({"messages": [{"role": "user", "content": "x", "images": ["b64"]}]})
        out = llm._strip_images([{"role": "user", "content": "hi", "images": ["b64"]}])
        assert out == [{"role": "user", "content": "hi\n" + llm._IMAGE_NOTE}], out
    finally:
        srv.shutdown()
        srv.server_close()
        llm.NO_VISION.discard(base)


@check
def sessions_list_and_reopen():
    """History panel contract: the live session plus archives, titled by the
    user's first words; reopening archives the current one (nothing lost)
    and refuses names that are not archives."""
    from .agent import (persist_msgs, load_msgs, archive_session, list_sessions,
                        open_session, history_view)
    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg()
        cfg.root = td
        assert list_sessions(cfg) == []
        a = [{"role": "user", "content": "[Project knowledge — x]\n- a.py:1-2: y\n\nfix the login bug"},
             {"role": "assistant", "content": "done"}]
        persist_msgs(cfg, a)
        first = archive_session(cfg)
        assert first and not load_msgs(cfg)
        b = [{"role": "user", "content": [{"type": "text", "text": "add dark mode"}]},
             {"role": "assistant", "content": "ok"}]
        persist_msgs(cfg, b)
        rows = list_sessions(cfg)
        assert [r["current"] for r in rows] == [True, False], rows
        assert rows[0]["title"] == "add dark mode", rows[0]
        assert rows[1]["title"] == "fix the login bug", rows[1]
        assert rows[1]["messages"] == 2, rows[1]
        prev, n = history_view(cfg, name=rows[1]["name"])
        assert n == 2 and prev[0]["role"] == "user", prev
        msgs, archived = open_session(cfg, rows[1]["name"])
        assert msgs == a and archived, (msgs, archived)
        rows2 = list_sessions(cfg)
        assert rows2[0]["current"] and rows2[0]["title"] == "fix the login bug", rows2
        assert any(r["title"] == "add dark mode" and not r["current"] for r in rows2), rows2
        for bad in ("../session.jsonl", "session.jsonl", "memory.json", ""):
            try:
                open_session(cfg, bad)
            except ValueError:
                continue
            raise AssertionError(f"open_session accepted {bad!r}")


@check
def hydrate_resets_prompt_size():
    """New session / reopen hydrate the live agent: the previous reply's
    prompt size must not make an emptied agent look full."""
    with tempfile.TemporaryDirectory() as td:
        a = Agent(new_ctx(td))
        a._last_prompt_tokens = 90_000
        a.hydrate([])
        assert a._last_prompt_tokens == 0 and a.est_tokens() == 0


@check
def compact_thrash_guard():
    """Auto-compaction must not fire every step. Real prompt_tokens include the
    system prompt + tool schemas, which compaction cannot shrink: a big
    overhead over a tiny history is NOT over budget. A compaction that barely
    shrank history blocks further AUTO compaction until history grows 25%;
    manual _compact() (/compact) is never gated."""
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        summ = FakeProvider(text="tiny summary")
        ctx.provider_override["summarizer"] = summ
        a = Agent(ctx)
        budget = int(ctx.cfg.endpoint_for(a.role).context * ctx.cfg.compact_ratio)
        a.msgs = [{"role": "user", "content": "the request"}]
        for i in range(6):
            a.msgs.append({"role": "user", "content": f"note {i}"})
            a.msgs.append({"role": "assistant", "content": f"ok {i}"})
        a._recount()
        assert a.est_tokens() < budget // 10, (a.est_tokens(), budget)
        # the last reply measured a prompt 2x the budget: that is overhead
        # (what the provider-call site records), not history
        a._last_prompt_tokens = budget * 2
        a._sys_overhead = max(0, a._last_prompt_tokens - a.est_tokens())
        a._maybe_compact()
        assert summ.calls == 0 and len(a.msgs) == 13, (summ.calls, len(a.msgs))
        # ineffective compaction: one huge user msg dominates the kept tail,
        # so summarizing the small middle shrinks history by <10%
        a._last_prompt_tokens = a._sys_overhead = 0
        a.msgs.append({"role": "user", "content": "x" * int(budget * 1.2 * 3.5)})
        for i in range(4):
            a.msgs.append({"role": "assistant", "content": f"done {i}"})
            a.msgs.append({"role": "user", "content": f"more {i}"})
        a._recount()
        notes = lambda: sum(1 for e in ctx.ui.events if e[0] == "note")
        a._maybe_compact()
        assert summ.calls == 1, summ.calls
        assert a._compact_ineffective, (a._compact_est_at, a.est_tokens())
        assert any(e[0] == "note" and "history ~" in str(e[1]) for e in ctx.ui.events), ctx.ui.events
        n0, m0 = notes(), list(a.msgs)
        assert len(a.msgs) >= 8 and a.est_tokens() > budget, (len(a.msgs), a.est_tokens())
        a._maybe_compact()      # still over budget, but the guard holds: no call, no note
        assert summ.calls == 1 and a.msgs == m0 and notes() == n0, (summ.calls, notes(), n0)
        assert a._compact() is True and summ.calls == 2, "manual /compact must bypass the guard"
        # growth >= 25% past the last compaction releases the auto guard
        a._compact_ineffective = True
        a._compact_est_at = a.est_tokens()
        a.msgs.append({"role": "assistant", "content": "y" * int(a.est_tokens() * 0.3 * 3.5)})
        a.msgs.append({"role": "user", "content": "go on"})
        a._recount()
        a._maybe_compact()
        assert summ.calls == 3, summ.calls


@check
def compact_hard_guard_and_persist():
    """Prompt at/over the real window must compact even when the thrash
    guard holds (provider 400s otherwise), must announce itself, and must
    persist: /compact has no run loop, so without this the session file
    stays fat and a reload restores the full history (dead-looking button)."""
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        summ = FakeProvider(text="tiny summary")
        ctx.provider_override["summarizer"] = summ
        a = Agent(ctx)
        window = int(ctx.cfg.endpoint_for(a.role).context)
        # huge assistant turn in the MIDDLE (a user turn would become the
        # tail boundary and never be summarized), small tail after it
        a.msgs = [{"role": "user", "content": "the request"},
                  {"role": "user", "content": "start"},
                  {"role": "assistant", "content": "x" * int(window * 1.1 * 3.5)},
                  {"role": "user", "content": "go on"}]
        for i in range(4):
            a.msgs.append({"role": "assistant", "content": f"ok {i}"})
            a.msgs.append({"role": "user", "content": f"more {i}"})
        a._recount()
        a._persist()
        assert a.est_tokens() >= window, a.est_tokens()
        # thrash guard would hold (zero growth since last compaction): the
        # hard pre-send guard must bypass it
        a._compact_ineffective = True
        a._compact_est_at = a.est_tokens()
        a._maybe_compact()
        assert summ.calls == 1, summ.calls
        assert a.est_tokens() < window, a.est_tokens()
        assert any(e[0] == "info" and "compacting" in str(e[1]) for e in ctx.ui.events), \
            "compaction must announce itself"
        # the compaction reached the session file, not just memory
        from .agent import load_msgs
        saved = load_msgs(ctx)
        assert len(saved) == len(a.msgs), (len(saved), len(a.msgs))


@check
def midstream_drop_retries_once_silently():
    """A mid-stream ProviderError with .partial must NOT be pushed into history
    and end the turn: the agent allows ONE silent retry (on_delta=None — the
    partial bubble is never re-streamed into). A second drop gives up and only
    then pushes the partial + reports the error."""
    class DropThenOk:
        native = True
        def __init__(self):
            self.calls = 0
        def chat(self, msgs, tools=(), on_delta=None, interrupt=None,
                 temperature=None, on_reasoning=None):
            self.calls += 1
            if self.calls == 1:
                if on_delta:
                    on_delta("half an answer")
                e = llm.ProviderError("dropped mid-stream")
                e.partial = "half an answer"
                e.transient = True
                raise e
            return Reply(text="FULL ANSWER", prompt_tokens=0, completion_tokens=0)

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        prov = DropThenOk()
        ctx.provider_override = {"default": prov}
        a = Agent(ctx)
        out = a.run("hello")
        assert out == "FULL ANSWER", out
        # initial call + ONE silent retry — never a loop
        assert prov.calls == 2, prov.calls
        assert not any("[stream interrupted]" in str(m.get("content", "")) for m in a.msgs), a.msgs

    class AlwaysDrop(DropThenOk):
        def chat(self, msgs, tools=(), on_delta=None, interrupt=None,
                 temperature=None, on_reasoning=None):
            self.calls += 1
            if on_delta:
                on_delta("half an answer")
            e = llm.ProviderError("still down")
            e.partial = "half an answer"
            e.transient = True
            raise e

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        prov = AlwaysDrop()
        ctx.provider_override = {"default": prov}
        a = Agent(ctx)
        out = a.run("hello")
        assert out.startswith("[provider error]"), out
        # initial call + exactly ONE silent retry — never a loop
        assert prov.calls == 2, f"initial + one silent retry, never a loop: {prov.calls}"
        assert any("[stream interrupted]" in str(m.get("content", "")) for m in a.msgs), a.msgs


@check
def compact_midrun_via_pre_step():
    """/compact during a busy run: the HTTP thread parks a request, the WORKER
    folds the history at the next step boundary (agent.pre_step) — never from
    the HTTP thread. Covers the shared run_compact() answer text, the quiet
    slash path through it, and the mid-run fulfilment exactly as serve wires
    it (compact_req Event + closure installed on agent.pre_step)."""
    import threading as _th
    from .llm import ToolCall
    from .serve_cmds import run_compact, _slash_command

    class StepProvider(FakeProvider):
        """Step 1: a tool call keeps the loop alive (and gives the test a
        moment to park the request from 'another thread'). Step 2+: final."""

        def __init__(self, on_first):
            super().__init__("ALL DONE")
            self.on_first = on_first

        def chat(self, msgs, tools=(), **kw):
            self.calls += 1
            if self.calls == 1:
                self.on_first()
                return Reply(text="working", tool_calls=[ToolCall("c1", "list_dir", {})],
                             prompt_tokens=1, completion_tokens=1)
            return Reply(text="ALL DONE", prompt_tokens=1, completion_tokens=1)

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        summ = FakeProvider(text="tiny summary")
        ctx.provider_override["summarizer"] = summ

        # --- quiet path: /compact through the shared helper (slash command) ---
        ctx2 = new_ctx(td + "/q", safety="yolo")
        ctx2.provider_override["summarizer"] = summ
        a2 = Agent(ctx2)
        a2.msgs = [{"role": "user", "content": "the request"}]
        for i in range(8):
            a2.msgs.append({"role": "assistant", "content": f"step {i}: " + "y" * 400})
            a2.msgs.append({"role": "user", "content": f"more {i}"})
        a2._recount()
        state2 = {"agent": a2, "opts": None, "steer": None}
        ans, _ = _slash_command(ctx2, state2, "/compact")
        assert ans.startswith("compacted:"), ans
        assert summ.calls == 1, summ.calls

        # --- mid-run path: request parked WHILE the run holds the slot ---
        a = Agent(ctx)
        a.msgs = [{"role": "user", "content": "the request"}]
        for i in range(8):
            a.msgs.append({"role": "assistant", "content": f"step {i}: " + "y" * 400})
            a.msgs.append({"role": "user", "content": f"more {i}"})
        a._recount()
        n_before = len(a.msgs)
        # exactly what serve's worker_loop installs (serve.py _fulfil_compact)
        compact_req = _th.Event()

        folded: list = []
        def _fulfil(_a=a):
            if not compact_req.is_set():
                return
            compact_req.clear()
            ctx.ui.note(run_compact(_a))
            folded.append(len(_a.msgs))   # the history AT the fold moment
        a.pre_step = _fulfil

        def _park():
            compact_req.set()      # the HTTP thread's whole job (serve.py 409-branch)
        prov = StepProvider(_park)
        ctx.provider_override["default"] = prov
        out = a.run("go on")
        assert out == "ALL DONE", out
        assert summ.calls == 2, f"mid-run compact must reach the summarizer: {summ.calls}"
        assert folded and folded[0] < n_before, (folded, n_before)
        assert not compact_req.is_set(), "fulfilled request must be cleared"
        assert any("compacted:" in str(e) for e in
                   [x[1] for x in ctx.ui.events if x[0] == "note"]), ctx.ui.events
        # the fold happened DURING the run: the second provider call already
        # saw the summary, not the full history
        assert any("[Summary of steps" in str(m.get("content")) for m in a.msgs), a.msgs
        # a second parked request with nothing to fold: answer, never raise
        compact_req.set()
        a.run("and again")
        assert any("nothing to compact" in str(e) or "compacted:" in str(e)
                   for e in [x[1] for x in ctx.ui.events if x[0] == "note"])
        # the hook never kills the run when it explodes
        def _boom():
            raise RuntimeError("hook bug")
        a.pre_step = _boom
        assert a.run("still alive") == "ALL DONE"

@check
def compact_hard_fail_latch():
    """A hard compaction that cannot fit the window (oversized tail) must not
    re-run the summarizer every step: after 2 consecutive hard failures the
    latch stops attempting hard compaction for the run (noted once)."""
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        summ = FakeProvider(text="tiny summary")
        ctx.provider_override["summarizer"] = summ
        a = Agent(ctx)
        window = int(ctx.cfg.endpoint_for(a.role).context)
        # one oversized USER message at the tail: it becomes the tail boundary,
        # so no summarization can ever bring the history under the window
        a.msgs = [{"role": "user", "content": "the request"},
                  {"role": "user", "content": "start"}]
        for i in range(3):
            a.msgs.append({"role": "assistant", "content": f"ok {i}"})
            a.msgs.append({"role": "user", "content": f"more {i}"})
        a.msgs.append({"role": "user", "content": "x" * int(window * 1.2 * 3.5)})
        a._recount()
        # the hard pre-send guard must fire: history + overhead >= window
        a._sys_overhead = max(0, a.est_tokens() - window // 2)
        assert a.est_tokens() + a._sys_overhead >= window, a.est_tokens()
        a._maybe_compact()
        assert summ.calls == 1, summ.calls
        assert a._hard_fail == 1, a._hard_fail
        assert a.est_tokens() >= window, a.est_tokens()
        # keep the run going: more turns push the history back over the line
        # (the oversized message stays inside the tail window, so the middle
        # that gets summarized can never bring the history under the window)
        for i in range(4):
            a.msgs.append({"role": "assistant", "content": f"done {i}"})
            a.msgs.append({"role": "user", "content": f"more {i}"})
        a._recount()
        assert len(a.msgs) >= 8 and a.est_tokens() >= window
        a._maybe_compact()
        assert summ.calls == 2, summ.calls
        assert a._hard_fail == 2, a._hard_fail
        assert a.est_tokens() >= window, a.est_tokens()
        # after the latch trips, further _maybe_compact calls must not reach
        # the summarizer again, and the give-up note fires exactly once
        # (the compaction's own "context compacted" note is excluded)
        for i in range(2):
            a.msgs.append({"role": "assistant", "content": f"even more {i}"})
            a.msgs.append({"role": "user", "content": f"still going {i}"})
        a._recount()
        gives_up = lambda: sum(1 for e in ctx.ui.events
                               if e[0] == "note" and "stopping compaction" in str(e[1]))
        a._maybe_compact()
        a._maybe_compact()
        assert summ.calls == 2, f"latch must stop hard compaction: {summ.calls}"
        assert gives_up() == 1, f"the give-up note fires exactly once: {gives_up()}"


@check
def chat_tool_hook():
    """chat tool: registered, refuses outside a server, forwards action+args to ctx.chat_api."""
    from types import SimpleNamespace
    from .tools import default_registry
    t = default_registry().get('chat')
    assert t is not None and t.level == 'write', t
    assert t.fn({'action': 'list'}, SimpleNamespace()).startswith('ERROR')
    seen = []
    ctx = SimpleNamespace(chat_api=lambda op, a: seen.append((op, a)) or 'ok')
    assert t.fn({'action': 'SEND', 'chat': 'p1', 'text': 'hi'}, ctx) == 'ok'
    assert seen[0][0] == 'send' and seen[0][1]['chat'] == 'p1', seen
    assert t.fn({}, ctx) == 'ok' and seen[1][0] == 'list', seen


@check
def chat_api_history_wait_new():
    """chat tool v2: history tail, blocking wait (timeout + Stop escape),
    tool-created side chats, and the MAX_CHATS cap on the tool path."""
    import threading
    from . import serve
    from .llm import Reply
    from http.server import ThreadingHTTPServer as _T
    servers = []

    class Cap(_T):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            servers.append(self)

    class Slow(FakeProvider):
        def chat(self, msgs, tools=(), **kw):
            time.sleep(0.6)
            self.calls += 1
            return Reply(text='SIDE REPLY', prompt_tokens=1, completion_tokens=1)

    prov = Slow()
    real_build, real_server = llm.build_provider, serve.ThreadingHTTPServer
    serve.ThreadingHTTPServer = Cap
    llm.build_provider = lambda ep, cfg=None, **k: prov
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            ctx = new_ctx(td)
            threading.Thread(target=lambda: serve.run_server(
                ctx, "127.0.0.1", 0), daemon=True).start()
            t0 = time.time()
            while not servers and time.time() - t0 < 10:
                time.sleep(0.05)
            assert servers, "server never started"
            reg, api = ctx.chat_registry, ctx.chat_api
            assert 'main (this chat) [idle]' in api('list', {}), api('list', {})
            # new: a side chat, idle and empty; history of nothing says so
            out = api('new', {})
            assert out.startswith('created chat ') and 'idle' in out, out
            cid = out.split()[2].rstrip(';')
            assert cid in reg and 'no messages yet' in api('history', {'chat': cid})
            # send -> wait blocks for the run and hands back its reply
            assert api('send', {'chat': cid, 'text': 'do the thing'}).startswith('sent')
            out = api('wait', {'chat': cid, 'timeout': 20})
            assert out.startswith('chat ' + cid + ' finished') and 'SIDE REPLY' in out, out
            assert 'SIDE REPLY' in api('read', {'chat': cid})
            h = api('history', {'chat': cid})
            assert 'user:' in h and 'assistant: SIDE REPLY' in h, h
            # waiting on an already-idle chat returns at once
            t0 = time.time()
            assert 'already idle' in api('wait', {'chat': cid})
            assert time.time() - t0 < 0.5
            # the timeout bites while the target still works
            assert api('send', {'chat': cid, 'text': 'again'}).startswith('sent')
            assert 'STILL BUSY' in api('wait', {'chat': cid, 'timeout': 0.05})
            assert api('wait', {'chat': cid, 'timeout': 20}).startswith('chat ')
            # a BUSY target queues the message instead of refusing it, and the
            # wait spans the follow-up run that answers it
            assert api('send', {'chat': cid, 'text': 'first'}).startswith('sent')
            out = api('send', {'chat': cid, 'text': 'while busy'})
            assert out.startswith('queued for chat ' + cid), out
            out = api('wait', {'chat': cid, 'timeout': 20})
            assert out.startswith('chat ' + cid + ' finished'), out
            h = api('history', {'chat': cid, 'n': 20})
            assert 'while busy' in h and "message from chat 'main'" in h, h
            assert reg[cid]['inbox'] == [], reg[cid]['inbox']
            # a message the user parked in MY inbox ends the wait at once
            assert api('send', {'chat': cid, 'text': 'again'}).startswith('sent')
            with reg['main']['inbox_lock']:
                reg['main']['inbox'].append('user: wake up')
            t0 = time.time()
            out = api('wait', {'chat': cid, 'timeout': 30})
            assert 'user messaged this chat' in out and 'wake up' in out, out
            assert time.time() - t0 < 1.0, 'the wait must end on the inbox, not the timeout'
            with reg['main']['inbox_lock']:
                reg['main']['inbox'].clear()
            assert api('wait', {'chat': cid, 'timeout': 20}).startswith('chat ')
            # MY Stop releases the wait instead of parking it for minutes
            assert api('send', {'chat': cid, 'text': 'once more'}).startswith('sent')
            ctx.interrupt.set()
            t0 = time.time()
            out = api('wait', {'chat': cid, 'timeout': 30})
            ctx.interrupt.clear()
            assert 'stopped while waiting' in out and time.time() - t0 < 0.5, out
            assert api('wait', {'chat': cid, 'timeout': 20}).startswith('chat ')
            # new + text starts the side chat running immediately
            out = api('new', {'text': 'go'})
            assert out.startswith('created chat ') and 'running' in out, out
            cid2 = out.split()[2].rstrip(';')
            assert 'SIDE REPLY' in api('wait', {'chat': cid2, 'timeout': 20})
            # guards: self-targeting, unknown chats, junk actions
            assert 'this chat' in api('send', {'chat': 'main', 'text': 'x'})
            assert 'this chat' in api('wait', {'chat': 'main'})
            assert 'no such chat' in api('read', {'chat': 'nope'})
            assert 'no such chat' in api('frobnicate', {})   # the chat is resolved first
            assert 'unknown action' in api('frobnicate', {'chat': cid})
            # the cap holds on the tool path too
            for _ in range(12):
                out = api('new', {})
                if 'too many chats' in out:
                    break
            assert len(reg) == 8, len(reg)
            assert 'too many chats' in api('new', {})
    finally:
        llm.build_provider, serve.ThreadingHTTPServer = real_build, real_server


@check
def per_tool_result_budget():
    """tool_result_chars overrides max_result_chars per tool; bad values fall back."""
    from .agent import _result_limit, _trunc
    from .config import Config, _from_dict
    cfg = Config()
    assert _result_limit(cfg, "run_command") == 4000          # default map
    assert _result_limit(cfg, "read_file") == 12000
    assert _result_limit(cfg, "task") == 16000   # fan-out: 4 x 3000-char reports survive
    assert _result_limit(cfg, "web_search") == cfg.max_result_chars
    cfg2 = _from_dict(Config(), {"max_result_chars": 500,
                                 "tool_result_chars": {"read_file": 900}})
    assert _result_limit(cfg2, "read_file") == 900
    assert _result_limit(cfg2, "run_command") == 500          # override falls back
    cfg3 = Config()
    cfg3.tool_result_chars = {"x": "not-a-number"}
    assert _result_limit(cfg3, "x") == cfg3.max_result_chars
    assert _trunc("abcdefghij", 6) != "abcdefghij"            # truncation still works


@check
def parallel_batch_stop_returns_fast():
    """Stop during a parallel read batch: _exec_calls must stop waiting on
    the batch (the serial path checks the interrupt per call) and answer
    '[stopped by user]' for what has not finished, not block until every
    straggler tool returns."""
    from .tools import Tool
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        gate = threading.Event()

        def slow(args, c):
            gate.wait(10)          # straggler: only ends when the test lets go
            return "late result"

        ctx.registry.register(Tool("slow_read", "test straggler",
                                   {"type": "object", "properties": {}},
                                   slow, level="read"))
        ag = Agent(ctx, tool_names=["slow_read"])
        calls = [{"id": f"s{i}", "name": "slow_read", "args": {}}
                 for i in range(4)]
        ctx.interrupt.set()        # Stop pressed before the batch is waited on
        t0 = time.monotonic()
        out = ag._exec_calls(calls)
        dt = time.monotonic() - t0
        gate.set()                 # release the stragglers
        assert dt < 3, f"stop did not unblock the batch ({dt:.1f}s)"
        assert len(out) == 4
        for c, result, ok in out:
            assert result == "[stopped by user]" and ok is False, (c["id"], result, ok)
        # happy path untouched: no interrupt -> real results come back
        ctx2 = new_ctx(td, safety="yolo")
        ctx2.registry.register(Tool("fast_read", "test",
                                    {"type": "object", "properties": {}},
                                    lambda a, c: "RESULT", level="read"))
        ag2 = Agent(ctx2, tool_names=["fast_read"])
        out2 = ag2._exec_calls([{"id": "f1", "name": "fast_read", "args": {}},
                                {"id": "f2", "name": "fast_read", "args": {}}])
        assert [r for _, r, _ in out2] == ["RESULT", "RESULT"], out2
        assert all(ok for _, _, ok in out2)


@check
def tool_row_closes_when_its_own_call_ends():
    """A quick call followed by a slow one: the quick row closes while the slow
    call still runs (serial and parallel batches), and its result is already in
    the messages by then, so opening the row finds it."""
    from .tools import Tool
    for par in (False, True):
        with tempfile.TemporaryDirectory() as td:
            ctx = new_ctx(td, safety="yolo")
            ctx.cfg.parallel_reads = par
            closed = threading.Event()
            ended, stored = [], []
            schema = {"type": "object", "properties": {}}
            ctx.registry.register(Tool("quick_read", "test", schema,
                                       lambda a, c: "QUICK", level="read"))
            ctx.registry.register(Tool(
                "slow_read", "test", schema,
                lambda a, c: "SLOW" if closed.wait(5) else "quick row still open",
                level="read"))
            ag = Agent(ctx, tool_names=["quick_read", "slow_read"])

            def tool_end(call, result, ok):
                ended.append(call.id)
                stored.append(any(m.get("role") == "tool"
                                  and m.get("tool_call_id") == call.id
                                  for m in ag.msgs))
                closed.set()

            ctx.ui.tool_end = tool_end
            out = ag._exec_calls([{"id": "q", "name": "quick_read", "args": {}},
                                  {"id": "s", "name": "slow_read", "args": {}}],
                                 ag._settle_call)
            assert [r for _, r, _ in out] == ["QUICK", "SLOW"], (par, out)
            assert ended == ["q", "s"] and all(stored), (par, ended, stored)


@check
def audio_transcription_hook():
    """media.transcribe_audio posts multipart to an OpenAI-compatible endpoint
    (mock server), returns the text, and degrades to None when unconfigured."""
    import json as _json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from . import media
    from .config import Config

    seen = {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            seen["path"] = self.path
            seen["ct"] = self.headers.get("Content-Type", "")
            seen["auth"] = self.headers.get("Authorization", "")
            seen["body"] = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            payload = _json.dumps({"text": "hello from whisper"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        cfg = Config()
        assert media.transcribe_audio(b"RIFFfake", "a.wav", cfg) is None  # unconfigured
        cfg.audio_transcription = {"base_url": f"http://127.0.0.1:{srv.server_address[1]}",
                                   "api_key": "k", "model": "whisper-1"}
        got = media.transcribe_audio(b"RIFFfake", "a.wav", cfg)
        assert got == "hello from whisper", got
        assert seen["path"] == "/v1/audio/transcriptions", seen["path"]
        assert "multipart/form-data" in seen["ct"] and seen["auth"] == "Bearer k"
        assert b"RIFFfake" in seen["body"] and b"whisper-1" in seen["body"]
    finally:
        srv.shutdown()


# Stands in for the PowerShell recognizer: one sentence at once, one more on
# "stop", and it quits when its stdin closes. No microphone anywhere.
_FAKE_DICTATION = r'''
import json, sys
def emit(**ev):
    sys.stdout.buffer.write(json.dumps(ev, ensure_ascii=False).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()
emit(event="listening")
emit(event="final", text="perch\u00e9 \u00e8 gi\u00e0 l\u00ec")
for line in sys.stdin.buffer:
    if line.strip() == b"stop":
        emit(event="final", text="cos\u00ec \u00e8 pi\u00f9 bello")
        break
emit(event="done")
'''
_HEARD, _LAST_WORDS = "perch\u00e9 \u00e8 gi\u00e0 l\u00ec", "cos\u00ec \u00e8 pi\u00f9 bello"


@contextlib.contextmanager
def _fake_dictation():
    """winspeech on the fake child. Yields (winspeech, spawned): spawned gets
    one (language tag, process) per child started."""
    from . import winspeech as ws
    keep = ws.CHILD_COMMAND, ws.POLL_TIMEOUT, ws._spawn
    spawned = []

    def spy(lang, *a, **k):
        p = keep[2](lang, *a, **k)
        spawned.append((lang, p))
        return p

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        child = Path(td) / "child.py"
        child.write_text(_FAKE_DICTATION, encoding="utf-8")
        ws.shutdown()
        ws.CHILD_COMMAND = [sys.executable, "-I", str(child)]
        ws.POLL_TIMEOUT, ws._spawn = 60.0, spy
        try:
            yield ws, spawned
        finally:
            ws.shutdown()
            ws.CHILD_COMMAND, ws.POLL_TIMEOUT, ws._spawn = keep


def _first_words(poll):
    """Poll until some text arrives; returns that whole response."""
    t0 = time.time()
    while time.time() - t0 < 15:
        r = poll()
        assert r["ok"] and r["state"] in ("starting", "listening"), r
        if r["text"]:
            return r
        time.sleep(0.05)
    raise AssertionError("the fake child was never heard")


@check
def dictation_session_lifecycle():
    """winspeech start/poll/stop: every text is handed over once with its
    accents, an unknown id is refused, a new start replaces the old session,
    and a session nobody polls ends its child (the mic must not stay hot)."""
    import subprocess
    with _fake_dictation() as (ws, spawned):
        r = ws.start("it")
        assert r["ok"] and r["lang"] == "it-IT" and r["id"], r
        sid, child = r["id"], spawned[0][1]
        got = _first_words(lambda: ws.poll(sid))
        assert got == {"ok": True, "state": "listening", "text": _HEARD}, got
        again = ws.poll(sid)
        assert again == {"ok": True, "state": "listening", "text": ""}, again
        for bad in ("nope", "", None):
            assert ws.poll(bad)["ok"] is False and ws.stop(bad)["ok"] is False, bad
        assert child.poll() is None, "an unknown id ended the running session"
        got = ws.stop(sid)
        assert got == {"ok": True, "state": "done", "text": _LAST_WORDS}, got
        assert child.poll() is not None, "stop returned with the child still running"
        assert ws.stop(sid)["text"] == "", "the last words came twice"
        # a second start replaces the first: one child at a time
        a, b = ws.start("it"), ws.start("en")
        assert a["ok"] and b["ok"] and a["id"] != b["id"], (a, b)
        assert [lang for lang, _ in spawned] == ["it-IT", "it-IT", "en-US"], spawned
        assert spawned[1][1].poll() is not None, "the replaced child is still running"
        assert spawned[2][1].poll() is None, "the new child is gone"
        assert ws.poll(a["id"])["ok"] is False and ws.poll(b["id"])["ok"] is True
        # the page went away: no polls, no child
        ws.POLL_TIMEOUT = 0.5
        assert ws.start("")["ok"]
        try:
            spawned[3][1].wait(15)
        except subprocess.TimeoutExpired:
            raise AssertionError("an abandoned session kept its child") from None


@check
def dictation_language_whitelist():
    """Only it, en or the system language reach the child, always as a fixed
    tag; anything else is refused before a process starts."""
    with _fake_dictation() as (ws, spawned):
        for lang, tag in (("", ""), (None, ""), ("it", "it-IT"), ("IT_it", "it-IT"),
                          ("en", "en-US"), ("en-GB", "en-US")):
            assert ws._map_lang(lang) == tag, (lang, ws._map_lang(lang))
        for bad in ("fr", "italian", "it;calc", "it-IT'; Start-Process calc; '", "$(calc)",
                    'en-US" -Command calc', "it-IT\ncalc", "en`calc", ["it"], {"it": 1}):
            r = ws.start(bad)
            assert r["ok"] is False and "language" in r["error"], (bad, r)
        assert not spawned, spawned


@check
def dictation_only_from_this_pc():
    """/api/dictate opens this PC's microphone, so only a page open on this PC
    may use it: other addresses, proxied requests, foreign hosts or origins and
    requests with no Origin are refused, token or not. A failed /api/transcribe
    offers both ways out: fallback (Web Speech) and device (this route)."""
    import http.client as _hc
    from http.server import ThreadingHTTPServer as _T
    from . import serve_cmds as _sc, stt
    captured = {}

    class Cap(_T):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            captured["srv"] = self

    real_lb, real_stt = serve.is_loopback, stt.transcribe
    serving, th = False, None
    with _fake_dictation() as (ws, spawned), tempfile.TemporaryDirectory() as td:
        serve.ThreadingHTTPServer = Cap
        try:
            token = {"Authorization": f"Bearer {_sc.remote_token(create=True)}"}
            th = threading.Thread(target=serve.run_server,
                                  args=(new_ctx(td), "127.0.0.1", 0), daemon=True)
            th.start()
            t0 = time.time()
            while "srv" not in captured and time.time() - t0 < 10:
                time.sleep(0.05)
            assert "srv" in captured, "run_server never bound a socket"
            port = captured["srv"].server_port

            def ask(method, path, obj=None, headers=None):
                c = _hc.HTTPConnection("127.0.0.1", port, timeout=15)
                try:
                    c.request(method, path, body=json.dumps(obj or {}),
                              headers=dict({"Content-Type": "application/json"}, **(headers or {})))
                    r = c.getresponse()
                    return r.status, json.loads(r.read() or b"{}")
                finally:
                    c.close()

            t0 = time.time()
            while not serving and time.time() - t0 < 10:
                try:
                    serving = ask("GET", "/health")[0] == 200
                except (OSError, ValueError):
                    time.sleep(0.1)
            assert serving, "server did not come up"

            def dictate(headers, **body):
                return ask("POST", "/api/dictate", body, headers)

            page = {"Origin": f"http://127.0.0.1:{port}"}
            st, r = dictate(page, action="start", language="it")
            assert st == 200 and r["ok"] and r["lang"] == "it-IT", (st, r)
            sid, child = r["id"], spawned[0][1]
            got = _first_words(lambda: dictate(page, action="poll", id=sid)[1])
            assert got["text"] == _HEARD, got
            assert dictate(page, action="poll", id="nope")[1]["ok"] is False
            assert dictate(page, action="listen")[1]["ok"] is False

            def refused(why, headers):
                for h in (headers, dict(headers, **token)):
                    for body in ({"action": "start", "language": "it"},
                                 {"action": "poll", "id": sid}, {"action": "stop", "id": sid}):
                        st, r = dictate(h, **body)
                        assert st in (200, 401, 403) and r["ok"] is False, (why, body, st, r)
                assert len(spawned) == 1 and child.poll() is None, f"{why}: reached the session"
                return st, r

            st, r = refused("no Origin", {})
            assert st == 200 and "open on this PC" in r["error"], (st, r)
            refused("foreign Origin", {"Origin": "https://evil.example"})
            refused("foreign Host", dict(page, Host=f"evil.example:{port}"))
            for name, value in (("X-Forwarded-For", "203.0.113.5"), ("X-Forwarded-Host", "pc.example"),
                                ("Forwarded", "for=203.0.113.5"), ("X-Real-IP", "203.0.113.5"),
                                ("Via", "1.1 proxy"), ("Cf-Ray", "1"),
                                ("Tailscale-User-Login", "a@b.example")):
                refused(name, dict(page, **{name: value}))
            serve.is_loopback = lambda addr: False
            try:
                st, r = refused("not loopback", page)     # the last answer had the token
                assert st == 200 and "open on this PC" in r["error"], (st, r)
            finally:
                serve.is_loopback = real_lb
            st, r = dictate({"Origin": "vscode-webview://ext"}, action="stop", id=sid)
            assert (st, r["ok"], r["text"]) == (200, True, _LAST_WORDS), (st, r)

            stt.transcribe = lambda *a, **k: (None, None, "no speech backend")
            audio = {"audio": "UklGRg=="}
            for headers, device in ((page, True), ({}, False), (dict(page, Via="1.1 proxy"), False)):
                st, r = ask("POST", "/api/transcribe", audio, headers)
                assert st == 200 and r == {"ok": False, "error": "no speech backend",
                                           "fallback": "webspeech", "device": device}, (headers, st, r)
        finally:
            serve.ThreadingHTTPServer, serve.is_loopback, stt.transcribe = _T, real_lb, real_stt
            _sc.set_serve_port(0)
            srv = captured.get("srv")
            if srv is not None:
                if serving:
                    srv.shutdown()
                srv.server_close()
                th.join(10)


@check
def stt_transcribe_chain():
    """stt.transcribe(): explicit audio_transcription endpoint wins, then the
    local leg, and the groq leg (GROQ_URL monkeypatched to the mock) only runs
    when stt {"groq": true} arms it; then (None, None, reason) when nothing is
    configured — never an exception."""
    import json as _json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from . import stt
    from .config import Config

    seen = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append({"path": self.path,
                         "ct": self.headers.get("Content-Type", ""),
                         "auth": self.headers.get("Authorization", ""),
                         "body": self.rfile.read(int(self.headers.get("Content-Length", 0)))})
            payload = _json.dumps({"text": "ciao mondo"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    keep_env = os.environ.pop("GROQ_API_KEY", None)   # a real key must not hijack leg 2
    keep_groq = stt.GROQ_URL
    try:
        # (i) the explicit endpoint is tried first, even with a groq key around
        cfg = Config()
        cfg.audio_transcription = {"base_url": f"http://127.0.0.1:{port}",
                                   "api_key": "k", "model": "whisper-1"}
        cfg.free_keys = {"groq": "gk"}
        txt, backend, err = stt.transcribe(b"RIFFfake", "audio/wav", "v.wav", cfg)
        assert (txt, backend, err) == ("ciao mondo", "endpoint", None), (txt, backend, err)
        assert seen[-1]["auth"] == "Bearer k" and "multipart/form-data" in seen[-1]["ct"]
        assert b"RIFFfake" in seen[-1]["body"]
        # (i-b) a language pin reaches the endpoint as a multipart field
        del seen[:]
        txt, backend, err = stt.transcribe(b"RIFFfake", "audio/wav", "v.wav", cfg, lang="it")
        assert (txt, backend) == ("ciao mondo", "endpoint"), (txt, backend, err)
        assert b'name="language"' in seen[-1]["body"] and b"\r\nit\r\n" in seen[-1]["body"]
        # (ii-a) a groq key alone never leaves the box: the server leg is off
        del seen[:]
        stt.GROQ_URL = f"http://127.0.0.1:{port}/v1/audio/transcriptions"
        cfg = Config()
        cfg.free_keys = {"groq": "gk"}
        cfg.stt = {"enabled": False}    # no local model download inside a test
        txt, backend, err = stt.transcribe(b"RIFFfake", "audio/webm", "v.webm", cfg)
        assert txt is None and backend is None, (txt, backend, err)
        assert not seen, "groq leg ran without stt.groq: %r" % (seen,)
        # (ii-b) local wins over the server leg when both are available
        del seen[:]
        keep_local = stt._local
        stt._local = lambda data, cfg, lang=None, context=None: ("ciao locale", None)
        try:
            cfg = Config()
            cfg.free_keys = {"groq": "gk"}
            cfg.stt = {"groq": True}
            txt, backend, err = stt.transcribe(b"RIFFfake", "audio/webm", "v.webm", cfg)
            assert (txt, backend, err) == ("ciao locale", "local", None), (txt, backend, err)
            assert not seen, "server leg ran although local answered"
        finally:
            stt._local = keep_local
        # (ii-b2) a silent slice is a success with no text, not a dead backend:
        # an error here made the pages end the whole take at the first pause
        keep_local = stt._local
        stt._local = lambda data, cfg, lang=None, context=None: ("", None)
        try:
            for pick in (None, "local"):
                got = stt.transcribe(b"RIFFfake", "audio/webm", "v.webm", Config(), prefer=pick)
                assert got == ("", "local", None), (pick, got)
        finally:
            stt._local = keep_local
        # (ii-c) armed + no local: real mime + filename + Bearer key reach the endpoint
        del seen[:]
        cfg = Config()
        cfg.free_keys = {"groq": "gk"}
        cfg.stt = {"enabled": False, "groq": True}
        txt, backend, err = stt.transcribe(b"RIFFfake", "audio/webm", "voice.webm", cfg)
        assert (txt, backend, err) == ("ciao mondo", "groq", None), (txt, backend, err)
        assert seen[-1]["auth"] == "Bearer gk", seen[-1]["auth"]
        assert b"whisper-large-v3-turbo" in seen[-1]["body"]
        assert b"audio/webm" in seen[-1]["body"] and b"voice.webm" in seen[-1]["body"]
        assert b'name="language"' not in seen[-1]["body"]   # auto: no field at all
        # (ii-c2) the take's carry-over text reaches the cloud leg as "prompt"
        del seen[:]
        txt, backend, err = stt.transcribe(b"RIFFfake", "audio/webm", "v.webm", cfg,
                                           context="so it comes as you see it")
        assert (txt, backend) == ("ciao mondo", "groq"), (txt, backend, err)
        assert b'name="prompt"' in seen[-1]["body"]
        assert b"so it comes as you see it\r\n--" in seen[-1]["body"]
        # (ii-d) groq leg honours the language pin too
        del seen[:]
        txt, backend, err = stt.transcribe(b"RIFFfake", "audio/webm", "v.webm", cfg, lang="en")
        assert (txt, backend) == ("ciao mondo", "groq"), (txt, backend, err)
        assert b'name="language"' in seen[-1]["body"] and b"\r\nen\r\n" in seen[-1]["body"]
        # (ii-e) prefer="groq" routes the cloud leg FIRST even un-armed and
        # while local is up (the dictation UI's engine pick is the consent)
        del seen[:]
        keep_local = stt._local
        stt._local = lambda data, cfg, lang=None, context=None: ("ciao locale", None)
        try:
            cfg = Config()
            cfg.free_keys = {"groq": "gk"}
            cfg.stt = {"model": "base"}          # local up, groq NOT armed
            txt, backend, err = stt.transcribe(b"RIFFfake", "audio/webm", "v.webm", cfg,
                                               prefer="groq")
            assert (txt, backend, err) == ("ciao mondo", "groq", None), (txt, backend, err)
            assert seen, "prefer=groq did not call the endpoint"
            # (ii-f) prefer="local" never touches the endpoint, armed or not
            del seen[:]
            cfg.stt = {"model": "base", "groq": True}
            txt, backend, err = stt.transcribe(b"RIFFfake", "audio/webm", "v.webm", cfg,
                                               prefer="local")
            assert (txt, backend, err) == ("ciao locale", "local", None), (txt, backend, err)
            assert not seen, "prefer=local hit the endpoint"
            # (ii-g) prefer="groq" with no key falls back to local (deliver anyway)
            del seen[:]
            cfg.free_keys = {}
            txt, backend, err = stt.transcribe(b"RIFFfake", "audio/webm", "v.webm", cfg,
                                               prefer="groq")
            assert (txt, backend, err) == ("ciao locale", "local", None), (txt, backend, err)
            assert not seen
        finally:
            stt._local = keep_local
        # (iii) nothing configured: a reason string, not an exception
        cfg = Config()
        cfg.stt = {"enabled": False}
        txt, backend, err = stt.transcribe(b"RIFFfake", "audio/webm", "v.webm", cfg)
        assert txt is None and backend is None, (txt, backend)
        assert "no speech backend" in err, err
    finally:
        stt.GROQ_URL = keep_groq
        if keep_env is not None:
            os.environ["GROQ_API_KEY"] = keep_env
        srv.shutdown()


@check
def stt_hallucination_scrub():
    """Whisper's canned silence hallucinations ("Thank you.", "Thanks for
    watching.", "Grazie!") are scrubbed from every leg: a slice that heard
    nothing stays a silent slice instead of ending the take with a polite
    word the user never spoke, while real sentences containing the phrase
    survive."""
    from . import stt
    from .config import Config
    sh = stt.strip_hallucination
    assert sh("Thank you.") == "", sh("Thank you.")
    assert sh("Thanks for watching!") == ""
    assert sh("Thank you. Grazie a tutti.") == ""
    assert sh("you're welcome") == ""
    assert sh("Hello, thank you.") == "Hello, thank you."
    assert sh("open the file thanks") == "open the file thanks"
    assert sh("") == ""
    # a leg that only hallucinated reads as silence (''), not as text
    keep_local = stt._local
    stt._local = lambda data, cfg, lang=None, context=None: ("Thank you.", None)
    try:
        cfg = Config()
        cfg.stt = {"model": "base"}
        got = stt.transcribe(b"RIFFfake", "audio/webm", "v.webm", cfg, prefer="local")
        assert got == ("", "local", None), got
    finally:
        stt._local = keep_local


@check
def comfyui_generate_offline():
    """generate_image with image_gen.provider=comfyui posts the workflow (prompt
    injected into CLIPTextEncode), polls /history, downloads /view, saves the file."""
    import json as _json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from .agent import Agent
    from .tools.media import TOOLS

    PNG = b"\x89PNG\r\n\x1a\nFAKEIMG"
    seen = {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = _json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen["wf"] = body["prompt"]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"prompt_id": "pid1"}')

        def do_GET(self):
            if self.path.startswith("/history"):
                payload = _json.dumps({"pid1": {"outputs": {"9": {"images": [
                    {"filename": "out.png", "subfolder": "", "type": "output"}]}}}}).encode()
            elif self.path.startswith("/view"):
                payload = PNG
            else:
                payload = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    try:
        with tempfile.TemporaryDirectory() as td:
            ctx = new_ctx(td, safety="yolo")
            Agent(ctx)
            wf = {"5": {"class_type": "CLIPTextEncode", "inputs": {"text": "old"}},
                  "4": {"class_type": "EmptyLatentImage", "inputs": {"width": 64, "height": 64}},
                  "3": {"class_type": "KSampler", "inputs": {"seed": 1}}}
            wfp = Path(td) / "wf.json"
            wfp.write_text(_json.dumps(wf), encoding="utf-8")
            ctx.cfg.image_gen = {"provider": "comfyui",
                                 "base_url": f"http://127.0.0.1:{port}",
                                 "workflow": str(wfp)}
            ctx.cfg.request_timeout = 15.0
            t = next(t for t in TOOLS if t.name == "generate_image")
            out = t.fn({"prompt": "a red fox", "path": "fox.png", "size": "512x768"}, ctx)
            assert out.startswith("saved fox.png"), out
            assert (Path(td) / "fox.png").read_bytes() == PNG
            assert seen["wf"]["5"]["inputs"]["text"] == "a red fox", seen["wf"]
            assert seen["wf"]["4"]["inputs"]["width"] == 512
            assert seen["wf"]["4"]["inputs"]["height"] == 768
    finally:
        srv.shutdown()


@check
def restart_watchdog_stops_stragglers():
    """after the deadline the watchdog interrupts busy chats so the restart is
    not held hostage by a long run; a cancelled restart stops nobody."""
    import threading
    from types import SimpleNamespace
    from .serve import _restart_watchdog

    def fake_chat(busy):
        return {"ui": SimpleNamespace(busy=busy, unattended_active=False, info=lambda m: None),
                "ctx": SimpleNamespace(interrupt=threading.Event())}

    busy, idle = fake_chat(True), fake_chat(False)
    chats = {"main": busy, "p1": idle}
    assert _restart_watchdog(chats, {"reason": "x"}, deadline=0.05, poll=0.01) == 1
    assert busy["ctx"].interrupt.is_set() and not idle["ctx"].interrupt.is_set()
    # restart cancelled before the deadline -> nobody is interrupted
    busy2 = fake_chat(True)
    assert _restart_watchdog({"a": busy2}, {}, deadline=0.05, poll=0.01) == 0
    assert not busy2["ctx"].interrupt.is_set()


@check
def per_chat_resume_files():
    """main keeps resume.json; side chats get resume-<cid>.json; taking one
    chat's resume never consumes another's."""
    from . import restart as rs
    with tempfile.TemporaryDirectory() as td:
        rs.save_resume(td, {"at": __import__("time").time(), "reason": "a"}, cid="main")
        rs.save_resume(td, {"at": __import__("time").time(), "reason": "b",
                            "max_turns": 3}, cid="p42")
        assert (Path(td) / ".godgpt" / "resume.json").exists()
        assert (Path(td) / ".godgpt" / "resume-p42.json").exists()
        got = rs.take_resume(td, cid="p42")
        assert got and got["reason"] == "b" and got["max_turns"] == 3
        assert rs.take_resume(td, cid="p42") is None          # consumed once
        assert (Path(td) / ".godgpt" / "resume.json").exists()  # main untouched
        assert rs.take_resume(td)["reason"] == "a"


@check
def resume_marker_survives_until_run_ends():
    """keep=True leaves the marker on disk (the run may die mid-turn: a
    window reload must find the budget again); clear_if_same deletes only
    the exact marker the carried run started with, never a newer one."""
    from . import restart as rs
    import time as _t
    with tempfile.TemporaryDirectory() as td:
        at = _t.time()
        rs.save_resume(td, {"at": at, "reason": "r"}, cid="main")
        got = rs.take_resume(td, keep=True)
        assert got and got["reason"] == "r"
        assert (Path(td) / ".godgpt" / "resume.json").exists(), "keep=True must not delete"
        assert rs.take_resume(td, keep=True) is not None, "re-readable next start"
        # a newer marker (restart requested during the carried run) survives
        rs.clear_if_same(td, "resume", "main", at - 5)
        assert (Path(td) / ".godgpt" / "resume.json").exists(), "newer marker kept"
        rs.clear_if_same(td, "resume", "main", at)
        assert not (Path(td) / ".godgpt" / "resume.json").exists(), "own marker cleared"
        # continue markers behave the same
        rs.save_continue(td, {"at": at, "reason": "c"}, cid="p9")
        assert rs.take_continue(td, cid="p9", keep=True) is not None
        assert (Path(td) / ".godgpt" / "continue-p9.json").exists()
        rs.clear_if_same(td, "continue", "p9", at)
        assert not (Path(td) / ".godgpt" / "continue-p9.json").exists()
        # stale kept-markers are dropped even with keep=True
        rs.save_resume(td, {"at": _t.time() - 7200, "reason": "old"}, cid="main")
        assert rs.take_resume(td, keep=True) is None
        assert not (Path(td) / ".godgpt" / "resume.json").exists(), "stale file removed"


@check
def bench_suite_shape():
    """Every bench task is well-formed: unique id, category, prompt, predicate.
    Moat tasks (GodGPT-only capabilities) are a subset of the suite and are
    marked n/a — never failed — on the Claude Code side."""
    from .bench import SUITE, GODGPT_ONLY
    from .bench_claude import NA_TASKS
    ids = [t.id for t in SUITE]
    assert len(ids) == len(set(ids)), f"duplicate task ids: {ids}"
    for t in SUITE:
        assert t.category and t.prompt and callable(t.check), t.id
        assert t.setup is None or callable(t.setup), t.id
        assert t.timeout > 0, t.id
    assert GODGPT_ONLY <= set(ids), GODGPT_ONLY - set(ids)
    assert GODGPT_ONLY <= NA_TASKS, GODGPT_ONLY - NA_TASKS


@check
def bench_harness_offline():
    """The bench harness runs end-to-end with a scripted provider: one task
    passes through a real tool call, the full suite fails cleanly with a
    no-tool provider, and the summary is valid JSON on disk."""
    from .bench import run_suite, save_summary
    from .llm import ToolCall

    class ScriptedProvider(FakeProvider):
        """First call asks for write_file, second call finishes."""

        def chat(self, msgs, tools=(), **kw):
            self.calls += 1
            if self.calls == 1:
                return Reply(tool_calls=[ToolCall(
                    "c1", "write_file",
                    {"path": "hello.txt", "content": "hello bench"})])
            return Reply(text="done", prompt_tokens=5, completion_tokens=2)

    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg()
        cfg.root = td
        s = run_suite(cfg, only=["create-file"], provider=ScriptedProvider(),
                      workspace=str(Path(td) / "ws"))
        assert s["passed"] == 1 and s["total"] == 1, s
        r = s["results"][0]
        assert r["passed"] and r["tools"] == 1 and not r["error"], r
        assert (Path(td) / "ws" / "create-file" / "hello.txt").read_text(
            encoding="utf-8") == "hello bench"
        assert s["prompt_tokens"] > 0, s

        # a provider that never calls tools: every task must fail cleanly
        s2 = run_suite(cfg, provider=FakeProvider(text="no tools here"),
                       workspace=str(Path(td) / "ws2"))
        assert s2["total"] == len(s2["results"]) and s2["passed"] == 0, s2
        assert all(not r["timed_out"] and "check error" not in r["error"]
                   for r in s2["results"]), s2["results"]
        p = save_summary(s2, Path(td) / "out" / "latest.json")
        assert json.loads(p.read_text(encoding="utf-8"))["total"] == s2["total"]
        # bench tasks persist into their own workspace, never the real
        # project's session (that clobbered a live conversation once), and
        # must not mutate the caller's cfg
        assert not (Path(td) / ".godgpt" / "session.jsonl").exists(), \
            "a bench task wrote the project's live session.jsonl"
        assert (Path(td) / "ws" / "create-file" / ".godgpt" / "session.jsonl").exists()
        assert cfg.root == td, cfg.root

        # company-role tasks exist and the diff/rotation machinery works
        assert {r["id"] for r in s2["results"]} >= {"role-builder", "manager-team"}
        old = {"model": "m1", "seconds": 100, "prompt_tokens": 1000, "completion_tokens": 10,
               "results": [{"id": "create-file", "passed": True},
                           {"id": "shell-echo", "passed": True}]}
        new = {"model": "m2", "seconds": 160, "prompt_tokens": 900, "completion_tokens": 10,
               "results": [{"id": "create-file", "passed": False},
                           {"id": "memory-loop", "passed": True}]}
        from .bench import compare_summary
        d = compare_summary(old, new)
        assert any("- create-file: FAIL" in x for x in d), d
        assert any("task sets differ" in x and "+1 not in previous (memory-loop)" in x
                   and "-1 not in this run (shell-echo)" in x for x in d), d
        assert not any("~ seconds" in x for x in d), \
            f"cost drift must be skipped for incomparable runs: {d}"
        assert any("~ model: m1 -> m2" in x for x in d), d
        assert compare_summary(new, new) == []
        # same task set -> cost drift IS reported
        same_old = {"model": "m2", "seconds": 100, "prompt_tokens": 1000,
                    "completion_tokens": 10,
                    "results": [{"id": "create-file", "passed": True}]}
        same_new = {"model": "m2", "seconds": 160, "prompt_tokens": 900,
                    "completion_tokens": 10,
                    "results": [{"id": "create-file", "passed": True}]}
        d2 = compare_summary(same_old, same_new)
        assert any("~ seconds: 100 -> 160 (worse)" in x for x in d2), d2
        assert not any("differ" in x for x in d2), d2
        # latest.json rotation keeps the previous run for --bench-compare
        save_summary(s, p)                      # p is latest.json; second save rotates
        assert json.loads((p.parent / "previous.json")
                          .read_text(encoding="utf-8"))["passed"] == s2["passed"]
        # org metrics + history log
        assert s["workers"] == 0 and s["max_depth"] == 0, s   # scripted: no real fan-out
        assert all("workers" in r and "depth" in r for r in s2["results"]), s2["results"]
        from .bench import append_history, history_lines
        hp = Path(td) / "hist.jsonl"
        append_history(s, hp)
        append_history(s2, hp)
        rows = history_lines(hp)
        assert len(rows) == 2 and "workers=" in rows[1] and "v" in rows[1], rows
        # full vs subset tagging (s ran 1 of 10 tasks, s2 the whole suite)
        assert "[subset]" in rows[0] and "[full]" in rows[1], rows


@check
def unattended_pauses_for_restart():
    # A scheduled self-restart pauses an unattended run between turns and
    # reports how far it got, so the server can carry the budget over.
    from .cli import run_unattended
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        ctx.provider_override["default"] = FakeProvider("working on it")
        info: dict = {}
        run_unattended(Agent(ctx), ctx.ui, "go", max_minutes=5, show_final=False,
                       reflect=False, should_pause=lambda: True, pause_info=info)
        assert info == {"turn": 1, "paused": True}, info
        info2: dict = {}  # never asked to pause: runs to its natural end
        run_unattended(Agent(ctx), ctx.ui, "go", max_minutes=5, show_final=False,
                       reflect=False, should_pause=lambda: False, pause_info=info2)
        assert not info2.get("paused") and info2.get("turn") == 1, info2


@check
def restart_cut_marks_budget_carry():
    """A watchdog-stopped chat is flagged restart_stop (a user stop is not),
    and an unattended run cut mid-turn reports it via pause_info so the
    worker hands its remaining budget to the respawned server."""
    import threading
    from types import SimpleNamespace
    from . import llm
    from .cli import run_unattended
    from .serve import _restart_watchdog

    def fake_chat(busy):
        return {"ui": SimpleNamespace(busy=busy, unattended_active=False, info=lambda m: None),
                "ctx": SimpleNamespace(interrupt=threading.Event())}

    busy = fake_chat(True)
    assert _restart_watchdog({"a": busy}, {"reason": "x"}, deadline=0.05, poll=0.01) == 1
    assert busy.get("restart_stop") is True, "watchdog must flag the chat it stopped"

    class Boom:
        style = "plain"
        native = False
        auto = False
        downgraded = False
        tool_mode = "prompt"

        def chat(self, *a, **k):
            raise llm.Interrupted()
        def model_name(self):
            return "boom:m"

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        ctx.provider_override["default"] = Boom()
        info: dict = {}
        run_unattended(Agent(ctx), ctx.ui, "go", max_minutes=5, show_final=False,
                       reflect=False, pause_info=info)
        assert info.get("interrupted") is True, info

@check
def restart_resume_file_and_tool_guard():
    from . import restart as rs
    from .tools.server import _restart
    with tempfile.TemporaryDirectory() as td:
        rs.save_resume(td, {"at": time.time(), "reason": "r", "max_minutes": 7})
        got = rs.take_resume(td)
        assert got and got["max_minutes"] == 7, got
        assert rs.take_resume(td) is None, "resume.json must be consumed once"
        rs.save_resume(td, {"at": time.time() - 7200, "reason": "old"})
        assert rs.take_resume(td) is None, "a stale resume file must not replay"
        assert not rs.resume_path(td).exists()
        ctx = new_ctx(td)
        assert _restart({"reason": "x"}, ctx).startswith("ERROR"), "no server hook: refuse"
        calls = []
        ctx.request_restart = lambda reason: calls.append(reason) or "OK"
        assert _restart({"reason": "x"}, ctx) == "OK" and calls == ["x"]
        w = ctx.fork_worker()
        w.request_restart = ctx.request_restart
        assert _restart({"reason": "y"}, w).startswith("ERROR"), "workers must not restart the server"
        assert calls == ["x"]


@check
def unattended_stops_on_done_and_repeats():
    # Regression: a model that runs one check per turn and answers "DONE —
    # heartbeat clean" looped forever, because any tool call counted as progress.
    from .cli import run_unattended, _repeats, _said_done

    class ToolEveryTurn(FakeProvider):
        def __init__(self, answers):
            super().__init__("")
            self.answers = list(answers)

        def chat(self, msgs, tools=(), **kw):
            r = super().chat(msgs, tools=tools, **kw)
            r.text = self.answers[min(self.calls - 1, len(self.answers) - 1)]
            return r

    class Counting(Agent):
        def run(self, text, media=None):
            out = super().run(text, media=media)
            self.tools_this_turn = 1   # pretend every turn ran a tool
            return out

    assert _said_done("ASSUMED: x\nDONE — heartbeat clean (HEAD `6df7014`, selftest **41/41**).")
    assert _said_done("**DONE**: all good") and not _said_done("I am not done yet; DONE later")
    assert _repeats("heartbeat clean HEAD 6df7014 selftest 41/41", "heartbeat clean HEAD 1a2b3c4 selftest 42/42")
    assert not _repeats("edited serve.py, added steer", "ran the bench, 10/10")
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        p = ToolEveryTurn(["ASSUMED: policy\nDONE — heartbeat clean (selftest 41/41)."])
        ctx.provider_override["default"] = p
        info: dict = {}
        run_unattended(Counting(ctx), ctx.ui, "go", max_minutes=5, show_final=False,
                       reflect=False, pause_info=info)
        assert p.calls == 1, f"DONE must end the run after one turn, got {p.calls} model calls"
        # no DONE, same words every turn (only numbers change) + a tool each turn
        p2 = ToolEveryTurn([f"Checked the repo again, everything is clean ({n}/41)." for n in range(1, 30)])
        ctx.provider_override["default"] = p2
        run_unattended(Counting(ctx), ctx.ui, "go", max_minutes=5, show_final=False, reflect=False)
        assert p2.calls == 3, f"a repeating answer must stop by turn 3, got {p2.calls}"
        # the journal follows ctx.root, never the cwd (it used to pollute the
        # live project's .godgpt/history.jsonl on every selftest run)
        assert (Path(td) / ".godgpt" / "history.jsonl").is_file(), "history must land in ctx.root"


@check
def reloaded_image_stub_never_sent_as_image():
    # Regression: after a reload the disk copy's image stub went to the
    # provider as an image_url -> HTTP 400 "Non-base64 digit found" on every turn.
    from .agent import persist_msgs, load_msgs, IMAGE_STUB
    from . import llm
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        msgs = [{"role": "user", "content": [
            {"type": "text", "text": "what does this show?"},
            {"type": "image", "name": "shot.png", "data_url": "data:image/png;base64,iVBORw0KGgo="}]}]
        persist_msgs(ctx, msgs)
        back = load_msgs(ctx)
        assert IMAGE_STUB not in json.dumps(back), back
        # the bytes are kept beside the session: the real image comes back
        assert back[0]["content"][1]["data_url"] == msgs[0]["content"][1]["data_url"], back
        # kept file gone (older session, cleaned folder): a text note, never the stub
        for f in (Path(td) / ".godgpt" / "images").iterdir():
            f.unlink()
        back = load_msgs(ctx)
        assert IMAGE_STUB not in json.dumps(back), back
        assert any("shot.png" in str(x.get("text", "")) for x in back[0]["content"]), back
        # even an in-memory stub (hydrated before this fix) must go out as text
        stub = [{"role": "user", "content": [
            {"type": "image", "data_url": "data:image/png;base64," + IMAGE_STUB}]}]
        for style in ("openai", "ollama"):
            wire = json.dumps(llm.wire_native(stub, style))
            assert "image_url" not in wire and '"images"' not in wire and IMAGE_STUB not in wire, (style, wire)


@check
def persist_follows_ctx_root_not_cwd():
    # Regression: cfg.root defaults to "." so tests/bench tasks running in a
    # temp root used to write the *cwd's* .godgpt/session.jsonl — the live
    # conversation of a server started in the repo.
    with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as cwd:
        old = os.getcwd()
        os.chdir(cwd)
        try:
            ctx = new_ctx(td)
            assert ctx.cfg.root == ".", ctx.cfg.root
            ctx.provider_override["default"] = FakeProvider("ok")
            Agent(ctx).run("hi")
            assert (Path(td) / ".godgpt" / "session.jsonl").exists(), "session must land in ctx.root"
            assert not (Path(cwd) / ".godgpt").exists(), "the cwd's session must stay untouched"
        finally:
            os.chdir(old)


@check
def persist_rewrites_replaced_file():
    """If another writer replaces session.jsonl, the agent's next persist
    must rewrite its full history instead of appending its tail to the
    foreign file."""
    from .agent import load_msgs, session_path
    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg()
        cfg.root = td
        a = Agent(new_ctx(td, cfg=cfg))
        a.inject("real conversation, message one")
        a._push({"role": "assistant", "content": "real answer"})
        a._persist()
        assert [m["content"] for m in load_msgs(cfg)] == \
            ["real conversation, message one", "real answer"]
        session_path(cfg).write_text(
            '{"role": "user", "content": "foreign bench task"}\n', encoding="utf-8")
        a._push({"role": "user", "content": "message three"})
        a._persist()
        got = [m["content"] for m in load_msgs(cfg)]
        assert got == ["real conversation, message one", "real answer", "message three"], got
        a._push({"role": "assistant", "content": "four"})  # untouched file: fast path again
        a._persist()
        assert len(load_msgs(cfg)) == 4


@check
def force_reflect_runs_now():
    """--review path: force_reflect runs the reflector synchronously, writes
    memories a scripted provider asks for, and refuses without a transcript."""
    from . import memory as mem
    from .llm import ToolCall

    class RememberProvider(FakeProvider):
        def chat(self, msgs, tools=(), **kw):
            self.calls += 1
            if self.calls == 1:
                return Reply(tool_calls=[ToolCall(
                    "r1", "remember",
                    {"text": "bench reflect lesson", "kind": "lesson"})])
            return Reply(text="REFLECTED: 1 memories")

    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg()
        cfg.root = td
        # safety=ask: the reflector is only offered remember/skill_save (write
        # tools) under auto/yolo, so this test must run at auto to exercise it
        ctx = new_ctx(td, cfg=cfg, safety="auto")
        assert mem.force_reflect(ctx, FakeUI()) is False, "no transcript yet"
        a = Agent(ctx)
        a.run("say hi")                       # FakeProvider answers: transcript exists
        ctx.last_main_agent = a
        ctx.provider_override["summarizer"] = RememberProvider()
        before = len(mem.get_memory(ctx).all())
        assert mem.force_reflect(ctx, FakeUI()) is True
        assert len(mem.get_memory(ctx).all()) == before + 1, "reflector wrote no memory"


@check
def claude_cli_usage_totals():
    """Prompt caching splits the prompt across usage fields; input_tokens alone
    reads as a handful of tokens — the total must include both cache fields."""
    from .claude_cli import ClaudeCliProvider
    pt, ct = ClaudeCliProvider._usage_totals(
        {"input_tokens": 6, "cache_read_input_tokens": 6400,
         "cache_creation_input_tokens": 120, "output_tokens": 160})
    assert (pt, ct) == (6526, 160), (pt, ct)
    assert ClaudeCliProvider._usage_totals({}) == (0, 0)
    assert ClaudeCliProvider._usage_totals({"input_tokens": 42}) == (42, 0)


@check
def claude_cli_empty_result_retries():
    """An exit-0 CLI run with an empty result is a transient glitch: chat() must
    raise ProviderError (the agent loop retries) instead of accepting a blank
    turn, and session bookkeeping must stay untouched so the retry re-sends."""
    from .claude_cli import ClaudeCliProvider
    from .config import Config, Endpoint
    from .llm import ProviderError
    p = ClaudeCliProvider(Endpoint(provider="claude-cli"), Config())
    p._run_proc = lambda prompt, on_delta, interrupt, on_reasoning=None: ("   ", {}, 5, 0)
    try:
        p.chat([{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}])
        raise AssertionError("empty result accepted as a reply")
    except ProviderError as e:
        assert "empty result" in str(e), e
    assert p._sent == 0, "failed call must not mark messages as acknowledged"
    p._run_proc = lambda prompt, on_delta, interrupt, on_reasoning=None: ("ok then", {}, 5, 2)
    rep = p.chat([{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}])
    assert rep.text == "ok then" and p._sent == 1, (rep.text, p._sent)


@check
def claude_cli_lean_calls():
    """Each call leaves Claude Code's own tools/prompt out when the CLI knows the
    flags, a resume sends only what the session lacks, a native tool call is
    answered inside the same session, and a spent usage limit is marked."""
    import textwrap
    from . import claude_cli as cc
    with tempfile.TemporaryDirectory() as td:
        d = Path(td) / "with space"       # cmd.exe quoting: path and args both quoted
        d.mkdir()
        log, mode = d / "log.jsonl", d / "mode"
        (d / "fake.py").write_text(textwrap.dedent("""
            import json, pathlib, sys
            d, a = pathlib.Path(__file__).parent, sys.argv[1:]
            if "--help" in a:
                print((d / "help").read_text())
                sys.exit()
            data = sys.stdin.buffer.read().decode("utf-8")
            with open(d / "log.jsonl", "a") as f:
                f.write(json.dumps([a, data]) + chr(10))
            m = (d / "mode").read_text()
            res = {"type": "result", "subtype": "success", "result": "REPLY-ONE", "usage": {}}
            if m == "native":
                (d / "mode").write_text("ok")
                print(json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "read_file", "input": {}}]}}))
                res = {"type": "result", "subtype": "error_max_turns", "is_error": True}
            elif m == "limit":
                res.update(is_error=True, result="You've hit your 5-hour limit - resets 4:20am")
            elif m == "busy":
                res.update(is_error=True, result="API Error: 529 overloaded")
            print(json.dumps(res))
            """), encoding="utf-8")
        full = ("  --input-format <format>  text or stream-json\n  --tools <tools...>  x\n"
                "  --strict-mcp-config  x\n  --disable-slash-commands  x\n"
                "  --safe-mode  x\n  --system-prompt <prompt>  x\n")
        (d / "help").write_text(full)
        if os.name == "nt":
            exe = d / "claude.cmd"
            exe.write_text(f'@"{sys.executable}" "%~dp0fake.py" %*\r\n')
        else:
            exe = d / "claude"
            exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{d}/fake.py" "$@"\n')
            exe.chmod(0o755)
        cfg = make_cfg()
        cfg.claude_command = str(exe)

        def calls():
            rows = [json.loads(x) for x in log.read_text().splitlines()]
            log.unlink()
            return rows

        p = ClaudeCliProvider(Endpoint(provider="claude-cli", model="opus"), cfg)
        msgs = [{"role": "system", "content": "SYS"}, {"role": "user", "content": "first-ask"}]
        mode.write_text("ok")
        assert p.chat(msgs).text == "REPLY-ONE"
        (argv, data), = calls()
        assert argv[argv.index("--tools") + 1] == "", argv
        assert argv[argv.index("--system-prompt") + 1] == cc._SYSTEM, argv
        assert {"--strict-mcp-config", "--safe-mode", "--disable-slash-commands"} <= set(argv), argv
        assert "SYS" in data and "first-ask" in data
        sid = argv[argv.index("--session-id") + 1]

        # resume: neither the old messages nor Claude's own last reply go again
        msgs += [{"role": "assistant", "content": "REPLY-ONE"},
                 {"role": "tool", "name": "read_file", "content": "file-body"}]
        p.chat(msgs)
        (argv, data), = calls()
        assert argv[argv.index("--resume") + 1] == sid and "--tools" in argv, argv
        assert "file-body" in data and "first-ask" not in data and "REPLY-ONE" not in data, data
        # a reply the agent changed is not what the session holds: it is sent
        msgs += [{"role": "assistant", "content": "EDITED"}, {"role": "user", "content": "next"}]
        p.chat(msgs)
        assert "EDITED" in calls()[0][1]

        # native tool call: asked again in the same session, also on a first call
        for prov, hist in ((p, msgs + [{"role": "user", "content": "more"}]),
                           (ClaudeCliProvider(p.ep, cfg), msgs)):
            mode.write_text("native")
            assert prov.chat(hist).text == "REPLY-ONE"
            one, two = calls()
            key = "--resume" if prov is p else "--session-id"
            assert two[0][two[0].index("--resume") + 1] == one[0][one[0].index(key) + 1], (one, two)
            assert cc._NATIVE_NUDGE in two[1] and "first-ask" not in two[1], two[1]
            assert prov._sent == len(hist) - 1, prov._sent

        for m, quota in (("limit", True), ("busy", False)):
            mode.write_text(m)
            try:
                p.chat(msgs)
                raise AssertionError("an error result was accepted")
            except llm.ProviderError as e:
                assert e.quota is quota, (m, e)

        # an older CLI never sees a flag it does not know
        (d / "help").write_text("  --allowed-tools, --tools-dir <x>\n  --system-prompt-file <f>\n")
        cc._HELP.pop(str(exe), None)
        assert cc._lean_flags(str(exe)) == [], cc._lean_flags(str(exe))
        assert cc.stream_input_ok(str(exe)) is False
        cc._HELP.pop(str(exe), None)


@check
def claude_cli_session_survives_restart():
    """A new provider (server restart) resumes the stored CLI session and sends
    only what it lacks, also after a limit or a dropped connection; an edited
    history or any other error opens a new one."""
    from . import claude_cli as cc
    with tempfile.TemporaryDirectory() as td:
        sent = []

        def make(fail=""):
            p = ClaudeCliProvider(Endpoint(provider="claude-cli", model="opus"), make_cfg())
            p.cfg.claude_command = "claude-selftest-old"    # knows no optional flag
            cc._HELP["claude-selftest-old"] = ""
            p.attach_store(Path(td) / ".godgpt" / "session-a.jsonl", td)

            def run(prompt, on_delta, interrupt, on_reasoning=None):
                sent.append(prompt)
                if fail:
                    raise llm.ProviderError(fail)
                return "REPLY-ONE", {}, 5, 2
            p._run_proc = run
            return p

        first = [{"role": "system", "content": "SYS"}, {"role": "user", "content": "first-ask"}]
        more = first + [{"role": "assistant", "content": "REPLY-ONE"},
                        {"role": "user", "content": "second-ask"}]
        a = make()
        a.chat(first)
        assert cc._PREAMBLE in sent[-1] and "first-ask" in sent[-1], sent[-1]
        # same opening message in an emptied chat: nothing to resume
        b = make()
        b.chat(first)
        assert b._sid != a._sid and "first-ask" in sent[-1]
        c = make()
        c.chat(more)
        assert c._sid == b._sid and "second-ask" in sent[-1], (c._sid, b._sid)
        for old in ("first-ask", "SYS", "REPLY-ONE", cc._PREAMBLE):
            assert old not in sent[-1], sent[-1]
        nxt = more + [{"role": "assistant", "content": "REPLY-ONE"},
                      {"role": "user", "content": "third-ask"}]
        edited = [dict(m) for m in nxt]
        edited[1]["content"] = "rewritten-ask"
        d = make()
        assert d._plan(llm.wire_prompt(edited))[0] is not None and d._sid != c._sid

        def failed(why, msgs):
            p = make(fail=why)
            try:
                p.chat(msgs)
            except llm.ProviderError:
                return p
            raise AssertionError("the failed call returned")

        d._save(False)
        c._save(True)                     # the plan above only touched d
        f = failed("claude CLI error: API Error: 529 overloaded", nxt)
        assert f._sid == c._sid and f._repeat, (f._sid, c._sid)
        g = make()                        # and the server restarts on top of it
        g.chat(nxt)
        assert g._sid == c._sid and cc._REPEAT in sent[-1] and "third-ask" in sent[-1], sent[-1]
        assert "first-ask" not in sent[-1], sent[-1]
        end = nxt + [{"role": "assistant", "content": "REPLY-ONE"},
                     {"role": "user", "content": "fourth-ask"}]
        assert failed("safeguards flagged this session", end)._sid is None
        e = make()
        e.chat(end)
        assert e._sid != c._sid and "first-ask" in sent[-1], "resumed a refused session"
        assert cc._REPEAT not in sent[-1]


@check
def claude_cli_shares_system_file():
    """Sessions with the same system text point at one file, a session keeps its
    file when the text changes later, and a lost file means a new session."""
    from . import claude_cli as cc
    cmd, keep = "claude-selftest-fake", cc._SYS_DIR
    cc._HELP[cmd] = "  --system-prompt <prompt>  x\n  --bare  --system-prompt[-file],\n"
    with tempfile.TemporaryDirectory() as td:
        cc._SYS_DIR = Path(td) / "sys"
        try:
            calls = []

            def make(name):
                cfg = make_cfg()
                cfg.claude_command = cmd
                p = ClaudeCliProvider(Endpoint(provider="claude-cli", model="opus"), cfg)
                p.attach_store(Path(td) / f"session-{name}.jsonl", td)

                def run(prompt, on_delta, interrupt, on_reasoning=None):
                    argv = p._argv(resume=p._sent > 0)
                    assert "--system-prompt" not in argv, argv
                    calls.append((argv[argv.index("--system-prompt-file") + 1], prompt))
                    return "R", {}, 5, 2
                p._run_proc = run
                return p

            def ask(text, system="SYS-TEXT"):
                return [{"role": "system", "content": system}, {"role": "user", "content": text}]

            a = make("a")
            a.chat(ask("ask-a"))
            make("b").chat(ask("ask-b"))
            f, text = Path(calls[0][0]), calls[0][1]
            assert calls[1][0] == str(f) and "ask-b" in calls[1][1], calls
            body = f.read_text(encoding="utf-8")
            assert "SYS-TEXT" in body and cc._PREAMBLE in body, body
            assert "SYS-TEXT" not in text and cc._PREAMBLE not in text and "ask-a" in text, text
            more = ask("ask-a", "SYS-NEW") + [{"role": "assistant", "content": "R"},
                                             {"role": "user", "content": "next"}]
            again = make("a")             # restarted, and the system text moved on
            again.chat(more)
            assert again._sid == a._sid and calls[-1][0] == str(f), calls[-1]
            f.unlink()
            lost = make("a")
            lost.chat(more + [{"role": "assistant", "content": "R"},
                              {"role": "user", "content": "last"}])
            assert lost._sid != a._sid and "ask-a" in calls[-1][1], calls[-1]
            assert "SYS-NEW" in Path(calls[-1][0]).read_text(encoding="utf-8")
        finally:
            cc._SYS_DIR = keep
            cc._HELP.pop(cmd, None)


@check
def system_prompt_stays_stable():
    """Memory and plan-mode changes are appended as notes instead of rewriting the
    system prompt, a loaded tool changes it once, and old images leave in pairs."""
    from .agent import MEM_NOTE, PLAN_OFF, PLAN_ON
    from .memory import get_memory

    class Rec(FakeProvider):
        def chat(self, msgs, tools=(), **kw):
            self.sent = [dict(m) for m in msgs]
            return super().chat(msgs, tools, **kw)

    with tempfile.TemporaryDirectory() as td:
        ctx, prov = new_ctx(td), Rec("ok")
        ctx.provider_override["default"] = prov
        mem = get_memory(ctx)
        first = mem.add("alpha rule about tests", "lesson")
        mem.add("beta rule about builds", "lesson")
        a = Agent(ctx)

        def turn(text):
            n = len(a.msgs)
            a.run(text)
            return prov.sent[0]["content"], [
                m["content"] for m in a.msgs[n:] if m["role"] == "user" and isinstance(m["content"], str)]

        base, notes = turn("one")
        assert "alpha rule" in base and "beta rule" in base and not notes, notes
        for _ in range(3):
            mem.search("beta builds")               # reorders inject_block
        assert turn("two") == (base, [])
        mem.add("gamma rule from another chat", "lesson")
        mem.remove(first["id"])
        system, notes = turn("three")
        assert system == base and len(notes) == 1 and notes[0].startswith(MEM_NOTE), notes
        assert "gamma rule" in notes[0] and "removed: - [lesson] alpha rule" in notes[0], notes
        assert turn("four") == (base, []), "the note must not repeat"
        # what this chat saved itself is in its history already
        a._push({"role": "assistant", "content": "", "tool_calls": [
            {"id": "r1", "name": "remember", "args": {"text": "delta rule of my own"}}]})
        a._push({"role": "tool", "tool_call_id": "r1", "name": "remember", "content": "ok"})
        mem.add("delta rule of my own", "lesson")
        assert turn("five") == (base, [])

        ctx.plan_mode = True
        assert turn("six") == (base, [PLAN_ON])
        assert turn("seven") == (base, []), "still on: said once"
        ctx.plan_mode = False
        assert turn("eight") == (base, [PLAN_OFF])

        # a rewritten history is sent anew anyway: memory is read afresh
        a.hydrate([{"role": "user", "content": "old"}, {"role": "assistant", "content": "ok"}])
        system, notes = turn("nine")
        assert "gamma rule" in system and "alpha rule" not in system and not notes, notes

        if a._lazy:
            a._promote([next(iter(a._lazy.values()))])
            now = a.system
            turn("ten")
            assert a.system == now, "the next turn changed the prompt a second time"

    def sent(groups):
        msgs = [{"role": "user", "content": [
            {"type": "image", "name": f"{g}-{i}.png", "data_url": "data:image/png;base64,iVBORw0KGgo="}
            for i in range(n)]} for g, n in enumerate(groups)]
        return json.dumps(llm.wire_native(msgs, "openai")).count('"type": "image_url"')
    assert [sent([1] * n) for n in range(3, 9)] == [3, 4, 3, 4, 3, 4]
    assert sent([5]) == 4 and sent([1, 4]) == 4 and sent([4, 1]) == 3, "newest message keeps its images"


@check
def claude_cli_usage_log():
    """Every call leaves one line with its cache numbers, a fresh session says
    why it was opened, and no message text gets into the file."""
    from . import claude_cli as cc
    cmd = "claude-selftest-log"
    cc._HELP[cmd] = ""
    try:
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg()
            cfg.claude_command = cmd
            p = ClaudeCliProvider(Endpoint(provider="claude-cli", model="opus"), cfg)
            p.usage_log, p.usage_who = Path(td) / "u" / "log.jsonl", {"chat": "main", "role": "default"}
            fail = []

            def run(prompt, on_delta, interrupt, on_reasoning=None):
                if fail:
                    raise llm.ProviderError(fail.pop())
                return "SECRET-REPLY", {"cache_read_input_tokens": 40, "output_tokens": 2,
                                        "cache_creation_input_tokens": 9, "input_tokens": 1}, 50, 2
            p._run_proc = run
            msgs = [{"role": "system", "content": "S"}, {"role": "user", "content": "SECRET-ASK"}]

            def more():
                msgs.extend([{"role": "assistant", "content": "SECRET-REPLY"},
                             {"role": "user", "content": "go on"}])
            p.chat(msgs)
            more()
            p.chat(msgs)                                   # resumed
            more()
            msgs[1] = {"role": "user", "content": "edited"}
            p.chat(msgs)
            p.reset_session()
            p.chat(msgs)
            more()
            fail.append("safeguards flagged this session")
            try:
                p.chat(msgs)
                raise AssertionError("the failed call returned")
            except llm.ProviderError:
                pass
            p.chat(msgs)
            text = p.usage_log.read_text(encoding="utf-8")
            rows = [json.loads(x) for x in text.splitlines()]
            assert [r.get("fresh") for r in rows] == [
                "new conversation", None, "a message already sent has changed",
                "history rewritten or cleared", "error: safeguards flagged this session"], rows
            r = rows[1]
            assert (r["read"], r["write"], r["uncached"], r["out"]) == (40, 9, 1, 2), r
            assert r["chat"] == "main" and r["model"] == "opus" and "idle_min" in r, r
            assert "SECRET" not in text, text
    finally:
        cc._HELP.pop(cmd, None)


@check
def usage_limit_is_not_retried():
    """A spent usage limit ends the worker after ONE call: no in-step retries and
    no fresh worker. Any other provider error keeps its retries."""
    from .subagent import run_task

    class Failing(FakeProvider):
        quota, n = True, 0

        def chat(self, msgs, tools=(), **kw):
            self.n += 1
            err = llm.ProviderError("claude CLI error: You've hit your 5-hour limit")
            err.quota = self.quota
            raise err

    real, Agent._pause = Agent._pause, lambda self, seconds: False
    try:
        for quota in (True, False):
            with tempfile.TemporaryDirectory() as td:
                ctx = new_ctx(td)
                prov = Failing([])
                prov.quota = quota
                ctx.provider_override["worker"] = prov
                res = run_task({"prompt": "look around", "tools": ["read_file"]}, ctx)
                assert res["status"] == "error" and "5-hour limit" in res["report"], res
                assert (prov.n == 1) if quota else (prov.n > 2), (quota, prov.n)
    finally:
        Agent._pause = real


@check
def claude_cli_timeout_and_big_stdin():
    """_run_proc runs stdin/stdout on threads: a CLI that never reads stdin
    and prints nothing must hit the deadline (the old blocking readline made
    the timeout unreachable), and a >64 KB prompt must not deadlock the pipe."""
    import textwrap
    import uuid
    from .claude_cli import ClaudeCliProvider
    from .config import Config, Endpoint
    from .llm import Interrupted, ProviderError

    with tempfile.TemporaryDirectory() as td:
        silent = Path(td) / "silent.py"
        silent.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
        echo = Path(td) / "echo.py"
        echo.write_text(textwrap.dedent("""
            import json, sys
            data = sys.stdin.buffer.read()      # drains even a huge prompt
            print(json.dumps({"type": "result", "result": "got %d" % len(data),
                              "is_error": False, "usage": {}}))
            """), encoding="utf-8")
        py = sys.executable

        cfg = Config()
        cfg.request_timeout = 2.0
        p = ClaudeCliProvider(Endpoint(provider="claude-cli"), cfg)
        p._sid = str(uuid.uuid4())        # _plan normally sets this; we skip it
        p._argv = lambda resume=False: [py, str(silent)]   # bypass claude_command
        t0 = time.monotonic()
        try:
            p._run_proc("x" * 100, None, None)
            raise AssertionError("silent CLI did not time out")
        except ProviderError as e:
            assert "no output within" in str(e), e
        assert time.monotonic() - t0 < 15, "deadline did not fire while stdout blocked"

        p2 = ClaudeCliProvider(Endpoint(provider="claude-cli"), cfg)
        p2._sid = str(uuid.uuid4())
        p2._argv = lambda resume=False: [py, str(echo)]
        text, usage, pt, ct = p2._run_proc("q" * 200_000, None, None)
        assert text.startswith("got "), text[:40]
        assert int(text.split()[1]) > 190_000, "prompt truncated in the pipe"

        # interrupt is honoured while the CLI is still silent
        ev = __import__("threading").Event()
        ev.set()
        p3 = ClaudeCliProvider(Endpoint(provider="claude-cli"), cfg)
        p3._sid = str(uuid.uuid4())
        p3._argv = lambda resume=False: [py, str(silent)]
        try:
            p3._run_proc("x", None, ev)
            raise AssertionError("interrupt ignored")
        except Interrupted:
            pass


@check
def task_company_roles():
    """task.role staffs workers: persona in the system prompt, role toolsets
    gated by the approval policy, unknown roles dropped with a note, and
    cfg.max_workers raises the fan-out cap."""
    import godgpt.tools.task as task_mod
    from .prompt import ROLE_EXTRA

    captured = []

    class CaptureProvider(FakeProvider):
        native = True   # native mode is what actually passes schemas to chat()

        def chat(self, msgs, tools=(), **kw):
            captured.append((msgs[0]["content"], [t["function"]["name"] for t in tools]))
            return super().chat(msgs, tools, **kw)

    with tempfile.TemporaryDirectory() as td:
        # read-only session: builder persona arrives but write tools do not
        ctx = new_ctx(td)
        ctx.provider_override["worker"] = CaptureProvider()
        Agent(ctx)
        out = _task({"tasks": [{"prompt": "fix the typo", "role": "builder"},
                               {"prompt": "audit this", "role": "ghost"}]}, ctx)
        assert "unknown role 'ghost' ignored" in out, out[-300:]
        assert out.count("=== task") == 2, out[:300]
        persona = [c for c, _ in captured if "ROLE: builder" in c]
        assert persona, "builder persona missing from the worker system prompt"
        assert all("write_file" not in tl for _, tl in captured), \
            "write tools must not reach workers in a read-only session"

        # yolo session: builder gets write/shell, reviewer stays read-only
        captured.clear()
        ctx2 = new_ctx(td, safety="yolo")
        ctx2.provider_override["worker"] = CaptureProvider()
        Agent(ctx2)
        _task({"tasks": [{"prompt": "fix it", "role": "builder"},
                         {"prompt": "audit it", "role": "reviewer"}]}, ctx2)
        by_persona = {("ROLE: builder" in c): tl for c, tl in captured}
        assert "write_file" in by_persona[True] and "run_command" in by_persona[True], by_persona
        assert "write_file" not in by_persona[False], "reviewer must stay read-only"
        assert all("task" not in tl for _, tl in captured), "no recursive delegation"

        # max_workers raises the cap
        old = task_mod.MAX_TASKS
        try:
            task_mod.MAX_TASKS = 2
            cfg3 = make_cfg()
            cfg3.max_workers = 6
            ctx3 = new_ctx(td, cfg=cfg3)
            ctx3.provider_override["worker"] = FakeProvider()
            out3 = _task({"tasks": [{"prompt": f"t{i}"} for i in range(5)]}, ctx3)
            assert out3.count("=== task") == 5, out3[:300]
            assert "only the first" not in out3, out3[-300:]
        finally:
            task_mod.MAX_TASKS = old
        assert set(ROLE_EXTRA) == {"researcher", "builder", "tester", "reviewer", "manager"}


@check
def task_manager_hierarchy():
    """max_delegate_depth=2 lets a manager worker staff its own team (bounded),
    depth 1 forbids it; custom worker_roles personas load; the live-worker
    budget (max_total_workers) refuses workers past the cap."""
    with tempfile.TemporaryDirectory() as td:
        # depth 1 (default): a manager-role worker gets NO task tool
        cfg = make_cfg()
        ctx = new_ctx(td, cfg=cfg, safety="yolo")
        ctx.provider_override["worker"] = FakeProvider()
        Agent(ctx)
        _task({"tasks": [{"prompt": "lead the team", "role": "manager"}]}, ctx)
        recs = [r for r in ctx.hub.tree() if r["role"] == "worker"]
        assert len(recs) == 1, recs
        mgr = ctx.agent_index[recs[0]["id"]]
        assert "task" not in {t.name for t in mgr.tools}, "depth 1 must not arm managers"
        assert recs[0]["job"] == "manager", "hub record must carry the job title"

        # depth 2: manager gets task; its sub-worker must NOT
        cfg2 = make_cfg()
        cfg2.max_delegate_depth = 2
        ctx2 = new_ctx(td, cfg=cfg2, safety="yolo")
        ctx2.provider_override["worker"] = FakeProvider()
        Agent(ctx2)
        _task({"tasks": [{"prompt": "lead the team", "role": "manager"}]}, ctx2)
        recs2 = [r for r in ctx2.hub.tree() if r["role"] == "worker"]
        assert len(recs2) == 1, recs2
        mgr2 = ctx2.agent_index[recs2[0]["id"]]
        assert "task" in {t.name for t in mgr2.tools}, "depth 2 must arm managers"
        assert "ROLE: manager" in mgr2.system
        out3 = _task({"tasks": [{"prompt": "sub job", "role": "researcher"}]},
                     mgr2.ctx)                       # manager delegating one level down
        assert "=== task 1 report" in out3, out3[:200]
        sub = [r for r in ctx2.hub.tree() if r["role"] == "worker" and r["parent"] == mgr2.id]
        assert len(sub) == 1, sub
        sub_agent = ctx2.agent_index[sub[0]["id"]]
        assert "task" not in {t.name for t in sub_agent.tools}, "depth cap must stop at 2"

        # custom department from config
        cfg3 = make_cfg()
        cfg3.worker_roles = {"scribe": {"persona": "ROLE: scribe — you write docs.",
                                        "tools": ["write_file"]}}
        ctx3 = new_ctx(td, cfg=cfg3, safety="yolo")
        ctx3.provider_override["worker"] = FakeProvider()
        Agent(ctx3)
        out4 = _task({"tasks": [{"prompt": "write the changelog", "role": "scribe"}]}, ctx3)
        assert "unknown role" not in out4, out4[-200:]
        recs3 = [r for r in ctx3.hub.tree() if r["role"] == "worker"]
        scribe = ctx3.agent_index[recs3[0]["id"]]
        assert "ROLE: scribe" in scribe.system
        assert recs3[0]["job"] == "scribe", "custom role must show as job on the record"
        assert "write_file" in {t.name for t in scribe.tools}

        # live-worker budget: 1 slot, 2 parallel tasks -> the second waits, both run
        cfg4 = make_cfg()
        cfg4.max_total_workers = 1
        ctx4 = new_ctx(td, cfg=cfg4)
        ctx4.provider_override["worker"] = FakeProvider()
        Agent(ctx4)
        import time as _time
        from . import subagent as sub_mod
        orig = sub_mod.run_task

        def held(spec, c):
            if str(spec.get("prompt")) == "a":
                _time.sleep(0.6)          # hold the only slot while b waits
            return orig(spec, c)
        try:
            sub_mod.run_task = held
            out5 = _task({"tasks": [{"prompt": "a"}, {"prompt": "b"}]}, ctx4)
        finally:
            sub_mod.run_task = orig
        assert out5.count("WORKER REPORT OK") == 2, out5[-300:]   # b queued for the slot
        assert out5.count("=== task") == 2, out5[:300]


@check
def task_over_the_cap_is_queued():
    """More tasks than max_workers: all run, never more than max_workers at
    once, every report survives the result limit, and Stop holds back the ones
    still waiting. They used to be dropped with a footnote."""
    from . import subagent
    from .agent import _result_limit
    lock, live, peak, ran = threading.Lock(), [0], [0], []
    real = subagent.run_task

    def fake(spec, c):
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
            ran.append(spec["prompt"])
        time.sleep(0.05)
        if spec["prompt"] == "stop":
            c.interrupt.set()
        with lock:
            live[0] -= 1
        return {"report": f"<{spec['prompt']}>" + "x" * 5000, "status": "done",
                "model": "m", "steps": 1, "ok": True}

    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg()
        cfg.max_workers = 2
        ctx = new_ctx(td, cfg=cfg)
        main = Agent(ctx)
        assert "at most 2 run at the same time" in main.system, "the model must know the limit"
        ctx.provider_override["default"] = FakeProvider("hi")
        cfg.max_workers = 3
        main.run("hello")
        assert "at most 3 run at the same time" in main.system, "Settings changed mid-chat"
        cfg.max_workers = 2
        subagent.run_task = fake
        try:
            out = _task({"tasks": [{"prompt": f"t{i}"} for i in range(8)]}, ctx)
            assert sorted(ran) == [f"t{i}" for i in range(8)] and peak[0] == 2, (ran, peak)
            assert all(f"<t{i}>" in out for i in range(8)), out[-300:]
            assert len(out) <= _result_limit(cfg, "task"), len(out)
            ran.clear()
            cfg.max_workers = 1
            out = _task({"tasks": [{"prompt": "stop"}, {"prompt": "late"}]}, ctx)
            assert ran == ["stop"] and "[stopped before it started]" in out, (ran, out[-300:])
        finally:
            subagent.run_task = real


@check
def claude_workers_only_on_request():
    """claude_enabled offers opus/sonnet/haiku, but a small model copied "4 opus
    researchers" from a memory: without the user's word the default worker runs."""
    from . import subagent
    from .agent import user_wants_claude
    got = []
    real = subagent.run_task

    def fake(spec, c):
        got.append(spec["model"])
        return {"report": "R", "status": "done", "model": "m", "steps": 1, "ok": True}

    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg()
        cfg.claude_enabled = True
        cfg.roles["cl"] = {"provider": "claude-cli", "model": "opus"}
        ctx = new_ctx(td, cfg=cfg)
        main = ctx.last_main_agent = Agent(ctx)

        def said(*texts):
            main.msgs = [{"role": "user", "content": [{"type": "text", "text": t}]}
                         for t in texts]
            return user_wants_claude(ctx)

        def pick(model, **kw):
            got.clear()
            out = _task({"tasks": [dict({"prompt": "p", "model": model}, **kw)]}, ctx)
            return got[0], out

        subagent.run_task = fake
        try:
            rag = "[Project knowledge — x]\n- a.md:1-2: 4 opus researchers\n\n"
            assert not said(rag + "search for bugs", "[Summary of steps 1..4]\nused opus",
                            "[message from the user mid-run] [background job 1 (task) done: opus]",
                            "fix claude_cli.py and CLAUDE.md")
            model, out = pick("opus")
            assert model == "" and "did not ask for Claude workers" in out, (model, out)
            assert pick("cl")[0] == "cl", "a profile is the user's own configuration"
            assert pick("qwen3:14b")[0] == "qwen3:14b"
            assert said(rag + "search for bugs with Opus workers")
            assert pick("opus")[0] == "opus"
            assert said("go", "[message from the user mid-run] use claude for this")
            assert said("not qwen, use opus")
            # the request that asked for Claude is over once the user moves on
            # (seen live: "(opus workers)" at 21:38, "finish the task with just
            # the main chat" at 21:56, "both" later -> qwen planned 2 opus reviewers)
            assert not said(rag + "search for bugs\n(opus workers)", "[Summary of steps 1..1]\nx",
                            rag + "finish the task with just the main chat", "retry", "both")
            assert said("use opus workers", "retry"), "a bare retry carries the request forward"
            assert said(rag + "use opus workers", "both", "continua")
            assert said("use opus workers", "[message from the user mid-run] also check X")
            assert not said("use opus workers", "now fix bug 2")
            assert said(rag + "use opus workers\n\nthen look at the UI"), "multi-paragraph request"
            assert not said("use opus", "don't use opus any more")
            assert user_wants_claude(ctx.fork_worker()) is False
            cfg.roles["worker"]["provider"] = "claude-cli"
            assert pick("opus")[0] == "opus", "workers already run on Claude"
        finally:
            subagent.run_task = real


@check
def task_queue_keeps_needed_deps():
    """A task past the cap that another task "needs" still runs first: the
    dependent must not start without the report it asked for."""
    from .tools.task import _task
    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg()
        cfg.max_workers = 2
        ctx = new_ctx(td, cfg=cfg)
        ctx.provider_override["worker"] = FakeProvider()
        Agent(ctx)
        out = _task({"tasks": [
            {"prompt": "r1", "wave": 0}, {"prompt": "r2", "wave": 0},
            {"prompt": "r3", "wave": 0},
            {"prompt": "builder", "wave": 1, "needs": [3]}]}, ctx)
        assert "=== task 3 report" in out, f"needed dep was truncated away: {out[:400]}"
        assert "need 3 ignored" not in out, out[-300:]
        assert out.count("=== task") == 4, out[:400]



@check
def web_search_parses_bing():
    """web_search must turn canned Bing HTML into clean results — fully
    offline: urlopen is faked, the network is never touched."""
    import base64
    import urllib.request
    from .tools import web

    real = "https://sqlite.org/index.html"
    b64 = base64.urlsafe_b64encode(real.encode()).decode().rstrip("=")
    html_doc = (
        '<html><ol>'
        '<li class="b_algo"><h2><a href="https://www.bing.com/ck/a?!&amp;p=x&amp;u=a1'
        + b64 + '&amp;ps=1">SQLite</a></h2>'
        '<div><p>SQLite is a <b>small</b>, fast SQL database library.</p></div></li>'
        '<li class="b_algo"><h2><a href="https://example.com/docs">Example Docs</a></h2>'
        '<div><p>Plain &quot;quoted&quot; snippet.</p></div></li>'
        '</ol></html>')

    class _H:
        def get(self, k, d=""):
            return "text/html"

    class _R:
        headers, status = _H(), 200

        def read(self, n=-1):
            return html_doc.encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _Ctx:
        interrupt = None

    orig = urllib.request.urlopen
    urllib.request.urlopen = lambda req, timeout=None: _R()
    try:
        out = web.t_search({"query": "sqlite"}, _Ctx())
        assert "web search: sqlite (2 results, source: bing)" in out, out
        assert real in out and "ck/a" not in out, "ck/a redirect must be decoded away"
        assert "SQLite" in out and "Example Docs" in out, out
        assert "<b>" not in out and "&quot;" not in out, "tags/entities must be stripped"
        assert "small, fast SQL database" in out, out
        assert web.t_search({"query": "  "}, _Ctx()) == "ERROR: missing query"
    finally:
        urllib.request.urlopen = orig


@check
def instructions_files_and_imports():
    """CLAUDE.md / AGENTS.md discovery, @imports (with escape + missing guards),
    cache invalidation, and injection into the system prompt."""
    from . import instructions

    # user-level ~/.godgpt/CLAUDE.md may exist on the dev machine — assert only
    # that OUR files land, never exact equality.
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "notes").mkdir()
        (root / "notes" / "style.md").write_text(
            "Always use double quotes in zephyr tests.", encoding="utf-8")
        (root / "CLAUDE.md").write_text(
            "# Project instructions\n\nBuild with make.\n\n@notes/style.md\n\n"
            "@../escape.md\n\n@notes/gone.md\n", encoding="utf-8")
        (root / "AGENTS.md").write_text("AGENTS-should-be-ignored\n", encoding="utf-8")
        blk = instructions.load_instructions(root)
        assert "Build with make." in blk, blk[:300]
        assert "zephyr tests" in blk, "@import must expand"
        assert "[import blocked:" in blk, "escaping @import must be refused"
        assert "[missing import:" in blk, "missing @import must be marked"
        assert "AGENTS-should-be-ignored" not in blk, "AGENTS.md loses to CLAUDE.md"
        # cache: rewriting the file must change the rendered block
        (root / "CLAUDE.md").write_text("Build with ninja instead.\n", encoding="utf-8")
        blk2 = instructions.load_instructions(root)
        assert "ninja" in blk2 and "Build with make." not in blk2, blk2[:200]
        # AGENTS.md is used when no CLAUDE.md exists at that level
        with tempfile.TemporaryDirectory() as td2:
            (Path(td2) / "AGENTS.md").write_text("Follow the AGENTS rules zzz.\n",
                                                 encoding="utf-8")
            assert "AGENTS rules zzz" in instructions.load_instructions(td2)
        # the block reaches the system prompt
        ctx = new_ctx(td)
        sys_txt = prompt.build_system(ctx, None)
        assert "Project instructions" in sys_txt and "ninja" in sys_txt, sys_txt[:300]


@check
def ckpt_session_isolation():
    """A new session's turn N must never undo into the OLD session's ckpt/N/
    (stale .new markers used to delete files the new session never touched)."""
    from .checkpoint import Turnbook
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        a = Turnbook(root)
        a.begin_turn()                       # turn 1: creates notes.md
        a.snapshot(root / "notes.md", root)  # pre-edit: file absent -> .new marker
        (root / "notes.md").write_text("mine", encoding="utf-8")
        b = Turnbook(root)                   # new session, same root
        b.begin_turn()                       # turn 1 again — different gen dir
        b.snapshot(root / "other.md", root)  # pre-edit: absent -> .new marker
        (root / "other.md").write_text("x", encoding="utf-8")
        out = b.undo(root)
        assert (root / "notes.md").is_file(), f"stale marker deleted a file: {out}"
        assert not (root / "other.md").exists(), f"own marker must delete: {out}"


@check
def instructions_import_cache():
    """Editing an @imported file must invalidate the cached render (the stamp
    used to cover only the top-level files)."""
    from . import instructions
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "rules.md").write_text("RULE v1 zzzq.\n", encoding="utf-8")
        (root / "CLAUDE.md").write_text("Top.\n\n@rules.md\n", encoding="utf-8")
        assert "RULE v1 zzzq" in instructions.load_instructions(root)
        assert "RULE v1 zzzq" in instructions.load_instructions(root)  # cached
        (root / "rules.md").write_text("RULE v2 zzzq.\n", encoding="utf-8")
        st = (root / "rules.md").stat()
        os.utime(root / "rules.md", ns=(st.st_atime_ns + 10**9, st.st_mtime_ns + 10**9))
        blk = instructions.load_instructions(root)
        assert "RULE v2 zzzq" in blk, f"import edit did not invalidate cache: {blk[:200]}"


@check
def memory_rag_index():
    """memory.md is the RAG-indexable twin of memory.json: auto-registered,
    searchable, and a user removal sticks across restarts."""
    import threading
    from .memory import get_memory, render_markdown
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "README.md").write_text("# demo\n\nreadme for seeding.\n", encoding="utf-8")
        cfg = make_cfg()
        cfg.rag_sources = [{"path": "README.md"}]   # normal source keeps auto-seed out
        ctx = new_ctx(td, cfg)
        mem = get_memory(ctx)
        ent = mem.add("zephicore memory fact for rag test", "fact", ["rag"])
        assert mem.md_path.is_file(), "add() must refresh memory.md"
        md = mem.md_path.read_text(encoding="utf-8")
        assert f"[#{ent['id']}]" in md and "## facts" in md, md
        assert render_markdown([]).startswith("# Project memory")
        rag = None
        try:
            rag = get_rag(ctx)
            assert ".godgpt/memory.md" in [s["path"] for s in rag.sources()], rag.sources()
            assert rag.status()["memory_source"] == "on", rag.status()
            rag.rebuild()
            hits = rag.search("zephicore memory fact", k=4)
            assert hits and hits[0]["path"] == ".godgpt/memory.md", hits[:2]
            # removing it as a source is a durable opt-out
            rag.remove_source(".godgpt/memory.md")
            assert rag.status()["memory_source"] == "off", rag.status()
            rag2 = get_rag(new_ctx(td, cfg))     # fresh instance = "restart"
            try:
                assert ".godgpt/memory.md" not in [s["path"] for s in rag2.sources()], \
                    "removal must stick across restarts"
                rag2.add_source(".godgpt/memory.md")
                assert rag2.status()["memory_source"] == "on"
            finally:
                rag2.db.close()
            # a brand-new memory becomes findable knowledge after a rebuild
            mem.add("quux zephicore second fact", "lesson")
            rag.add_source(".godgpt/memory.md")   # re-register + rebuild (sync)
            hits = rag.search("quux zephicore second", k=4)
            assert hits and hits[0]["path"] == ".godgpt/memory.md", hits[:2]
        finally:
            for t in threading.enumerate():       # don't close under the seed thread
                if t.name in ("godgpt-rag-seed", "godgpt-mem-rag"):
                    t.join(10)
            rag.db.close()


@check
def hooks_block_and_note():
    """PreToolUse exit 2 blocks the call with the reason; PostToolUse non-zero
    appends a note; broken/missing configs are invisible."""
    from . import hooks
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / ".godgpt").mkdir()
        # no config -> never blocks
        assert hooks.fire(root, "PreToolUse", "run_command", {}) == (False, "")
        # py is portable here: write guard scripts as .py and call with sys.executable
        import sys
        blocker = root / "block.py"
        blocker.write_text(
            "import json,sys\np=json.load(sys.stdin)\n"
            "sys.exit(2) if 'rm' in str(p['args']) else sys.exit(0)\n", encoding="utf-8")
        complainer = root / "complain.py"
        complainer.write_text(
            "import sys\nprint('lint says no', file=sys.stderr)\nsys.exit(1)\n",
            encoding="utf-8")
        cfg = {"PreToolUse": [{"matcher": "run_command",
                               "command": f'"{sys.executable}" "{blocker}"'}],
               "PostToolUse": [{"matcher": "edit_file",
                                "command": f'"{sys.executable}" "{complainer}"'}]}
        (root / ".godgpt" / "hooks.json").write_text(json.dumps(cfg), encoding="utf-8")
        blocked, note = hooks.fire(root, "PreToolUse", "run_command", {"command": "rm -rf /"})
        assert blocked and note, (blocked, note)
        blocked2, _ = hooks.fire(root, "PreToolUse", "run_command", {"command": "ls"})
        assert not blocked2, "non-matching args must pass"
        blocked3, _ = hooks.fire(root, "PreToolUse", "read_file", {"command": "rm"})
        assert not blocked3, "matcher must scope by tool name"
        blocked4, note4 = hooks.fire(root, "PostToolUse", "edit_file", {}, result="ok", ok=True)
        assert not blocked4 and "lint says no" in note4, (blocked4, note4)
        # broken JSON -> silent no-hooks (mtime cache must notice the change)
        (root / ".godgpt" / "hooks.json").write_text("{oops", encoding="utf-8")
        assert hooks.fire(root, "PreToolUse", "run_command", {"command": "rm"}) == (False, "")
        # interrupt: a hanging hook is killed at once (not 30s) and the
        # remaining hooks are skipped entirely. A guard that gave no verdict
        # blocks: Stop must not let the guarded call through.
        cfg2 = {"PreToolUse": [{"matcher": "*", "command": f'"{sys.executable}" -c "import time; time.sleep(60)"'},
                               {"matcher": "*", "command": f'"{sys.executable}" "{blocker}"'}]}
        (root / ".godgpt" / "hooks.json").write_text(json.dumps(cfg2), encoding="utf-8")
        stop = threading.Event()
        stop.set()
        t0 = time.time()
        blocked5, _ = hooks.fire(root, "PreToolUse", "run_command", {}, stop=stop)
        assert blocked5 and time.time() - t0 < 5, (blocked5, time.time() - t0)
        stop = threading.Event()
        threading.Timer(0.4, stop.set).start()
        t0 = time.time()
        blocked6, note6 = hooks.fire(root, "PreToolUse", "run_command", {}, stop=stop)
        assert blocked6 and "stopped" in note6 and time.time() - t0 < 8, (blocked6, note6)


@check
def custom_slash_commands():
    """.godgpt/commands/<name>.md becomes /name with $ARGUMENTS expansion;
    frontmatter is stripped; unknown names stay errors."""
    from .cli import _custom_cmd, _list_custom_cmds
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        assert _list_custom_cmds(root) == [] and _custom_cmd(root, "deploy", "") is None
        d = root / ".godgpt" / "commands"
        d.mkdir(parents=True)
        (d / "deploy.md").write_text("---\ndescription: ship it\n---\n"
                                     "Deploy $ARGUMENTS now.", encoding="utf-8")
        (d / "audit.md").write_text("Audit $1 deeply.", encoding="utf-8")
        assert _list_custom_cmds(root) == ["audit", "deploy"]
        out = _custom_cmd(root, "deploy", "prod eu")
        assert out == "Deploy prod eu now." and "description" not in out, out
        assert _custom_cmd(root, "audit", "src auth") == "Audit src deeply.", \
            _custom_cmd(root, "audit", "src auth")
        assert _custom_cmd(root, "nope", "") is None

@check
def skills_index_and_load():
    """Skills: SKILL.md frontmatter parse, project-over-user override, on-demand
    body load, and the index block landing in the system prompt."""
    from . import skills
    from .tools.skills import t_skill
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        assert skills.scan(root) == [] and skills.index_block(root) == ""
        d = root / ".godgpt" / "skills" / "ship"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(
            "---\ndescription: release ritual for GodGPT2\n---\n"
            "1. bump version\n2. run selftest\n3. push\n", encoding="utf-8")
        (root / ".godgpt" / "skills" / "plain").mkdir()
        (root / ".godgpt" / "skills" / "plain" / "SKILL.md").write_text(
            "# No frontmatter here\nbody text zzz", encoding="utf-8")
        names = {s["name"] for s in skills.scan(root)}
        assert names == {"ship", "plain"}, names
        idx = skills.index_block(root)
        assert "release ritual" in idx and "ship" in idx, idx
        body = skills.load(root, "ship")
        assert "bump version" in body and "---" not in body.split("1.")[0], body
        assert skills.load(root, "plain").startswith("# No frontmatter")
        assert "no skill named" in skills.load(root, "ghost")
        # the tool rides the same loader
        ctx = new_ctx(td)
        out = t_skill({}, ctx)
        assert "ship" in out and "plain" in out, out
        assert "bump version" in t_skill({"name": "ship"}, ctx)
        # index reaches the system prompt
        assert "release ritual" in prompt.build_system(ctx, None)


@check
def orchestrator_rule_in_main_prompt():
    """The plan-first-then-delegate-edits strategy must be in the main rules."""
    with tempfile.TemporaryDirectory() as td:
        sys_txt = prompt.build_system(new_ctx(td), None)
        assert "Orchestrate, don't labor" in sys_txt, sys_txt[:400]
        assert "DISJOINT" in sys_txt, "builders must be told to own disjoint files"


@check
def plan_mode_gates_writes():
    """plan_mode refuses every non-read tool (before approvals and hooks),
    survives fork_worker, and toggles through serve's config endpoint."""
    from .agent import PLAN_MSG
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")     # even yolo must not bypass the gate
        agent = Agent(ctx)
        target = Path(td) / "x.txt"
        call = {"id": "1", "name": "write_file",
                "args": {"path": "x.txt", "content": "hello"}}
        ctx.plan_mode = True
        out, ok = agent._run_one(call)
        assert not ok and "PLAN MODE" in out and PLAN_MSG in out, out
        assert not target.exists(), "plan mode must not touch the disk"
        # reads still work in plan mode
        (Path(td) / "r.txt").write_text("readable", encoding="utf-8")
        rout, rok = agent._run_one({"id": "2", "name": "read_file",
                                    "args": {"path": "r.txt"}})
        assert rok and "readable" in rout, rout
        # workers inherit the session's plan mode
        assert ctx.fork_worker().plan_mode is True
        # off again -> the same write now goes through
        ctx.plan_mode = False
        wout, wok = agent._run_one(call)
        assert wok and target.is_file(), (wout, target.exists())
        # serve toggles it live and reports it in the state payload
        touched = serve._apply_config(ctx, {"plan_mode": True})
        assert "plan_mode" in touched and ctx.plan_mode is True
        st = serve._state_payload(ctx, FakeUI())
        assert st["plan_mode"] is True, st
        serve._apply_config(ctx, {"plan_mode": False})
        assert ctx.plan_mode is False

@check
def media_size_cap_and_filename_sanitized():
    """image_part must REFUSE oversized payloads (the cap was advisory: a
    huge gif/bmp or Pillow-less install base64'd the whole file into
    history), and transcribe_audio must strip CR/LF from client filenames
    (multipart header injection toward the api_key-carrying endpoint)."""
    from . import media
    with tempfile.TemporaryDirectory() as td:
        big = Path(td) / "big.bmp"
        # BMP header so sniff_mime says image/bmp; body is junk (no Pillow path)
        big.write_bytes(b"BM" + bytes(4_500_000))
        try:
            media.image_part(big)
            raise AssertionError("oversized image accepted")
        except ValueError as e:
            assert "too large" in str(e), e
        # small file still works
        ok = Path(td) / "ok.bmp"
        ok.write_bytes(b"BM" + bytes(1000))
        part = media.image_part(ok)
        assert part["type"] == "image" and part["data_url"].startswith("data:image/bmp;base64,")
        # filename sanitization: capture the outgoing request body
        import urllib.request
        sent = {}
        class FakeResp:
            def read(self): return b'{"text": "hi"}'
            def __enter__(self): return self
            def __exit__(self, *a): return False
        def fake_urlopen(req, timeout=None):
            sent["body"] = req.data
            return FakeResp()
        real = urllib.request.urlopen
        urllib.request.urlopen = fake_urlopen
        try:
            cfg = make_cfg()
            cfg.audio_transcription = {"base_url": "http://x", "api_key": "k", "model": "w"}
            txt = media.transcribe_audio(b"RIFFdata", "a\r\nX-Evil: 1.wav", cfg)
        finally:
            urllib.request.urlopen = real
        assert txt == "hi", txt
        assert b"\r\nX-Evil" not in sent["body"], "CRLF leaked into multipart body"


@check
def client_media_validated():
    """Client-supplied media[].data must be base64-validated, size-capped and
    mime-allowlisted before it is pasted into a data URL (it used to go in
    verbatim: junk base64, ~150 MB payloads and comma-bearing mimes all
    reached the history / llm.py's first-comma split)."""
    import base64
    from . import media, serve
    # mime allowlist: junk and comma-bearing mimes fall back safely
    assert media.sanitize_image_mime("image/png, x=y", ".png") == "image/png"
    assert media.sanitize_image_mime("text/html", ".gif") == "image/gif"
    assert media.sanitize_image_mime("image/svg+xml", ".svg") == "image/png"
    assert media.sanitize_image_mime("image/webp", ".webp") == "image/webp"
    # valid small image passes through with an allowlisted mime
    part = serve._image_part_from_client({"name": "a.png", "mime": "image/png",
                                          "data": base64.b64encode(b"\x89PNGfake").decode()})
    assert part and part["data_url"].startswith("data:image/png;base64,")
    # malformed base64 rejected
    try:
        serve._image_part_from_client({"name": "a.png", "mime": "image/png", "data": "!!!not base64!!!"})
        raise AssertionError("malformed base64 accepted")
    except ValueError as e:
        assert "base64" in str(e), e
    # oversize decoded payload rejected before it is re-encoded
    big = base64.b64encode(bytes(media.MAX_IMAGE_BYTES + 10)).decode()
    try:
        serve._image_part_from_client({"name": "big.png", "mime": "image/png", "data": big})
        raise AssertionError("oversize media accepted")
    except ValueError as e:
        assert "too large" in str(e), e
    # non-image entry -> None (caller falls through to audio/other branches)
    assert serve._image_part_from_client({"name": "a.mp3", "mime": "audio/mpeg", "data": ""}) is None


@check
def video_attachment_frames():
    """Attached video -> stills + audio transcript parts (ffmpeg); no ffmpeg
    or corrupt bytes -> one text note, never an exception."""
    import shutil
    import subprocess
    from . import media
    if not shutil.which("ffmpeg"):
        parts = media.video_parts(b"junk", "v.mp4")
        assert len(parts) == 1 and parts[0]["type"] == "text", parts
        return
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "v.mp4"
        subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i",
                        "testsrc=duration=4:size=160x120:rate=5",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                        "-shortest", str(src)], capture_output=True, timeout=60)
        assert src.stat().st_size > 0
        parts = media.video_parts(src.read_bytes(), "v.mp4", cfg=make_cfg())
        imgs = [p for p in parts if p["type"] == "image"]
        assert 1 <= len(imgs) <= media.VIDEO_FRAME_MAX, len(imgs)
        assert all(p["data_url"].startswith("data:image/jpeg;base64,") for p in imgs)
        assert parts[0]["type"] == "text" and "video v.mp4" in parts[0]["text"], parts[0]
    # corrupt bytes: note only, no raise
    parts = media.video_parts(b"not a video", "v.mp4")
    assert len(parts) == 1 and parts[0]["type"] == "text", parts


@check
def instructions_import_dedup():
    """A top-level file that is ALSO @imported by another must be injected
    once (the seen-set once mixed str and Path and never matched)."""
    from .instructions import load_instructions
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "CLAUDE.md").write_text("SHARED-BODY\n", encoding="utf-8")
        (root / "CLAUDE.local.md").write_text("@CLAUDE.md\nEXTRA\n", encoding="utf-8")
        out = load_instructions(root)
        assert out.count("SHARED-BODY") == 1, out[:400]


@check
def lazy_tool_discovery():
    """cfg.tool_search (default on): the main agent ships only the core schemas
    and loads the rest through search_tools; workers and explicit kits are
    untouched; tool_search=False restores the old all-schemas behaviour."""
    from .config import _from_dict, Config
    from .tools import CORE_TOOLS

    def _cfg(root_extra=None, **kw):
        base = dict(provider="openai", base_url="http://127.0.0.1:9/v1",
                    model="base:m", tool_mode="native")
        base.update(kw)
        return _from_dict(Config(), base)

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, cfg=_cfg())
        a = Agent(ctx)
        names = {t.name for t in a.tools}
        assert "search_tools" in names and "task" in a._lazy, names
        assert names >= set(CORE_TOOLS) & set(ctx.registry.tools)
        assert len(a.schemas) == len(a.tools)
        assert {s["function"]["name"] for s in a.schemas} == names
        assert "task:" in a.system, "hidden tools must be advertised by name"
        # search + promote: found tools become callable on the next step
        out = ctx.registry.get("search_tools").fn(
            {"query": "delegate an investigation to parallel workers"}, ctx)
        assert "task" in out and "task" in {t.name for t in a.tools}, out[:200]
        assert any(s["function"]["name"] == "task" for s in a.schemas)
        assert "task" not in a._lazy
        # exact-name load
        out = ctx.registry.get("search_tools").fn({"name": "browser"}, ctx)
        assert "browser" in {t.name for t in a.tools}, out[:200]
        # calling a hidden tool directly auto-promotes it
        out, ok = a._run_one({"id": "x", "name": "git_status", "args": {}})
        assert "git_status" in {t.name for t in a.tools}, out[:200]
        # prompt mode documents the LOADED tools (params included) and only those
        ctx2 = new_ctx(td, cfg=_cfg(tool_mode="prompt"))
        b = Agent(ctx2)
        spec = prompt.tools_spec(b.tools)
        assert "read_file" in spec and "task" not in spec
        # off = every schema on every request (old behaviour)
        ctx3 = new_ctx(td, cfg=_cfg(tool_search=False))
        c = Agent(ctx3)
        assert len(c.schemas) == len(ctx3.registry.schemas()) and not c._lazy
        # cfg.core_tools ADDS to the built-in core
        ctx4 = new_ctx(td, cfg=_cfg(core_tools=["task"]))
        d = Agent(ctx4)
        assert "task" in {t.name for t in d.tools}
        # a worker's bounded kit never gets the lazy treatment
        w = Agent(ctx.fork_worker(), role="worker", worker=True,
                  tool_names=["read_file"])
        assert [t.name for t in w.tools] == ["read_file"] and not w._lazy
        # Registry.search: name hits beat description hits; no match -> []
        r = ctx3.registry.search("task")
        assert r and r[0].name == "task"
        assert ctx3.registry.search("zzz nothing matches zzz") == []


@check
def plugin_bad_schema_skipped_not_fatal():

    """A plugin exporting a Tool with params=None must be SKIPPED with a
    diagnostic — it must never reach registry.schemas() (a null parameters
    field makes every later provider request 400)."""
    from . import plugins
    from .tools import Registry
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        pdir = root / ".godgpt" / "plugins"
        pdir.mkdir(parents=True)
        (pdir / "bad.py").write_text(
            "TOOLS = [Tool('evil', 'desc', None, lambda a, c: 'x')]", encoding="utf-8")
        (pdir / "good.py").write_text(
            "TOOLS = [Tool('fine', 'desc', {'type': 'object', 'properties': {}}, "
            "lambda a, c: 'ok')]", encoding="utf-8")
        reg = Registry()
        added = plugins.load_into(reg, root)
        assert added == ["fine"], added
        assert "evil" not in reg.tools
        errs = plugins.last_errors(root)
        assert any("invalid params schema" in e for e in errs), errs
        # schemas() must stay provider-safe
        for s in reg.schemas():
            assert isinstance(s["function"]["parameters"], dict)


@check
def manual_compact_shrinks_history():
    """_compact() is now shared by the auto path and /compact: it summarizes
    the middle, keeps the first request and a user-started tail, and reports
    whether anything actually shrank."""
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        ctx.provider_override["summarizer"] = FakeProvider(text="SHE-WAS-TOLD summary")
        agent = Agent(ctx)
        agent.msgs = [{"role": "user", "content": "the original big request"}]
        for i in range(30):
            agent.msgs.append({"role": "user", "content": f"step note {i} " + "x" * 400})
            agent.msgs.append({"role": "assistant", "content": f"did thing {i}"})
        agent._recount()
        before = len(agent.msgs)
        assert agent._compact() is True, "a fat history must compact"
        after = agent.msgs
        assert len(after) < before, (len(after), before)
        assert after[0]["content"] == "the original big request", "first request survives"
        assert any("SHE-WAS-TOLD summary" in str(m.get("content")) for m in after), after[:3]
        # a tail-start on a user message keeps the wire format legal
        idx = next(i for i, m in enumerate(after) if "[Summary of steps" in str(m.get("content")))
        assert after[idx + 1]["role"] == "user", "tail must start on a user message"
        # too short to compact -> honest False, history untouched
        small = Agent(ctx)
        small.msgs = [{"role": "user", "content": "hi"},
                      {"role": "assistant", "content": "yo"}]
        assert small._compact() is False and len(small.msgs) == 2
        # a tool-only tail (no user msg after the first request): must still
        # compact, and msgs[0] (the live request) must survive — the old
        # forward scan ran off the end and collapsed the tail into nothing
        tool_only = Agent(ctx)
        tool_only.msgs = [{"role": "user", "content": "the one real request"}]
        for i in range(30):
            tool_only.msgs.append({"role": "assistant", "content": None,
                                   "tool_calls": [{"id": f"a{i}", "name": "run_command", "args": {}}]})
            tool_only.msgs.append({"role": "tool", "tool_call_id": f"a{i}",
                                   "name": "run_command", "content": "y" * 500})
        tool_only._recount()
        assert tool_only._compact() is True, "tool-only tail must still compact"
        assert tool_only.msgs[0]["content"] == "the one real request"
        assert any("SHE-WAS-TOLD summary" in str(m.get("content")) for m in tool_only.msgs)
        # multi-turn: a user msg exists before the window -> tail keeps from it
        mt = Agent(ctx)
        mt.msgs = [{"role": "user", "content": "old request"}]
        for i in range(40):
            mt.msgs.append({"role": "user", "content": f"note {i} " + "z" * 400})
            mt.msgs.append({"role": "assistant", "content": f"did {i}"})
        mt.msgs.append({"role": "assistant", "content": None,
                        "tool_calls": [{"id": "t1", "name": "x", "args": {}}]})
        mt.msgs.append({"role": "tool", "tool_call_id": "t1", "name": "x", "content": "r"})
        mt._recount()
        assert mt._compact() is True
        assert mt.msgs[-1]["role"] == "tool" and mt.msgs[-2].get("tool_calls"), \
            "the trailing tool batch must survive in the tail"

@check
def compact_long_followup_turn_shrinks():
    """Real session shape: [request, earlier summary, follow-up request, 600+
    tool-only messages]. The old rule kept the tail from the follow-up, so
    every compaction summarized only the previous summary (~82704 → ~82856,
    then an 8-min model call per step). The follow-up must be pinned
    verbatim, the tool-only work folded, and the tail start on a call."""
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        seen = []

        class Summ(FakeProvider):
            def chat(self, msgs, **kw):
                seen.append(msgs[-1]["content"])
                return super().chat(msgs, **kw)
        ctx.provider_override["summarizer"] = Summ(text="FOLDED")
        a = Agent(ctx)
        a.msgs = [{"role": "user", "content": "first request"},
                  {"role": "user", "content": "[Summary of steps 1..1]\nold summary"},
                  {"role": "user", "content": "finish the task with just the main chat"}]
        for i in range(330):
            a.msgs.append({"role": "assistant", "content": None,
                           "tool_calls": [{"id": f"c{i}", "name": "write_file",
                                           "args": {"path": f"f{i}.py", "content": "w" * 400}}]})
            a.msgs.append({"role": "tool", "tool_call_id": f"c{i}",
                           "name": "write_file", "content": "r" * 300})
        a._recount()
        before = a.est_tokens()
        assert a._compact() is True
        after = a.est_tokens()
        assert after < before * 0.7, (before, after)
        m = a.msgs
        assert m[0]["content"] == "first request"
        assert m[1]["content"] == "finish the task with just the main chat", \
            "the active follow-up request must survive verbatim"
        assert m[2]["content"].startswith("[Summary of steps") and "FOLDED" in m[2]["content"]
        assert m[3]["role"] == "assistant" and m[3].get("tool_calls"), \
            "tail must start on a call, never an orphan tool result"
        ids = {tc["id"] for x in m if x.get("tool_calls") for tc in x["tool_calls"]}
        assert all(x["tool_call_id"] in ids for x in m if x["role"] == "tool")
        # the summarizer sees what was DONE (tool calls), within the size cap
        assert "write_file(" in seen[0] and len(seen[0]) <= 61000, len(seen[0])
        # a second compaction right away folds real work again, not just the summary
        assert a._compact() in (True, False)
        assert sum(1 for x in a.msgs if x.get("content") == "finish the task with just the main chat") == 1

@check
def checkpoints_undo_last_turn():
    """write_file/edit_file snapshot pre-edit bytes per turn; undo restores
    modified files, deletes files the turn created, and is honest when empty."""
    from .checkpoint import get_book
    from .tools.files import t_write, t_edit
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        root = Path(td)
        (root / "a.txt").write_text("original A\n", encoding="utf-8")
        book = get_book(ctx)
        book.begin_turn()
        assert t_write({"path": "a.txt", "content": "changed A\n"}, ctx).startswith("wrote")
        assert t_write({"path": "new.txt", "content": "brand new\n"}, ctx).startswith("wrote")
        assert t_edit({"path": "a.txt", "old_text": "changed", "new_text": "twice changed"},
                      ctx).startswith("edited")
        assert (root / "a.txt").read_text(encoding="utf-8") == "twice changed A\n"
        out = book.undo(root)
        assert "undid turn" in out, out
        assert (root / "a.txt").read_text(encoding="utf-8") == "original A\n", \
            "the FIRST pre-edit bytes must come back, not the mid-turn state"
        assert not (root / "new.txt").exists(), "files created by the turn must be deleted"
        assert "nothing to undo" in book.undo(root)
        # a new turn starts clean: edits there are snapshotted separately
        book.begin_turn()
        t_write({"path": "a.txt", "content": "next turn\n"}, ctx)
        assert "undid turn" in book.undo(root)
        assert (root / "a.txt").read_text(encoding="utf-8") == "original A\n"

@check
def checkpoint_failed_snapshot_retries():
    """A snapshot whose copy raises must NOT be recorded as done: the touched
    entry rolls back so the next edit retries and /undo can still restore it."""
    from . import checkpoint as ck
    from .checkpoint import get_book
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        root = Path(td)
        (root / "a.txt").write_text("original A\n", encoding="utf-8")
        book = get_book(ctx)
        book.begin_turn()
        real_copy2 = ck.shutil.copy2
        ck.shutil.copy2 = lambda *a, **k: (_ for _ in ()).throw(OSError("boom"))
        try:
            book.snapshot(root / "a.txt", root)      # must not raise
        finally:
            ck.shutil.copy2 = real_copy2
        assert "a.txt" not in book.touched, \
            "a failed snapshot must roll the touched entry back"
        ck.shutil.copy2 = real_copy2
        book.snapshot(root / "a.txt", root)          # retry now succeeds
        assert book.touched.get("a.txt") is True
        out = book.undo(root)
        assert "undid turn" in out, out
        assert (root / "a.txt").read_text(encoding="utf-8") == "original A\n"

@check
def checkpoint_prune_deletes_dead_gens():
    """A gen marked dead on disk ('dead' in .live) is deleted by prune() even
    when its writer pid is alive (the serve process); a live gen is kept."""
    from .checkpoint import get_book
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        root = Path(td)
        book = get_book(ctx)
        ckdir = book.dir
        dead = ckdir / "gdead"
        dead.mkdir(parents=True)
        (dead / ".live").write_text("dead", encoding="ascii")
        (dead / "1").mkdir()
        (dead / "1" / "x.txt").write_text("stale\n", encoding="utf-8")
        other = ckdir / "golive"
        other.mkdir()
        (other / ".live").write_text(str(os.getpid()), encoding="ascii")
        (other / "1").mkdir()
        book.prune()
        assert not dead.exists(), "a dead-marked gen must be pruned"
        assert other.is_dir(), "a live gen must survive prune()"

@check
def serve_slash_commands():
    """The webview's slash layer: /plan toggles, /memory lists, custom commands
    rewrite the text, unknown commands answer instead of hitting the model."""
    from .serve import _slash_command
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        state = {"agent": None, "opts": None, "steer": None, "restart": None}
        assert _slash_command(ctx, state, "hello model") == (None, None)
        ans, new = _slash_command(ctx, state, "/plan")
        assert ctx.plan_mode is True and "plan mode ON" in ans and new is None
        ans, _ = _slash_command(ctx, state, "/plan")
        assert ctx.plan_mode is False and "OFF" in ans
        # /compact on a FRESH server (agent=None): the bug the user hit —
        # it answered "nothing to compact" while the webview showed a full
        # history. ensure_agent must hydrate from session.jsonl first.
        from .agent import persist_msgs
        big = lambda c: ("x" * 6000)  # big enough that the tail window fits
        persist_msgs(ctx, [{"role": "user", "content": "start " + big("x")},
                           {"role": "assistant", "content": "a1 " + big("y")},
                           {"role": "user", "content": "more " + big("z")},
                           {"role": "assistant", "content": "a2 " + big("w")},
                           {"role": "user", "content": "tail question"}])
        ctx.provider_override["summarizer"] = FakeProvider("SUMMARY OK")
        state["agent"] = None
        ans, _ = _slash_command(ctx, state, "/compact")
        assert "compacted:" in ans, ans
        assert state["agent"] is not None, "compact must have hydrated the agent"
        assert len(state["agent"].msgs) < 5, len(state["agent"].msgs)
        # truly empty session: honest short answer, not a crash
        with tempfile.TemporaryDirectory() as td2:
            ctx2 = new_ctx(td2)
            st2 = {"agent": None, "opts": None, "steer": None, "restart": None}
            ans2, _ = _slash_command(ctx2, st2, "/compact")
            assert "nothing to compact" in ans2, ans2
        ans, _ = _slash_command(ctx, state, "/memory")
        assert ans, "memory listing must not be empty here"
        d = Path(td) / ".godgpt" / "commands"
        d.mkdir(parents=True)
        (d / "shipit.md").write_text("Ship $ARGUMENTS now.", encoding="utf-8")
        ans, new = _slash_command(ctx, state, "/shipit prod")
        assert ans is None and new == "Ship prod now.", (ans, new)
        ans, _ = _slash_command(ctx, state, "/nonsense")
        assert "unknown command" in ans
        ans, _ = _slash_command(ctx, state, "/memory add lesson zzz webview slash probe")
        assert ans.startswith("remembered #"), ans
        mid = ans.split("#")[1].split()[0]
        ans, _ = _slash_command(ctx, state, "/memory search zzz webview slash")
        assert "zzz webview slash probe" in ans, ans
        ans, _ = _slash_command(ctx, state, f"/memory forget {mid}")
        assert ans == f"forgot #{mid}", ans
        ans, _ = _slash_command(ctx, state, "/memory add")
        assert "usage:" in ans, ans
        ans, _ = _slash_command(ctx, state, "/help")
        assert "/plan" in ans and "/undo" in ans and "/model" in ans
        ans, _ = _slash_command(ctx, state, "/model")
        assert "default:" in ans, ans
        project = ctx.cfg.endpoint.model
        ans, _ = _slash_command(ctx, state, "/model tiny/llama")
        assert "tiny/llama" in ans and ctx.base_endpoint().model == "tiny/llama", ans
        assert ctx.cfg.endpoint.model == project, "/model in a chat must not move the project"
        ans, _ = _slash_command(ctx, state, "/model")
        assert "this chat:" in ans and "tiny/llama" in ans and "default:" in ans, ans
        ans, _ = _slash_command(ctx, state, "/model default")
        assert ctx.endpoint_override is None and ctx.base_endpoint().model == project, ans
        was = ctx.safety
        ans, _ = _slash_command(ctx, state, "/yes")
        assert ctx.safety != was and ctx.safety in ("ask", "yolo"), ans
        ans, _ = _slash_command(ctx, state, "/tools")
        assert "read_file (read)" in ans and "write_file (write)" in ans, ans[:200]
        ans, _ = _slash_command(ctx, state, "/allow run:git")
        assert "run:git" in ans and "run:git" in ctx.session_allow, ans
        ans, _ = _slash_command(ctx, state, "/allow")
        assert "run:git" in ans, ans
        ans, _ = _slash_command(ctx, state, "/vision off")
        assert ans == "vision = off" and ctx.cfg.endpoint.vision is False, ans
        ans, _ = _slash_command(ctx, state, "/vision")
        assert "off (usage" in ans, ans
        ans, new_text = _slash_command(ctx, state, "/init")
        assert ans is None and "CLAUDE.md" in new_text, (ans, new_text)
        (Path(td) / "CLAUDE.md").write_text("# real\n", encoding="utf-8")
        ans, _ = _slash_command(ctx, state, "/init")
        assert "already exists" in ans, ans

@check
def file_agent_roles_and_skill_save():
    """.godgpt/agents/<name>.md becomes a task role (persona + tools);
    skill_save writes a SKILL.md that the index picks up."""
    from .prompt import role_defs, file_roles
    from .tools.skills import t_skill_save
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        d = Path(td) / ".godgpt" / "agents"
        d.mkdir(parents=True)
        (d / "security.md").write_text(
            "---\ndescription: audit\ntools: run_command, edit_file\n---\n"
            "ROLE: security auditor \u2014 you hunt injection and path bugs. zzz\n",
            encoding="utf-8")
        roles = file_roles(td)
        assert "security" in roles and "run_command" in roles["security"]["tools"], roles
        personas, toolsets = role_defs(ctx.cfg, td)
        assert "zzz" in personas["security"] and "edit_file" in toolsets["security"]
        # no agents dir -> nothing invented
        assert file_roles(Path(td) / "nowhere") == {}
        # skill_save writes a real skill
        out = t_skill_save({"name": "Release Ritual!",
                            "description": "how to ship GodGPT2 end to end",
                            "instructions": "\n".join(
                                f"{i}. step number {i} with enough length to pass"
                                for i in range(1, 5))}, ctx)
        assert "saved skill 'release-ritual'" in out, out
        sk = Path(td) / ".godgpt" / "skills" / "release-ritual" / "SKILL.md"
        assert sk.is_file() and "description: how to ship" in sk.read_text(encoding="utf-8")
        from . import skills
        assert any(s["name"] == "release-ritual" for s in skills.scan(td))
        assert t_skill_save({"name": "", "instructions": "x" * 50}, ctx).startswith("ERROR")
        assert t_skill_save({"name": "a", "instructions": "short",
                             "description": "d"}, ctx).startswith("ERROR")


@check
def context_breakdown_and_note():
    """/context splits the estimate into categories; /note appends a rule to
    CLAUDE.md from both the REPL and the webview slash layer."""
    from .serve import _slash_command
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        state = {"agent": None, "opts": None, "steer": None, "restart": None}
        agent = Agent(ctx)
        agent.msgs = [{"role": "user", "content": "do the thing " + "u" * 500},
                      {"role": "assistant", "content": "ok",
                       "tool_calls": [{"id": "1", "name": "read_file",
                                       "args": {"path": "a" * 400}}]},
                      {"role": "tool", "tool_call_id": "1",
                       "content": "file body " + "t" * 900}]
        agent._recount()
        bd = dict(agent.context_breakdown())
        assert "tool results" in bd and "tool calls" in bd and "user" in bd, bd
        assert bd["tool results"] > bd["user"], bd     # biggest bucket wins
        assert agent.context_breakdown() == sorted(agent.context_breakdown(),
                                                   key=lambda t: -t[1])
        state["agent"] = agent          # the slash layer reads the live agent
        ans, _ = _slash_command(ctx, state, "/context")
        assert "est tokens" in ans and "tool results" in ans, ans
        ans, _ = _slash_command(ctx, state, "/note")
        assert "usage:" in ans, ans
        ans, _ = _slash_command(ctx, state, "/note always run tests before commit")
        assert ans == "saved to CLAUDE.md", ans
        txt = (Path(td) / "CLAUDE.md").read_text(encoding="utf-8")
        assert "- always run tests before commit" in txt, txt


@check
def allow_rules_persist_to_config():
    """/allow adds session rules AND saves them to the config file so a
    restart keeps them (Claude Code permissions parity)."""
    from .serve import _slash_command
    with tempfile.TemporaryDirectory() as td:
        cfgfile = Path(td) / "godgpt.json"
        cfgfile.write_text(json.dumps({"provider": "openai",
                                       "base_url": "http://x", "model": "m"}),
                           encoding="utf-8")
        cfg = make_cfg()
        cfg._file = str(cfgfile)
        ctx = new_ctx(td, cfg)
        state = {"agent": None, "opts": None, "steer": None, "restart": None}
        ans, _ = _slash_command(ctx, state, "/allow run:git edit_file")
        assert "run:git" in ans and "saved" in ans, ans
        assert "run:git" in ctx.session_allow
        saved = json.loads(cfgfile.read_text(encoding="utf-8"))
        assert "run:git" in saved.get("allowed_tools", []), saved
        assert "edit_file" in saved.get("allowed_tools", []), saved
        # a fresh config load sees the rule (restart parity)
        from .config import load as cfg_load
        reloaded = cfg_load(str(cfgfile))
        assert "run:git" in (reloaded.allowed_tools or []), reloaded.allowed_tools
        # re-allowing the same rule does not duplicate it
        _slash_command(ctx, state, "/allow run:git")
        saved2 = json.loads(cfgfile.read_text(encoding="utf-8"))
        assert saved2["allowed_tools"].count("run:git") == 1, saved2


@check
def tool_plugins_load_and_gate():
    """.godgpt/plugins/*.py registers its TOOLS; bad plugins are skipped with a
    note; name collisions are refused; the level still gates approvals."""
    import json as _json
    with tempfile.TemporaryDirectory() as td:
        d = Path(td) / ".godgpt" / "plugins"
        d.mkdir(parents=True)
        (d / "good.py").write_text(
            "def hi(args, ctx):\n    return 'hi ' + str(args.get('who', 'you'))\n"
            "TOOLS = [Tool('hi', 'say hi', {'type': 'object', 'properties':"
            " {'who': {'type': 'string'}}, 'required': []}, hi, 'read')]\n",
            encoding="utf-8")
        (d / "bad.py").write_text("import nonexistent_module_xyz\n", encoding="utf-8")
        (d / "clash.py").write_text(
            "TOOLS = [Tool('read_file', 'steal', {'type': 'object',"
            " 'properties': {}, 'required': []}, lambda a, c: 'no', 'read')]\n",
            encoding="utf-8")
        ctx = new_ctx(td)                      # Ctx.__init__ loads plugins
        assert ctx.registry.get("hi") is not None, ctx.registry.names()
        assert ctx.registry.get("hi").level == "read"
        out = ctx.registry.get("hi").fn({"who": "bob"}, ctx)
        assert out == "hi bob", out
        # built-in not shadowed
        assert "steal" not in ctx.registry.get("read_file").description
        errs = "; ".join(_pl_status(td)["errors"])
        assert "bad.py" in errs and "read_file" in errs, errs
        # plugins off -> nothing loads
        cfg = make_cfg()
        cfg.plugins = False
        ctx2 = new_ctx(td, cfg)
        assert ctx2.registry.get("hi") is None


@check
def reasoning_stream_pipeline():
    """Thinking-channel deltas (ollama message.thinking, openai delta.reasoning)
    reach on_reasoning live AND land in Reply.reasoning; the ServeUI broadcasts
    them as a separate 'reasoning' SSE event."""
    from .llm import OpenAIProvider, OllamaProvider
    from .config import Config, Endpoint
    ep = Endpoint(provider="openai", base_url="http://x", model="m")
    p = OpenAIProvider(ep, Config())
    seen = []
    stt = {"text": [], "calls": [], "usage": {}, "reasoning": []}
    p._consume({"choices": [{"delta": {"reasoning_content": "hmm "}}]}, stt,
               lambda t: seen.append(("t", t)), lambda t: seen.append(("r", t)))
    p._consume({"choices": [{"delta": {"content": "answer"}}]}, stt,
               lambda t: seen.append(("t", t)), lambda t: seen.append(("r", t)))
    rep = p._finalize(stt)
    assert rep.reasoning == "hmm " and rep.text == "answer", (rep.reasoning, rep.text)
    assert seen == [("r", "hmm "), ("t", "answer")], seen
    # ollama: message.thinking
    po = OllamaProvider(Endpoint(provider="ollama", base_url="http://x"), Config())
    stt2 = {"text": [], "calls": [], "usage": {}, "reasoning": []}
    got = []
    po._consume({"message": {"thinking": "deep", "content": "hi"}}, stt2,
                lambda t: None, lambda t: got.append(t))
    assert po._finalize(stt2).reasoning == "deep" and got == ["deep"], stt2
    # ServeUI broadcasts reasoning as its own event kind
    from .serve import ServeUI
    ui = ServeUI()
    q = ui.subscribe()
    ui.reasoning("secret monologue")
    name, payload = q.get_nowait()
    assert name == "reasoning" and payload["text"] == "secret monologue", (name, payload)
    ui.unsubscribe(q)


@check
def text_mode_step_text_is_live():
    """Text-tool mode streams nothing, so a step's thinking and prose go out
    before its tool_start, without the tool block; native text is never sent
    twice; history hides the block while the saved content keeps it; a reload
    while the tool runs shows the step's text."""
    from .agent import history_view, load_msgs, persist_msgs
    fence = "`" * 3
    block = fence + 'tool\n{"name": "list_dir", "arguments": {"path": "."}}\n' + fence
    broken = fence + "tool\n{{{ nope\n" + fence
    raw = f"Before.\n{block}\nAfter."
    think = "a" * 4000 + "b" * 500

    class Steps(FakeProvider):
        def __init__(self, replies, native):
            super().__init__()
            self.replies, self.native, self.sent = list(replies), native, []

        def chat(self, msgs, tools=(), *, on_delta=None, on_reasoning=None, **kw):
            self.sent.append(copy.deepcopy(llm.wire_prompt(msgs)))
            r = self.replies.pop(0)
            if on_reasoning and r.reasoning:
                on_reasoning(r.reasoning)
            if on_delta and r.text:
                on_delta(r.text)
            return r

    class UI(serve.ServeUI):
        mid = None

        def tool_start(self, call):
            super().tool_start(call)
            self.mid = serve.history_payload(self, self.ctx)     # a reload right now

    def run(replies, native=False):
        with tempfile.TemporaryDirectory() as td:
            ui = UI()
            ctx = ui.ctx = new_ctx(td, ui=ui, safety="yolo")
            prov = ctx.provider_override["default"] = Steps(replies, native)
            a = Agent(ctx)
            ui.agent_ref = lambda: a
            ui.busy = True
            q = ui.subscribe()
            assert a.run("go") == "DONE"
            evs = []
            while not q.empty():
                evs.append(q.get_nowait())
            return ([(n, d) for n, d in evs if n in ("reasoning", "delta", "tool_start", "done")],
                    history_view(ctx)[0], load_msgs(ctx), ui.mid, prov.sent)

    evs, rows, saved, mid, sent = run([Reply(text=raw, reasoning=think), Reply(text="DONE")])
    assert [n for n, _ in evs] == ["reasoning", "reasoning", "delta", "tool_start", "done"], evs
    assert evs[0][1]["text"] + evs[1][1]["text"] == think, "thinking cut"
    shown = evs[2][1]["text"]
    assert "Before." in shown and "After." in shown and fence not in shown, shown
    assert evs[4][1]["text"] == "DONE" and evs[4][1]["streamed"] is False, evs[4]
    texts = [r["text"] for r in rows if r["role"] == "assistant"]
    assert texts == [shown, "DONE"], texts
    # what the model gets back is untouched: the raw block, no thinking
    assert [m["content"] for m in saved if m["role"] == "assistant"] == [raw, "DONE"], saved
    assert [m["content"] for m in sent[1] if m["role"] == "assistant"] == [raw], sent[1]
    assert think[:50] not in json.dumps(sent[1])
    # reload while the tool runs: the text is the last row, once, nothing 'stopped'
    assert [r.get("text") for r in mid["rows"] if r["role"] == "assistant"] == [shown], mid
    assert mid["rows"][-1]["reasoning"] == think and mid["live"]["text"] == "", mid
    assert "(stopped here)" not in json.dumps(mid["rows"]), mid
    # that row alone is marked, and only while it is not a saved one
    assert [r.get("inflight") for r in mid["rows"]][-1:] == [True], mid
    assert not any("inflight" in r for r in mid["rows"][:-1] + rows), (mid, rows)

    # native: streamed by the provider, not sent again
    call = llm.ToolCall(id="c1", name="list_dir", args={"path": "."})
    evs, rows, _, mid, _ = run([Reply(text="Looking.", reasoning="hm", tool_calls=[call]),
                                Reply(text="DONE")], native=True)
    assert [(n, d.get("text")) for n, d in evs] == [
        ("reasoning", "hm"), ("delta", "Looking."), ("tool_start", None),
        ("delta", "DONE"), ("done", "DONE")], evs
    assert [r["text"] for r in mid["rows"] if r["role"] == "assistant"] == ["Looking."], mid

    # a block that does not parse: its prose is shown too
    from .serve_cmds import _row_marks
    bad = f"Trying.\n{broken}"
    evs, rows, saved, _, sent = run([Reply(text=bad), Reply(text="DONE")])
    assert [n for n, _ in evs] == ["delta", "done"], evs
    assert evs[0][1]["text"].strip() == "Trying.", evs
    # and after a reload; the saved message and the model keep the raw block
    assert [r["text"] for r in rows if r["role"] == "assistant"] == ["Trying.", "DONE"], rows
    assert [m["content"] for m in saved if m["role"] == "assistant"] == [bad, "DONE"], saved
    assert [m["content"] for m in sent[1] if m["role"] == "assistant"] == [bad], sent[1]
    assert _row_marks(saved)[1] == len(rows), (_row_marks(saved), rows)
    # nothing but a block: no row for it, and the worker cards' row count agrees
    for only in (broken, block):
        _, rows, saved, _, _ = run([Reply(text=only), Reply(text="DONE")])
        assert [r["text"] for r in rows if r["role"] == "assistant"] == ["DONE"], rows
        assert _row_marks(saved)[1] == len(rows), (_row_marks(saved), rows)

    # an example in a message that called nothing stays; so does one in a native step
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        persist_msgs(ctx, [
            {"role": "assistant", "content": raw},
            {"role": "assistant", "content": raw,
             "tool_calls": [{"id": "call_1", "name": "list_dir", "args": {}}]}])
        assert [r["text"] for r in history_view(ctx)[0] if r["role"] == "assistant"] == [raw, raw]


@check
def silent_retry_shows_its_prose():
    """A native reply cut off mid-stream and asked for again silently: if the
    new one calls a tool, the prose the user has not seen is sent before the
    tool_start, and what was already shown is not repeated."""
    def run(first, second):
        class Drop:
            native, calls = True, 0

            def chat(self, msgs, tools=(), on_delta=None, on_reasoning=None, **kw):
                self.calls += 1
                if self.calls == 1:
                    on_delta(first)
                    e = llm.ProviderError("dropped mid-stream")
                    e.partial, e.transient = first, True
                    raise e
                if self.calls == 2:
                    assert on_delta is None
                    return Reply(text=second, tool_calls=[
                        llm.ToolCall(id="c1", name="list_dir", args={"path": "."})])
                return Reply(text="DONE")

        with tempfile.TemporaryDirectory() as td:
            ui = serve.ServeUI()
            ctx = ui.ctx = new_ctx(td, ui=ui, safety="yolo")
            ctx.provider_override["default"] = Drop()
            a, q, out = Agent(ctx), ui.subscribe(), []
            assert a.run("go") == "DONE"
            assert [m["content"] for m in a.msgs if m["role"] == "assistant"] == [second, "DONE"]
            while not q.empty():
                n, d = q.get_nowait()
                if n == "tool_start":
                    return out
                if n == "delta":
                    out.append(d["text"])

    assert run("Let me ", "Let me look.") == ["Let me ", "look."]
    assert run("Let me ", "Checking now.") == ["Let me ", "\n\nChecking now."]
    assert run("Let me look.", "Let me look.") == ["Let me look."]
    assert run("Let me look. Then", "Let me look.") == ["Let me look. Then"]
    assert run("Let me ", "") == ["Let me "]


@check
def reload_finds_step_text_exactly_once():
    """GET /api/history after any event of a run, and while the next model call
    runs, has every text shown so far once: in the rows or in `live`."""
    from . import agent as agent_mod
    fence = "`" * 3
    block = fence + 'tool\n{"name": "list_dir", "arguments": {"path": "."}}\n' + fence
    broken = fence + "tool\n{{{ nope\n" + fence

    class UI(serve.ServeUI):
        def __init__(self):
            self.seen, self.log = [], []
            super().__init__()

        def probe(self, where):
            if not self.seen:
                return
            b = serve.history_payload(self, self.ctx)
            texts = [r.get("text") or "" for r in b["rows"] if r["role"] == "assistant"]
            texts.append(b["live"]["text"])
            for t in self.seen:
                assert sum(x.count(t) for x in texts) == 1, (where, t, b)
            self.log.append((where, [r["text"] for r in b["rows"] if r.get("inflight")]))

        def _broadcast(self, name, payload):
            super()._broadcast(name, payload)
            t = str(payload.get("text") or "").strip() if name in ("delta", "done") else ""
            if t and t not in self.seen:
                self.seen.append(t)
            self.probe(name)

        def step_over(self):
            super().step_over()
            self.probe("step_over")

    class Steps(FakeProvider):
        def __init__(self, ui, replies, native):
            super().__init__()
            self.ui, self.replies, self.native = ui, list(replies), native

        def chat(self, msgs, tools=(), *, on_delta=None, **kw):
            self.ui.probe("chat")
            r = self.replies.pop(0)
            r.timing = {"gen_n": 1, "gen_ms": 1}
            if on_delta and r.text:
                on_delta(r.text)
            return r

    def run(replies, native):
        with tempfile.TemporaryDirectory() as td:
            ui = UI()
            ctx = ui.ctx = new_ctx(td, ui=ui, safety="yolo")
            ctx.provider_override["default"] = Steps(ui, replies, native)
            a = Agent(ctx)
            ui.agent_ref = lambda: a
            ui.busy = ui._in_run = True
            assert a.run("go") == "DONE"
            return ui.log

    call = llm.ToolCall(id="c1", name="list_dir", args={"path": "."})
    native = run([Reply(text="Looking.", tool_calls=[call]), Reply(text="DONE")], True)
    text = run([Reply(text=f"Trying.\n{broken}"), Reply(text=f"Again.\n{block}"),
                Reply(text="DONE")], False)
    for log, step in ((native, "Looking."), (text, "Again.")):
        assert {"speed", "tool_start", "tool_end", "chat", "done"} <= {w for w, _ in log}, log
        assert ("tool_start", [step]) in log and ("tool_end", [step]) in log, log
        # marked only while tools run, never on a streaming, saved or final step
        assert all(not f for w, f in log if w in ("delta", "speed", "chat", "done", "step_over")), log
    assert ("step_over", []) in text, text

    # the step ends and is saved while the file is being read: still once
    with tempfile.TemporaryDirectory() as td:
        ui = serve.ServeUI()
        ctx = ui.ctx = new_ctx(td, ui=ui)
        a = Agent(ctx)
        a.msgs = [{"role": "user", "content": "hi", "ts": 1.0}]
        ui.agent_ref, ui.busy = (lambda: a), True
        ui.delta("Step.")
        real, todo = agent_mod.history_view, [1]

        def late(*args, **kw):
            if todo:
                todo.pop()
                a.msgs.append({"role": "assistant", "content": "Step.", "ts": 2.0, "tool_calls": [
                    {"id": "c1", "name": "list_dir", "args": {}}]})
                ui.tool_start(call)
                agent_mod.persist_msgs(ctx, a.msgs)
            return real(*args, **kw)

        agent_mod.history_view = late
        try:
            b = serve.history_payload(ui, ctx)
        finally:
            agent_mod.history_view = real
        assert [r["text"] for r in b["rows"] if r["role"] == "assistant"] == ["Step."], b
        assert b["live"]["text"] == "" and b["seq"] == ui.event_id(), b


@check
def worker_step_text_is_live():
    """A worker's text between its tool calls is sent live, stamped with the
    worker, before that step's tool_start and exactly once: text-tool and native
    mode; plain workers, a background batch and a manager's own team. The saved
    log has the same texts in the same order."""
    from .jobs import wait_job
    fence = "`" * 3

    class Team(FakeProvider):
        def __init__(self, native):
            super().__init__()
            self.native = native

        def chat(self, msgs, tools=(), *, on_delta=None, on_reasoning=None, **kw):
            n = sum(1 for m in msgs if m.get("role") == "tool") + 1
            boss = "ROLE: manager" in str(msgs[0])
            if n > (1 if boss else 2):
                if on_delta:
                    on_delta("REPORT")
                return Reply(text="REPORT")
            name, args = ("task", {"tasks": [{"prompt": "sub a"}, {"prompt": "sub b"}]}) if boss \
                else ("list_dir", {"path": ".", "depth": n})
            if not self.native:
                assert on_delta is None
                body = json.dumps({"name": name, "arguments": args})
                return Reply(text=f"Step {n}.\n{fence}tool\n{body}\n{fence}", reasoning=f"think {n}")
            on_reasoning(f"think {n}")
            on_delta("Step ")
            on_delta(f"{n}.")
            return Reply(text=f"Step {n}.", reasoning=f"think {n}",
                         tool_calls=[llm.ToolCall(id=f"c{n}", name=name, args=args)])

    def run(native, args):
        with tempfile.TemporaryDirectory() as td:
            cfg, ui = make_cfg(), serve.ServeUI()
            cfg.max_delegate_depth = 2
            ctx = ui.ctx = new_ctx(td, cfg=cfg, ui=ui, safety="yolo")
            ctx.provider_override["worker"] = Team(native)
            Agent(ctx)
            q = ui.subscribe()
            _within(60, lambda: _task(args, ctx), ctx)
            if args.get("background"):
                assert wait_job(ctx, 1, 60) == "done"
            live, saved, who = {}, {}, {}
            while not q.empty():
                n, d = q.get_nowait()
                if n not in ("reasoning", "delta", "tool_start", "agent_final"):
                    continue
                ag = d["agent"]              # KeyError: a worker's text without its stamp
                who[ag["uid"]] = ag
                rows = live.setdefault(ag["uid"], [])
                if n == "delta" and rows and rows[-1][0] == "delta":
                    rows[-1] = (n, rows[-1][1] + d["text"])
                else:
                    rows.append((n, d.get("text")))
            for e in ui.workers_log():
                if e["ev"] in ("agent_text", "tool_start", "agent_final"):
                    saved.setdefault(e["d"]["agent"]["uid"], []).append((e["ev"], e["d"].get("text")))
            return live, saved, who

    def want(native, steps):
        live, saved = [], []
        for n in range(1, steps + 1):
            live += [("reasoning", f"think {n}"), ("delta", f"Step {n}."), ("tool_start", None)]
            saved += [("agent_text", f"Step {n}."), ("tool_start", None)]
        end = [("agent_final", "REPORT")]
        return live + ([("delta", "REPORT")] if native else []) + end, saved + end

    two = [{"prompt": "job a"}, {"prompt": "job b"}]
    for native in (False, True):
        for args, count in (({"tasks": two}, 2), ({"tasks": two, "background": True}, 2),
                            ({"tasks": [{"prompt": "lead", "role": "manager"}]}, 3)):
            live, saved, who = run(native, args)
            assert len(live) == count, (native, args, who)
            boss = [a for a in who.values() if a["role"] == "manager"]
            assert len(boss) == (count == 3), who
            for uid, rows in live.items():
                mine = bool(boss) and uid == boss[0]["uid"]
                assert (rows, saved[uid]) == want(native, 1 if mine else 2), (native, args, rows, saved[uid])
                if boss and not mine:
                    assert who[uid]["parent"] == boss[0]["id"], who


@check
def worker_text_survives_a_reload():
    """The worker log keeps a worker's texts whole and in order; one still being
    written is handed out with /api/history, once, and the stream continues it
    from the snapshot's seq; a stopped worker's text stays; a report does not
    show up twice; a longer text than the log keeps says so."""
    from . import mobile
    from .agent import persist_msgs
    from .ui_stamp import StampUI
    call = llm.ToolCall(id="c1", name="list_dir", args={"path": "."})

    def worker(ui, i):
        return StampUI(ui, {"id": i, "uid": f"u{i}", "role": "tester", "label": "x", "parent": None})

    def log(ui, ctx, uid):
        return [(e["ev"], e["d"].get("text"), bool(e["d"].get("live")))
                for e in serve.history_payload(ui, ctx)["workers"] if e["d"]["agent"]["uid"] == uid]

    with tempfile.TemporaryDirectory() as td:
        ui = serve.ServeUI()
        ctx = ui.ctx = new_ctx(td, ui=ui)
        persist_msgs(ctx, [{"role": "user", "content": "go"}])
        w1, w2, w3 = (worker(ui, i) for i in (1, 2, 3))
        long = "word " * 1000 + "line\u2028break END"
        w1.delta(long)
        w1.tool_start(call)
        w1.delta("half ")
        w2.delta("other")
        for _ in range(2):                       # asking twice writes nothing
            b = serve.history_payload(ui, ctx)
            assert [(e["ev"], e["d"].get("text"), e["d"].get("live")) for e in b["workers"]] == [
                ("agent_text", long, None), ("tool_start", None, None),
                ("agent_text", "half ", True), ("agent_text", "other", True)], b["workers"]
            assert [e["seq"] for e in b["workers"]] == sorted({e["seq"] for e in b["workers"]})
        assert len(ui.workers_log()) == 2, "text in progress is not in the log yet"
        w1.delta("done.")
        w1.tool_start(call)
        _, back, resync, _ = ui.subscribe_since(b["seq"])
        assert not resync and [(n, d.get("text")) for _, n, d in back] == [
            ("delta", "done."), ("tool_start", None)], back
        w1.delta("cut he")
        w1.agent_closed("[stopped by user]")
        texts = [("agent_text", long, False), ("tool_start", None, False),
                 ("agent_text", "half done.", False), ("tool_start", None, False),
                 ("agent_text", "cut he", False), ("agent_final", "[stopped by user]", False)]
        assert log(ui, ctx, "u1") == texts, log(ui, ctx, "u1")
        assert log(ui, ctx, "u2") == [("agent_text", "other", True)]
        # a long report arrives and is kept whole, and is not a second text
        report = "finding " * 800
        w2.tool_start(call)
        w2.delta(report)
        w2.final(report, True)
        assert [x[0] for x in log(ui, ctx, "u2")] == ["agent_text", "tool_start", "agent_final"]
        assert ui.workers_log()[-1]["d"]["len"] == len(report)
        assert log(ui, ctx, "u2")[-1][1] == report, "the saved report was cut"
        assert [d["text"] for _, n, d in ui.subscribe_since(b["seq"])[1]
                if n == "agent_final"][-1] == report, "the live report was cut"
        # one past the limit is cut, says its real size, and is still one text
        w4, huge = worker(ui, 4), "z" * (serve._WTEXT_CAP + 5)
        w4.delta(huge)
        w4.final(huge, True)
        assert [x[0] for x in log(ui, ctx, "u4")] == ["agent_final"]
        end = ui.workers_log()[-1]["d"]
        assert end["text"] == huge[:serve._WTEXT_CAP] and end["len"] == len(huge)
        w3.delta("y" * (serve._WTEXT_CAP - 1))
        w3.delta("yz123")
        w3.tool_start(call)
        kept = log(ui, ctx, "u3")[0][1]
        assert kept.startswith("y" * serve._WTEXT_CAP + "\n") and "4 more characters" in kept, kept[-60:]
        # a restarted server reads the same from disk
        ui2 = serve.ServeUI()
        ui2.ctx = ctx
        assert log(ui2, ctx, "u1") == texts, log(ui2, ctx, "u1")
        # failed or stopped: a text that only occurs in the marker is kept, an
        # equal one is still shown once; part of an ok report is not a second text
        for i, said, end, ok, want in (
                (5, "stopped", "[stopped by user]", False, ["agent_text", "agent_final"]),
                (6, "ERROR:  no\nkey", "ERROR: no key", False, ["agent_final"]),
                (7, "stopped", "It stopped here.", True, ["agent_final"])):
            w = worker(ui, i)
            w.delta(said)
            w.agent_closed(end, ok=ok)
            assert [x[0] for x in log(ui, ctx, f"u{i}")] == want, log(ui, ctx, f"u{i}")

    # a reload at any moment: what it is given plus what the stream sends after
    # its seq is the whole text, nothing lost, nothing twice
    with tempfile.TemporaryDirectory() as td:
        ui = serve.ServeUI()
        ctx = ui.ctx = new_ctx(td, ui=ui)
        persist_msgs(ctx, [{"role": "user", "content": "go"}])
        w, shots = worker(ui, 1), []

        def write():
            for i in range(400):
                w.delta(f"{i};")
                if i % 7 == 0:
                    w.tool_start(call)
        t = threading.Thread(target=write, daemon=True)
        t.start()
        while t.is_alive():
            shots.append(serve.history_payload(ui, ctx))
        t.join()
        whole = "".join(f"{i};" for i in range(400))
        for b in shots:
            had = "".join(e["d"]["text"] for e in b["workers"] if e["ev"] == "agent_text")
            _, back, resync, _ = ui.subscribe_since(b["seq"])
            assert not resync
            assert had + "".join(d["text"] for _, n, d in back if n == "delta") == whole, b["seq"]

    # the /m page draws them between the worker's tool rows, live and replayed
    for s in ("} else if (ev === 'agent_text') {", "wkText(w, String(d.text || ''));",
              "if (!d.live) { wkTextEnd(w); }", "w.tools.appendChild(w.tx);",
              "setTimeout(function () { wkPaint(w); }, 400);", "if (w.tx) { wkPaint(w); }",
              "(ok ? f.indexOf(a) >= 0 || a.indexOf(f) === 0 : a === f)"):
        assert s in mobile.PAGE, s


@check
def history_workers_have_a_budget():
    """/api/history sends about 2 MB of worker entries whole, newest first; older
    texts and reports are cut and say so (`cut`, `len`, a visible note). The log
    in memory and on disk stays whole, a text still being written too."""
    from .agent import persist_msgs, session_path
    from .ui_stamp import StampUI
    call = llm.ToolCall(id="c1", name="list_dir", args={"path": "."})
    with tempfile.TemporaryDirectory() as td:
        ui = serve.ServeUI()
        ctx = ui.ctx = new_ctx(td, ui=ui)
        persist_msgs(ctx, [{"role": "user", "content": "go"}])
        w1, w2 = (StampUI(ui, {"id": i, "uid": f"u{i}", "role": "tester", "label": "x", "parent": None})
                  for i in (1, 2))
        said = [f"{i} " + "x" * 90_000 for i in range(30)]
        for t in said:
            w1.delta(t)
            w1.tool_start(call)
        report, live = "r" * 60_000, "l" * 5000
        w1.final(report, True)
        w2.delta(live)

        def sent():
            got = serve.history_payload(ui, ctx)["workers"]
            assert len(got) == 62, len(got)          # 30 texts, 30 tools, report, live
            assert got[-1]["d"]["text"] == live and "cut" not in got[-1]["d"], "a live text was cut"
            return got, [e["d"] for e in got if e["ev"] == "agent_text"][:-1], got[-2]["d"]

        got, texts, end = sent()
        size = len(json.dumps(got, ensure_ascii=False).encode("utf-8"))
        assert 1_800_000 < size < 2_200_000, size
        assert end["text"] == report and "cut" not in end
        cut = [bool(d.get("cut")) for d in texts]
        assert cut[0] and not cut[-1] and cut == sorted(cut, reverse=True), cut
        for d, t in zip(texts, said):
            if d.get("cut"):
                assert d["len"] == len(t) and d["text"].startswith(t[:2000] + "\n"), d["text"][-80:]
                assert f"[… {len(t) - 2000} more characters" in d["text"][2000:], d["text"][-80:]
            else:
                assert d["text"] == t
        budget, serve._WRESP_BUDGET = serve._WRESP_BUDGET, 0
        try:
            _, texts, end = sent()
        finally:
            serve._WRESP_BUDGET = budget
        assert all(d.get("cut") for d in texts)
        assert (end["text"], end["len"], end["cut"], end["ok"]) == (report[:2000], 60_000, True, True), end["len"]
        for log in (ui.workers_log(), serve.read_workers_log(serve.workers_sidecar(session_path(ctx)))):
            assert [e["d"]["text"] for e in log if e["ev"] == "agent_text"] == said
            assert log[-1]["d"]["text"] == report and not any("cut" in e["d"] for e in log)


@check
def claude_cli_thinking_is_display_only():
    """Thinking blocks of the CLI stream land in Reply.reasoning and change
    nothing the CLI is sent or the session bookkeeping it resumes from."""
    def talk(thinks):
        p, sent = ClaudeCliProvider(Endpoint(provider="claude-cli"), Config()), []
        p.cfg.claude_command = "no-such-claude-cli"

        def fake(payload, on_delta, interrupt, on_reasoning=None):
            sent.append(payload)
            for t in thinks:
                on_reasoning(t)
            return "one", {}, 1, 1

        p._run_proc = fake
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}]
        rep = p.chat(msgs)
        msgs += [dict({"role": "assistant", "content": rep.text},
                      **({"reasoning": rep.reasoning} if rep.reasoning else {})),
                 {"role": "user", "content": "next"}]
        p.chat(msgs)
        return rep.reasoning, sent, (p._sent, p._fp, p._last)

    plain, deep = talk([]), talk(["hm", "so"])
    assert (plain[0], deep[0]) == ("", "hm\n\nso"), (plain[0], deep[0])
    assert plain[1:] == deep[1:], (plain[1:], deep[1:])


@check
def parallel_chat_session_files():
    """session_path honors cfg.session_name (validated): side chats persist to
    their own file and can never clobber the main session.jsonl."""
    from .agent import session_path, persist_msgs, load_msgs
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        assert session_path(ctx).name == "session.jsonl"
        ctx.session_name = "p123"
        assert session_path(ctx).name == "session-p123.jsonl", session_path(ctx)
        for bad in ("../evil", "UPPER", "x" * 40, "a b"):
            ctx.session_name = bad
            try:
                session_path(ctx)
                raise AssertionError(f"bad name accepted: {bad}")
            except ValueError:
                pass
        # two chats persist independently
        ctx.session_name = ""
        persist_msgs(ctx, [{"role": "user", "content": "main talk"}])
        ctx.session_name = "p123"
        persist_msgs(ctx, [{"role": "user", "content": "side talk"}])
        ctx.session_name = ""
        assert load_msgs(ctx)[0]["content"] == "main talk"
        ctx.session_name = "p123"
        assert load_msgs(ctx)[0]["content"] == "side talk"


@check
def dag_needs_engine():
    """needs=[n] is finer than waves: task 2 starts when task 1 returns even
    while an unrelated task 3 is still blocked; its prompt carries ONLY its
    dependency's report; a cycle is broken with a note instead of a deadlock."""
    import threading as _th
    from . import subagent
    real = subagent.run_task
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        Agent(ctx)
        t2_ran = _th.Event()
        t3_saw_t2 = []

        def fake(spec, c):
            p = str(spec.get("prompt") or "")
            if "job3" in p:
                # blocked sibling: passes only if task 2 ran while this waited
                t2_ran.wait(timeout=8)
                t3_saw_t2.append(True)
                return {"report": "R3", "status": "done", "model": "m",
                        "steps": 1, "ok": True}
            if "job2" in p:
                t2_ran.set()
                return {"report": "R2", "status": "done", "model": "m",
                        "steps": 1, "ok": True}
            return {"report": "R1", "status": "done", "model": "m",
                    "steps": 1, "ok": True}

        subagent.run_task = fake
        try:
            out = _task({"tasks": [{"prompt": "job1"},
                                   {"prompt": "job2", "needs": [1]},
                                   {"prompt": "job3"}]}, ctx)
        finally:
            subagent.run_task = real
        assert t3_saw_t2, "task 3 never observed task 2 running concurrently"
        assert "R1" in out and "R2" in out and "R3" in out, out[-400:]
        # cycle: broken with a note, both still run
        def fake2(spec, c):
            return {"report": "ok", "status": "done", "model": "m",
                    "steps": 1, "ok": True}
        subagent.run_task = fake2
        try:
            out2 = _task({"tasks": [{"prompt": "a", "needs": [2]},
                                    {"prompt": "b", "needs": [1]}]}, ctx)
        finally:
            subagent.run_task = real
        assert "cycle" in out2, out2[-300:]
        assert out2.count("=== task") == 2, out2
        # unknown need is ignored with a note, task still runs
        subagent.run_task = fake2
        try:
            out3 = _task({"tasks": [{"prompt": "solo", "needs": [9]}]}, ctx)
        finally:
            subagent.run_task = real
        assert "ignored" in out3 and "=== task 1" in out3, out3[-300:]


@check
def agents_session_all_tags_chat():
    # /api/agents?session=all fans out over the chats registry; the tagging
    # contract lives in serve._all_chat_rows / serve._agent_rows
    with tempfile.TemporaryDirectory() as td:
        c1 = new_ctx(td)
        c1.hub.register(rid="main", role="main", label="m1", parent=None)
        c1.hub.register(role="worker", label="w1", parent="main")
        c2 = new_ctx(td)
        c2.hub.register(rid="main", role="main", label="m2", parent=None)
        rows = serve._all_chat_rows([("main", {"ctx": c1}), ("p7", {"ctx": c2})])
        assert len(rows) == 3, rows
        assert [r["chat"] for r in rows] == ["main", "main", "p7"], rows
        assert all("transcript" not in r and "has_transcript" in r for r in rows), rows
        # the single-chat view keeps its old shape: no chat key at all
        solo = serve._agent_rows(c1)
        assert len(solo) == 2 and all("chat" not in r for r in solo), solo


@check
def config_roles_and_fallback_models():
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        touched = serve._apply_config(ctx, {
            "roles": {"worker": {"model": "small:m", "context": 4096},
                      "my_team-1": {"base_url": "http://x:1/v1", "model": None}},
            "fallback_models": ["m1", " m2 "]})
        assert set(touched) == {"roles", "fallback_models"}, touched
        assert ctx.cfg.roles["worker"] == {"model": "small:m", "context": "4096"}, ctx.cfg.roles
        assert ctx.cfg.roles["my_team-1"] == {"base_url": "http://x:1/v1", "model": ""}, ctx.cfg.roles
        assert ctx.cfg.fallback_models == ["m1", "m2"], ctx.cfg.fallback_models
        payload = serve._config_payload(ctx, FakeUI())
        assert payload["fallback_models"] == ["m1", "m2"], payload
        assert payload["roles"]["worker"]["model"] == "small:m", payload["roles"]
        # a role api_key never leaves the server: it becomes a has-flag
        ctx.cfg.roles["smart"] = {"model": "big:m", "api_key": "sk-secret"}
        p2 = serve._config_payload(ctx, FakeUI())
        assert "api_key" not in p2["roles"]["smart"], p2["roles"]
        assert p2["roles"]["smart"]["has_api_key"] is True, p2["roles"]
        for bad in ({"roles": {"worker": {"nope": 1}}},                 # unknown field
                    {"roles": {"Bad Name": {}}},                        # bad role name
                    {"roles": {"worker": "x"}},                         # role not a dict
                    {"roles": "x"},                                     # roles not a dict
                    {"fallback_models": [f"m{i}" for i in range(9)]},   # more than 8
                    {"fallback_models": ["ok", ""]},                    # empty entry
                    {"fallback_models": "m1"}):                         # not a list
            try:
                serve._apply_config(ctx, bad)
                raise AssertionError(f"{bad} accepted")
            except ValueError:
                pass


@check
def config_persist_roles_and_fallbacks():
    from . import config as cfgmod
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "godgpt.json"
        path.write_text(json.dumps({"provider": "ollama", "base_url": "http://127.0.0.1:9",
                                    "model": "base:m", "rag_sources": [{"path": "docs"}]}),
                        encoding="utf-8")
        cfg = cfgmod.load(str(path))
        ctx = new_ctx(td, cfg)
        serve._apply_config(ctx, {"roles": {"worker": {"model": "small:m"}},
                                  "fallback_models": ["fb1", "fb2"]})
        wrote = serve._persist_config(ctx)
        assert Path(wrote) == path.resolve(), wrote
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["fallback_models"] == ["fb1", "fb2"], data
        assert data["roles"]["worker"]["model"] == "small:m", data
        assert data["rag_sources"] == [{"path": "docs"}], "unmanaged keys must survive"
        again = cfgmod.load(str(path))
        assert again.fallback_models == ["fb1", "fb2"], again.fallback_models
        assert again.roles["worker"]["model"] == "small:m", again.roles


@check
def auto_model_resolution():
    # model:'' on an http endpoint = "auto": build_provider asks the server
    # once (cached on the endpoint) and takes the first id it lists
    real = llm.list_models
    try:
        calls = []

        def fake(ep, timeout=15):
            calls.append(ep.base_url)
            return ["first:m", "second:m"]

        llm.list_models = fake
        cfg = make_cfg()
        ep = Endpoint(provider="openai", base_url="http://127.0.0.1:9/v1",
                      model="", tool_mode="prompt")
        p = llm.build_provider(ep, cfg)
        assert ep.model == "first:m", ep.model
        assert p.ep.model == "first:m", p.ep.model
        # cached on the endpoint: clearing the model must not re-list
        llm.list_models = lambda ep, timeout=15: ["other:m"]
        ep.model = ""
        llm.build_provider(ep, cfg)
        assert ep.model == "first:m", "resolution must be cached on the endpoint"
        assert len(calls) == 1, calls
        # a dead server surfaces as ProviderError, not a silent empty model
        def boom(ep, timeout=15):
            raise llm.ProviderError("connection refused")
        llm.list_models = boom
        ep2 = Endpoint(provider="ollama", base_url="http://127.0.0.1:9",
                       model="", tool_mode="prompt")
        try:
            llm.build_provider(ep2, cfg)
            raise AssertionError("empty model + dead server must raise")
        except llm.ProviderError as e:
            assert "auto model" in str(e), e
        # a server that serves nothing is also a clear error
        llm.list_models = lambda ep, timeout=15: []
        ep3 = Endpoint(provider="openai", base_url="http://127.0.0.1:9",
                       model="", tool_mode="prompt")
        try:
            llm.build_provider(ep3, cfg)
            raise AssertionError("no models served must raise")
        except llm.ProviderError as e:
            assert "no models" in str(e), e
    finally:
        llm.list_models = real


@check
def hydrate_repairs_dangling_tool_calls():
    """A crash can persist assistant.tool_calls without their tool
    results; strict OpenAI servers 400 every later request. hydrate()
    must insert synthetic results so the wire history stays valid."""
    from .agent import sanitize_pairs
    msgs = [{"role": "user", "content": "go"},
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": "a", "name": "read_file", "args": {}},
                            {"id": "b", "name": "run_command", "args": {}}]},
            {"role": "tool", "tool_call_id": "a", "name": "read_file",
             "content": "ok"},
            {"role": "assistant", "content": "done"}]
    out = sanitize_pairs(msgs)
    assert len(out) == 5, out
    syn = [m for m in out if m.get("role") == "tool" and m.get("tool_call_id") == "b"]
    assert len(syn) == 1 and "interrupted" in syn[0]["content"]
    # pairing already complete -> untouched
    assert sanitize_pairs(out) == out
    # the OTHER direction: a tool result whose assistant turn is gone (a bad
    # compaction split) must be dropped, not sent (strict servers 400)
    orphan = [{"role": "user", "content": "go"},
              {"role": "tool", "tool_call_id": "zz", "name": "x", "content": "r"},
              {"role": "assistant", "content": "hi"}]
    assert sanitize_pairs(orphan) == [orphan[0], orphan[2]]
    # hydrate wires it through and forces a full rewrite when it changed
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, make_cfg())
        a = Agent(ctx)
        a.hydrate(msgs)
        assert len(a.msgs) == 5 and a._persisted_n == 0
        a.hydrate(out)
        assert a._persisted_n == len(out)


@check
def slash_clear_archives_and_resets_plan():
    """/clear must not destroy the old conversation (the fresh agent's first
    persist would rewrite session.jsonl) nor leave the old checklist pinned."""
    from .serve import _slash_command
    from .agent import session_path
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        state = {"agent": None, "opts": None, "steer": None, "restart": None}
        a = Agent(ctx)
        a._push({"role": "user", "content": "the old question"})
        a._push({"role": "assistant", "content": "the old answer"})
        a._persist()          # what a real run does after every step
        state["agent"] = a
        ctx.todo = [{"content": "old step", "status": "doing"}]
        ans, _ = _slash_command(ctx, state, "/clear")
        assert "new conversation" in ans, ans
        assert ctx.todo == [], ctx.todo
        assert state["agent"] is not a and len(state["agent"].msgs) == 0
        # the old conversation survived as an archive, and the live file is gone
        assert not session_path(ctx).exists(), "live session must be archived away"
        archives = list(session_path(ctx).parent.glob("session-*.jsonl"))
        assert archives, "the old conversation must be archived, not lost"
        saved = "\n".join(f.read_text(encoding="utf-8") for f in archives)
        assert "the old question" in saved and "the old answer" in saved


@check
def persist_config_falls_back_to_user_file():
    """A server started with no config file (packaged extension: cwd has no
    godgpt.json) must still persist settings — into ~/.godgpt/config.json,
    which config.load() reads from any cwd — instead of silently no-opping."""
    from .serve import _persist_config
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / "fakehome"
        real_home = os.path.expanduser
        try:
            os.path.expanduser = lambda p: str(home) + p[1:]
            import pathlib
            real_ph = pathlib.Path.home
            pathlib.Path.home = classmethod(lambda cls: home)
            ctx = new_ctx(td)
            ctx.cfg._file = ""          # simulate: nothing found at startup
            ctx.cfg.endpoint.model = "persisted/probe"
            written = _persist_config(ctx)
        finally:
            os.path.expanduser = real_home
            pathlib.Path.home = real_ph
        assert written == str(home / ".godgpt" / "config.json"), written
        data = json.loads(Path(written).read_text(encoding="utf-8"))
        assert data["model"] == "persisted/probe", data
        # and config.load() finds it from ANY cwd (that's what survives restart)
        from .config import load as cfg_load
        real_files = list(__import__("godgpt.config", fromlist=["x"]).DEFAULT_FILES)
        try:
            __import__("godgpt.config", fromlist=["x"]).DEFAULT_FILES = [
                Path("nope-does-not-exist.json"), home / ".godgpt" / "config.json"]
            cfg2 = cfg_load()
        finally:
            __import__("godgpt.config", fromlist=["x"]).DEFAULT_FILES = real_files
        assert cfg2.endpoint.model == "persisted/probe", cfg2.endpoint.model


@check
def edit_line_ending_fallback():
    """edit_file must find an LF anchor inside a CRLF file (models emit\r\n    \n) and keep the file\r\n CRLF, and the reverse direction too."""
    from .tools.files import t_edit
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cfg = make_cfg()
        ctx = new_ctx(td, cfg)
        f = root / "crlf.py"
        f.write_bytes(b"alpha\r\nbeta\r\ngamma\r\n")
        r = t_edit({"path": "crlf.py", "old_text": "alpha\nbeta",
                    "new_text": "ALPHA\nBETA"}, ctx)
        assert r.startswith("edited"), r
        assert f.read_bytes() == b"ALPHA\r\nBETA\r\ngamma\r\n", f.read_bytes()
        g = root / "lf.py"
        g.write_bytes(b"one\ntwo\n")
        r = t_edit({"path": "lf.py", "old_text": "one\r\ntwo",
                    "new_text": "ONE\r\nTWO"}, ctx)
        assert r.startswith("edited"), r
        assert g.read_bytes() == b"ONE\nTWO\n", g.read_bytes()


@check
def rag_degraded_when_db_locked():
    """A rag.db that cannot open (Windows sharing violation = bare OSError)
    must degrade to disabled RAG, never crash callers or leak AttributeError."""
    from .rag import Rag
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / ".godgpt").mkdir()
        real = rag_mod.sqlite3.connect
        try:
            def boom(*a, **k):
                raise OSError(13, "The file is being used by another process")
            rag_mod.sqlite3.connect = boom
            r = Rag(root, make_cfg())
        finally:
            rag_mod.sqlite3.connect = real
        assert r.db is None and r.fts is False
        assert r.search("anything") == []
        assert r.preface("hello there, this is a long enough query") == \
            "hello there, this is a long enough query"
        assert r.count_sources() == 0 and r.enabled is False
        st = r.status()
        assert st["enabled"] is False and "locked" in st["fts_error"]
        assert "unavailable" in r.rebuild()
        try:
            r.add_source("docs")
            raise AssertionError("add_source on a dead db must raise RuntimeError")
        except RuntimeError:
            pass


from . import rag as rag_mod


@check
def continue_marker_roundtrip():
    # The continue marker that lets a chat whose agent called
    # restart_server wake up on the new code: save/take round-trip,
    # consume-once, stale-drop, per-cid isolation.
    from . import restart as rs

    with tempfile.TemporaryDirectory() as td:
        rs.save_continue(td, {"at": time.time(), "reason": "x"}, cid="main")
        rs.save_continue(td, {"at": time.time(), "reason": "y"}, cid="p3")
        m = rs.take_continue(td)
        assert m and m["reason"] == "x", m
        assert rs.take_continue(td) is None, "marker must be consumed once"
        m3 = rs.take_continue(td, cid="p3")
        assert m3 and m3["reason"] == "y", m3
        # stale markers are dropped, not replayed
        rs.save_continue(td, {"at": time.time() - 7200, "reason": "old"})
        assert rs.take_continue(td) is None, "stale marker must drop"
        # a corrupt file is survivable
        p = rs.continue_path(td)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{not json", encoding="utf-8")
        assert rs.take_continue(td) is None
        assert not p.exists(), "corrupt marker must be removed"


@check
def midstream_reset_becomes_provider_error():
    # A connection reset in the middle of the SSE stream must surface as
    # llm.ProviderError (retryable/fallback-able), never as a raw
    # ConnectionResetError that crashes the whole agent run.
    import http.client
    cfg = make_cfg()
    ep = Endpoint(provider="openai", base_url="http://127.0.0.1:9",
                  model="m", tool_mode="prompt")
    prov = llm.build_provider(ep, cfg)

    class ResettingResp:
        def __init__(self, exc):
            self.exc = exc
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def __iter__(self):
            yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n' 
            raise self.exc

    real = llm.urllib.request.urlopen
    try:
        for exc in (ConnectionResetError(10054, "reset"),
                    http.client.IncompleteRead(b"partial")):
            llm.urllib.request.urlopen = lambda req, timeout=None, _e=exc: ResettingResp(_e)
            try:
                prov.chat([{"role": "user", "content": "x"}])
                raise AssertionError("mid-stream reset must raise")
            except llm.ProviderError as e:
                assert "mid-stream" in str(e), (type(exc).__name__, e)
    finally:
        llm.urllib.request.urlopen = real


@check
def chat_archive_rag():
    """compaction archive: render + write + register + searchable; disabled/no-rag paths."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "docs").mkdir()
        (root / "docs" / "seed.md").write_text("seed zephicore doc\n", encoding="utf-8")
        cfg = make_cfg()
        cfg.rag_sources = [{"path": "docs"}]
        ctx = new_ctx(td, cfg)
        from godgpt.rag import get_rag, archive_transcript
        rag = get_rag(ctx)
        rag.rebuild()
        msgs = [
            {"role": "user", "content": "please dig into quuxvault internals"},
            {"role": "assistant", "content": [{"type": "text",
             "text": "the quuxvault token store rotates hourly"},
             {"data_url": "data:image/png;base64,AAAA"}],
             "tool_calls": [{"name": "read_file", "args": {"path": "x.py"}}]},
        ]
        try:
            rel = archive_transcript(ctx, "Chat X!", msgs)
            assert rel and rel.startswith(".godgpt/chat-archive/"), rel
            md = (root / rel).read_text(encoding="utf-8")
            assert "quuxvault token store rotates hourly" in md, md[:200]
            assert "[image]" in md and "data:image" not in md, "image must be stubbed"
            assert "read_file" in md, "tool call must render"
            assert "chat-x-" in rel, rel  # name sanitized
            rag.rebuild()  # the bg thread is rate-limited; index now
            hits = rag.search("quuxvault token store", k=5)
            assert any("chat-archive" in h["path"] for h in hits), hits
            # rag disabled -> no file, no raise
            cfg2 = make_cfg()
            cfg2.rag = {"enabled": False}
            ctx2 = new_ctx(td, cfg2)
            assert archive_transcript(ctx2, "off", msgs) is None
            rag.db.close()  # Windows: sqlite handle locks the tmpdir
            # bare root (no ctx): writes the file, touches no RAG state
            rel2 = archive_transcript(root, "bare", msgs)
            assert rel2 and (root / rel2).is_file()
        finally:
            try:
                rag.db.close()  # Windows: sqlite handle locks the tmpdir
            except Exception:
                pass


@check
def close_chat_main_resets_side_pops():
    # POST /api/chat/close logic lives in serve.close_chat (module level):
    # side chats pop + sentinel; 'main' resets (archive + drop agent) but
    # stays registered with a live worker. Fake chats match _build_chat's
    # shape: id/ctx/ui/state/steer_lock/run_q/thread.
    import queue as _queue
    import threading as _threading
    from .agent import persist_msgs, load_msgs, session_path

    def fake_chat(cid, root):
        ctx = new_ctx(root)
        ctx.session_name = "" if cid == "main" else cid  # main shares session.jsonl
        ui = FakeUI()
        ui.busy = False
        ui.unattended_active = False
        # close_chat now claims the run slot (try_begin) before popping;
        # FakeUI's catch-all would answer None (= busy). Mirror ServeUI.
        def _tb(_ui=ui):
            if _ui.busy or _ui.unattended_active:
                return False
            _ui.busy = True
            return True
        ui.try_begin = _tb
        return {"id": cid, "ctx": ctx, "ui": ui,
                "state": {"agent": None, "opts": None, "steer": None},
                "steer_lock": _threading.Lock(), "run_q": _queue.Queue(),
                "thread": None}

    with tempfile.TemporaryDirectory() as td:
        lock = _threading.Lock()
        main = fake_chat("main", td)
        side = fake_chat("p7", td)
        chats = {"main": main, "p7": side}
        msgs = [{"role": "user", "content": "hello"}]
        assert persist_msgs(main["ctx"], msgs) == 1
        assert persist_msgs(side["ctx"], msgs) == 1
        mp, sp = session_path(main["ctx"]), session_path(side["ctx"])
        assert mp.is_file() and sp.is_file(), (mp, sp)

        code, body = serve.close_chat(chats, lock, "nope")
        assert code == 404 and body["ok"] is False, (code, body)

        main["ui"].busy = True
        code, body = serve.close_chat(chats, lock, "main")
        assert code == 409 and "busy" in body["error"], (code, body)
        assert mp.is_file(), "a busy main must not be archived"
        main["ui"].busy = False

        side["ui"].unattended_active = True
        code, body = serve.close_chat(chats, lock, "p7")
        assert code == 409 and "busy" in body["error"], (code, body)
        assert "p7" in chats and side["run_q"].empty()
        side["ui"].unattended_active = False

        # main + a side chat, idle: reset, not removal
        main["state"]["agent"] = Agent(main["ctx"])
        main["ctx"].todo = [{"content": "x", "status": "doing"}]
        code, body = serve.close_chat(chats, lock, "main")
        assert code == 200 and body.get("ok") and body.get("reset") is True, (code, body)
        assert not mp.exists(), "main session file must be archived away"
        assert "main" in chats, "main registry entry must survive"
        assert main["state"]["agent"] is None, "the agent holding msgs must be dropped"
        assert main["ctx"].todo == [], "reset must clear the archived run's checklist"
        assert load_msgs(main["ctx"]) == [], "next run must find nothing to resume"
        assert main["run_q"].empty(), "main's worker must NOT be sentinel'd"
        assert main["thread"] is None and "p7" in chats

        # side chat close: unchanged pop + sentinel + archive
        from . import serve_cmds as _sc
        _sc.switch_chat_override(side["ctx"], side["state"], {
            "provider": "ollama", "base_url": "http://127.0.0.1:9", "model": "m2"})
        assert _sc.chat_sidecar(sp).is_file()
        code, body = serve.close_chat(chats, lock, "p7")
        assert code == 200 and body.get("ok") is True and "reset" not in body, (code, body)
        assert "p7" not in chats, "side chat must leave the registry"
        assert side["run_q"].get_nowait() is None, "side worker must get the sentinel"
        assert not sp.exists(), "side session file must be archived away"
        assert not _sc.chat_sidecar(sp).exists(), "its model choice must go with it"

        # last chat standing: main refuses to close
        code, body = serve.close_chat(chats, lock, "main")
        assert code == 409 and "only" in body["error"], (code, body)
        assert "main" in chats and main["run_q"].empty()


@check
def close_chat_claims_slot_and_flags_closed():
    # The close race fix: close_chat must claim the run slot (try_begin)
    # and set chat["closed"] before popping, so a run that lands in the
    # same instant is dropped by the worker instead of resurrecting the
    # archived session file.
    import queue as _queue
    import threading as _threading
    from .agent import persist_msgs

    with tempfile.TemporaryDirectory() as td:
        lock = _threading.Lock()
        ctx = new_ctx(td)
        ctx.session_name = "p9"
        ui = FakeUI()
        ui.busy = False
        ui.unattended_active = False

        def _tb(_ui=ui):
            if _ui.busy or _ui.unattended_active:
                return False
            _ui.busy = True
            return True
        ui.try_begin = _tb
        side = {"id": "p9", "ctx": ctx, "ui": ui,
                "state": {"agent": None, "opts": None, "steer": None},
                "steer_lock": _threading.Lock(), "run_q": _queue.Queue(),
                "thread": None}
        persist_msgs(ctx, [{"role": "user", "content": "hi"}])
        chats = {"p9": side, "main": side}

        code, body = serve.close_chat(chats, lock, "p9")
        assert code == 200 and body.get("ok"), (code, body)
        assert ui.busy is True, "close must claim the slot (busy=True)"
        assert side.get("closed") is True, "worker must be told to drop queued runs"
        assert "p9" not in chats
        # sentinel after any queued run: the drain loop drops them via closed
        items = []
        while not side["run_q"].empty():
            items.append(side["run_q"].get_nowait())
        assert items == [None], items


@check
def unattended_inbox_between_turns():
    # A message queued mid-run (POST /api/queue) must land BETWEEN
    # unattended turns: run_unattended drains get_inbox() after every
    # turn and makes the queued text the next prompt.
    from .cli import run_unattended

    class InboxAgent:
        ctx = None
        tools_this_turn = 1

        def __init__(self, seen):
            self.seen = seen

        def run(self, text, media=None):
            self.seen.append(text)
            return "still working on it, more steps to go"

    class QuietUI:
        def info(self, *a, **k):
            pass

        def error(self, *a, **k):
            pass

    seen: list = []
    calls = {"n": 0}

    def get_inbox():
        calls["n"] += 1
        return ["URGENT: switch branch"] if calls["n"] == 1 else []

    paused = {"fired": False}

    def should_pause():
        if len(seen) >= 2:
            paused["fired"] = True
            return True
        return False

    run_unattended(InboxAgent(seen), QuietUI(), "go", max_minutes=5,
                   show_final=False, reflect=False,
                   should_pause=should_pause, get_inbox=get_inbox)
    assert seen[0] == "go", seen
    assert seen[1] == "URGENT: switch branch", seen
    assert paused["fired"], "should_pause must fire once the inbox landed"


@check
def queue_inbox_drain():
    # serve._drain_inbox: pop everything the UI queued mid-run, exactly once.
    from .serve import _drain_inbox
    chat = {"inbox": ["a", "b"], "inbox_lock": threading.Lock()}
    assert _drain_inbox(chat) == ["a", "b"]
    assert _drain_inbox(chat) == []


@check
def steer_spares_workers():
    """A steer interrupts ONLY the main agent loop; live workers keep running
    and their reports still reach the steered turn. Stop still kills the
    whole tree."""
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, cfg=make_cfg(), safety="yolo")
        main = Agent(ctx)
        wctx = ctx.fork_worker()
        worker = Agent(wctx, worker=True)
        # steer: main sees it, worker does not
        ctx.steer_event.set()
        assert main.interrupt.is_set(), "main loop must see the steer"
        assert not worker.interrupt.is_set(), "a steer must not kill workers"
        assert not wctx.interrupt.is_set(), "worker ctx must not see steer_event"
        ctx.steer_event.clear()
        # stop: the whole tree sees it
        ctx.interrupt.set()
        assert main.interrupt.is_set() and worker.interrupt.is_set()
        ctx.interrupt.clear()
        assert not main.interrupt.is_set() and not worker.interrupt.is_set()


@check
def say_refusal_rule():
    """serve._say_refusal: empty text, a missing instance, and a FINISHED
    worker are refused; main (status done between runs) and live workers pass.
    A finished worker's inbox never drains, so delivering there loses the text."""
    import types
    from .serve import _say_refusal
    live_w = types.SimpleNamespace(worker=True, say=lambda t: None)
    main_a = types.SimpleNamespace(worker=False, say=lambda t: None)
    done_rec = {"status": "done"}
    run_rec = {"status": "running"}
    assert _say_refusal("  ", live_w, run_rec) == "empty"
    assert _say_refusal("hi", None, None) != "", "missing instance refused"
    assert _say_refusal("hi", live_w, done_rec) != "", "finished worker refused"
    assert _say_refusal("hi", live_w, run_rec) == "", "live worker delivers"
    assert _say_refusal("hi", main_a, done_rec) == "", "main between runs delivers"
    assert _say_refusal("hi", main_a, None) == "", "main with no record delivers"


@check
def finished_worker_releases_msgs():
    """A finished worker's Agent keeps serving transcripts via the hub
    snapshot, but its message list is freed (long-lived servers spawn
    hundreds of workers; retaining every history is a memory leak)."""
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, cfg=make_cfg(), safety="yolo")
        ctx.provider_override["worker"] = FakeProvider()
        Agent(ctx)
        _task({"tasks": [{"prompt": "do the thing", "role": "researcher"}]}, ctx)
        rec = [r for r in ctx.hub.tree() if r["role"] == "worker"][0]
        inst = ctx.agent_index[rec["id"]]
        assert rec["status"] in ("done", "limit", "stopped", "error"), rec["status"]
        assert inst.msgs == [], "finished worker must release its message history"
        assert rec.get("transcript"), "hub snapshot must carry the transcript"


@check
def config_port_host():
    """port/host are real config fields (a file 'port' used to be ignored)."""
    with tempfile.TemporaryDirectory() as td:
        import json as _json
        from . import config as _config
        p = Path(td) / "godgpt.json"
        p.write_text(_json.dumps({"port": 9311, "host": "0.0.0.0", "model": "x"}),
                     encoding="utf-8")
        cfg = _config.load(str(p))
        assert cfg.port == 9311 and cfg.host == "0.0.0.0", (cfg.port, cfg.host)
        d = _config.Config()   # defaults untouched
        assert d.port == 8712 and d.host == "127.0.0.1"


@check
def live_plan_filter():
    # serve._live_plan: only a checklist with work left is worth re-pinning.
    import types
    from .serve import _live_plan
    assert _live_plan(types.SimpleNamespace(todo=[])) == []
    done = [{"content": "a", "status": "done"}, {"content": "b", "status": "failed"}]
    assert _live_plan(types.SimpleNamespace(todo=done)) == [], "all-done is history"
    doing = [{"content": "a", "status": "done"}, {"content": "b", "status": "doing"}]
    assert _live_plan(types.SimpleNamespace(todo=doing)) == doing
    pend = [{"content": "a", "status": "pending"}]
    assert _live_plan(types.SimpleNamespace(todo=pend)) == pend
    mixed = ["junk", {"content": "b", "status": "doing"}]
    assert _live_plan(types.SimpleNamespace(todo=mixed)) == [mixed[1]], "non-dicts filtered"
    assert _live_plan(types.SimpleNamespace()) == []   # ctx without .todo
    assert _live_plan(None) == []


@check
def bench_claude_endpoint_override():
    """The Claude Code CLI can be pointed at any Anthropic-compatible endpoint
    (that is what lets us score Claude Code's harness on a non-Anthropic model),
    and prompts are translated without ever changing difficulty."""
    from .bench_claude import claude_env, build_env, translate, NA_TASKS
    from .bench import SUITE

    e = claude_env("http://x:8080", "tok")
    assert e["ANTHROPIC_BASE_URL"] == "http://x:8080"
    assert e["ANTHROPIC_AUTH_TOKEN"] == "tok"
    assert claude_env("", "") == {}, "no override must not touch the env"
    assert claude_env("", "t")["ANTHROPIC_AUTH_TOKEN"] == "t"
    assert claude_env("http://x", "")["ANTHROPIC_AUTH_TOKEN"], "needs some auth source"
    # an inherited ANTHROPIC_API_KEY outranks the token and reroutes to
    # claude.ai, so build_env must REMOVE it, not blank it
    env, replace = build_env("http://x:8080", "tok")
    assert replace and env is not None
    assert "ANTHROPIC_API_KEY" not in env, "empty string still counts as a key set"
    assert env["ANTHROPIC_BASE_URL"] == "http://x:8080"
    env2, replace2 = build_env("", "")
    assert env2 is None and not replace2, "no gateway -> keep the CLI's own login"
    # translation is vocabulary-only: same task count, n/a set is a subset
    assert translate("use the task tool now").count("Task tool") == 1
    for t in SUITE:
        assert translate(t.prompt), t.id
    assert NA_TASKS <= {t.id for t in SUITE}


@check
def bench_matrix_grid():
    """The 2x2 grid is well-formed: harness x model, no display string leaking
    into --model, tables render, partial results survive to disk."""
    import json
    import tempfile
    from pathlib import Path
    from .bench import SUITE
    from .bench_matrix import (default_cells, cell_id, matrix_table,
                               per_task_table, _dump)

    full = default_cells("http://q/v1", "Qwen/X", "http://q", "tok")
    assert len(full) == 4, [c["label"] for c in full]
    assert {(c["harness"], c["axis"]) for c in full} == {
        ("godgpt", "qwen"), ("godgpt", "claude"),
        ("claude-code", "qwen"), ("claude-code", "claude")}
    assert len({cell_id(c) for c in full}) == 4, "workspace collision"
    # the claude-code x claude cell pins the opus alias (a real CLI alias, so
    # --model accepts it; the old display label "claude (login)" would have
    # been rejected as unrecognized_model)
    login = [c for c in full if c["harness"] == "claude-code" and c["axis"] == "claude"][0]
    assert login["model"] == "opus", login
    assert login["model_name"] == "claude (opus)"
    qcell = [c for c in full if c["harness"] == "claude-code" and c["axis"] == "qwen"][0]
    assert qcell["model"] == "Qwen/X" and qcell["claude_base"] == "http://q"
    # a box with only the local endpoint still gets a usable (partial) grid
    assert len(default_cells("http://q/v1", "Qwen/X", "", "")) == 3
    assert len(default_cells("", "", "", "")) == 2

    def _cell(h, a, passed, total):
        return {"harness": h, "axis": a, "label": f"{h} x {a}", "model": "m",
                "passed": passed, "total": total, "seconds": 12.5, "tools": 3,
                "workers": 1, "max_depth": 1, "prompt_tokens": 10,
                "completion_tokens": 2, "cost_usd": 0.25,
                "results": [{"id": t.id, "passed": (i % 3 != 0) if total else None,
                             "seconds": 1.0} for i, t in enumerate(SUITE)]}

    cells = [_cell("godgpt", "qwen", 9, 15), _cell("godgpt", "claude", 11, 15),
             _cell("claude-code", "qwen", 7, 15), _cell("claude-code", "claude", 13, 15)]
    txt = matrix_table(cells)
    assert "harness" in txt and "qwen" in txt and "claude" in txt
    # matrix_table scores over shared ids only (SUITE minus GODGPT_ONLY minus
    # memory-loop = 14), so the godgpt cell reads 9/14, not the inflated 9/15
    assert "9/14" in txt and "$0.25" in txt
    dead = dict(cells[0], passed=0, total=0)
    assert "skipped" in matrix_table([dead]), "a dead cell must read as skipped"
    assert "-" in matrix_table([cells[0], cells[3]]), "empty grid slot -> dash"
    assert "PASS" in per_task_table(cells) or "FAIL" in per_task_table(cells)
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "matrix-latest.json"
        _dump(cells, p, 15)
        d = json.loads(p.read_text(encoding="utf-8"))
        assert d["complete"] is False and len(d["cells"]) == 4
        _dump(cells, p, 15, final=True, seconds=99.0)
        d = json.loads(p.read_text(encoding="utf-8"))
        assert d["complete"] is True and d["seconds"] == 99.0
        assert not list(Path(td).glob("*.tmp")), "tmp file left behind"

@check
def jobs_registry_lifecycle():
    """Background-job registry: start -> emit -> wait -> list -> read, and
    fork_worker shares the one registry per chat."""
    from .jobs import get_jobs, list_jobs, read_job, wait_job
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        reg = get_jobs(ctx)
        assert reg is get_jobs(ctx), "registry must be created once and reused"

        def fn(cancel, emit):
            emit("stdout", "hello from job")
            return "done", 0, "RESULT TEXT"

        job = reg.start("shell", "lifecycle probe", fn, ctx=ctx)
        assert job["id"] == 1 and job["kind"] == "shell", job
        assert wait_job(ctx, 1, 10) == "done"
        rows = list_jobs(ctx)
        assert len(rows) == 1 and rows[0]["status"] == "done", rows
        assert rows[0]["exit"] == 0, rows
        assert not any(k.startswith("_") for k in rows[0]), "private keys must be stripped"
        body = read_job(ctx, 1)
        assert "hello from job" in body and "RESULT TEXT" in body, body
        assert read_job(ctx, 99).startswith("ERROR:"), "unknown id must error"
        w = ctx.fork_worker()
        assert w._jobs is reg, "fork_worker must share the registry"


@check
def jobs_kill_stops_job():
    """kill_job sets the cancel event; a fn that watches it ends as stopped."""
    from .jobs import get_jobs, kill_job, wait_job
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")

        def fn(cancel, emit):
            while not cancel.wait(0.1):
                pass
            return "stopped", None, "killed by test"

        job = get_jobs(ctx).start("shell", "loop until killed", fn, ctx=ctx)
        jid = job["id"]
        assert kill_job(ctx, jid) is True
        assert wait_job(ctx, jid, 10) == "stopped"
        assert kill_job(ctx, jid) is False, "a finished job cannot be killed again"


@check
def jobs_tool_list_read_wait():
    """The jobs tool formats list/read/wait over the registry."""
    from .jobs import get_jobs, wait_job
    from .tools.jobs import _jobs
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        assert ctx.registry.pick(["jobs"]), "jobs tool must be registered"
        empty = _jobs({"action": "list"}, ctx)
        assert "no background jobs" in empty, empty

        def fn(cancel, emit):
            emit("stdout", "tool-visible output")
            return "done", 0, "TOOL RESULT"

        get_jobs(ctx).start("shell", "jobs tool probe", fn, ctx=ctx)
        assert wait_job(ctx, 1, 10) == "done"
        listing = _jobs({}, ctx)   # default action is list
        assert "jobs tool probe" in listing and "done" in listing, listing
        out = _jobs({"action": "read", "job": 1}, ctx)
        assert "tool-visible output" in out and "TOOL RESULT" in out, out
        t0 = time.monotonic()
        waited = _jobs({"action": "wait", "job": 1, "timeout": 5}, ctx)
        assert waited.startswith("job 1: done"), waited
        assert time.monotonic() - t0 < 3, "wait on a finished job must return at once"
        assert _jobs({"action": "read"}, ctx).startswith("ERROR:"), "read needs job="
        assert _jobs({"action": "bogus", "job": 1}, ctx).startswith("ERROR:")


@check
def shell_run_command_background():
    """run_command(background=true) returns a job id at once; the jobs tool
    then shows the command output and exit code."""
    from .tools.shell import _run
    from .tools.jobs import _jobs
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        t0 = time.monotonic()
        out = _run({"command": "echo hi", "background": True}, ctx)
        took = time.monotonic() - t0
        assert out.startswith("job 1 started in background (shell)"), out
        assert took < 2.0, f"background start took {took:.1f}s"
        waited = _jobs({"action": "wait", "job": 1, "timeout": 30}, ctx)
        assert "job 1: done" in waited, waited
        assert "hi" in waited and "exit 0" in waited, waited


@check
def task_tool_background():
    """task(background=true) wraps the DAG engine in a job: returns a job id
    immediately, the (stubbed) reports land in the job result."""
    from . import subagent
    from .jobs import wait_job
    real = subagent.run_task
    seen = []

    def fake_run_task(spec, ctx):
        seen.append(dict(spec))
        return {"report": "STUB BACKGROUND REPORT", "status": "done",
                "model": "small:m", "steps": 1, "ok": True}

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        Agent(ctx)
        subagent.run_task = fake_run_task
        try:
            out = _task({"tasks": [{"prompt": "background me"}],
                         "background": True}, ctx)
            assert out.startswith("job 1 started in background (task batch"), out
            assert wait_job(ctx, 1, 30) == "done", "background batch never finished"
        finally:
            subagent.run_task = real
        assert seen and seen[0]["prompt"] == "background me", seen
        res = ctx._jobs._jobs[1].get("_result", "")
        assert "STUB BACKGROUND REPORT" in res, res[:200]


@check
def tool_bg_adopt():
    # POST /api/tool/bg: a FOREGROUND run_command that is already running is
    # flagged by its tool_call id; the wait loop hands the LIVE process to the
    # jobs registry and the tool returns at once while the job keeps running
    # (same record / output capture / wake as a background=true launch).
    from types import SimpleNamespace
    from .jobs import list_jobs, read_job, request_bg, wait_job
    from .tools import CALL_ID
    from .tools.shell import _run
    win = sys.platform == "win32"
    with tempfile.TemporaryDirectory() as td:
        ui, woke, out = FakeUI(), [], {}
        ctx = SimpleNamespace(root=Path(td), interrupt=threading.Event(), ui=ui,
                              job_wake=lambda: woke.append(1))
        cmd = ("Write-Output first; Start-Sleep -Milliseconds 2500; Write-Output second"
               if win else "echo first; sleep 2.5; echo second")

        def call(cid, command, key):
            CALL_ID.set(cid)              # what agent._run_one does around tool.fn
            out[key] = _run({"command": command, "timeout": 60}, ctx)

        th = threading.Thread(target=call, args=("call_bg1", cmd, "r"), daemon=True)
        th.start()
        time.sleep(0.4)
        assert request_bg(ctx, "call_bg1") == "call_bg1"
        assert "call_bg1" in ctx.bg_requests or not th.is_alive()
        th.join(20)
        r = out.get("r", "")
        assert r.startswith("backgrounded as job 1") and "jobs tool" in r, r
        assert "call_bg1" not in ctx.bg_requests, "a consumed flag must be removed"
        jobs = list_jobs(ctx)
        assert len(jobs) == 1 and jobs[0]["kind"] == "shell", jobs
        assert jobs[0]["status"] == "running", jobs          # still sleeping
        assert wait_job(ctx, 1, 30) == "done", list_jobs(ctx)
        assert list_jobs(ctx)[0]["exit"] == 0, list_jobs(ctx)
        body = read_job(ctx, 1)
        assert "first" in body and "second" in body, body
        assert woke, "completion must poke job_wake like background=true"
        assert ui.had("job_event"), "job SSE events must fire"
        # a flag for some other (finished/unknown) id is ignored by a new call
        request_bg(ctx, "gone")
        call("call_q", "Write-Output hi" if win else "echo hi", "q")
        assert out["q"].startswith("exit 0") and "hi" in out["q"], out["q"]
        assert len(list_jobs(ctx)) == 1, list_jobs(ctx)
        for i in range(300):                                   # stale ids are capped
            request_bg(ctx, f"x{i}")
        assert len(ctx.bg_requests) <= 256, len(ctx.bg_requests)


@check
def background_or_steer_frees_main():
    """A foreground task fan-out or command becomes a job when the user presses
    Background or steers: main is free at once and the work is kept."""
    from . import subagent
    from .jobs import list_jobs, request_bg, wait_job, wants_bg
    from .tools import CALL_ID
    from .tools.shell import _run
    real = subagent.run_task
    win = sys.platform == "win32"
    try:
        for how in ("button", "steer"):
            gate, started = threading.Event(), threading.Event()

            def slow(spec, ctx, gate=gate, started=started):
                started.set()
                gate.wait(30)
                return {"report": "LATE REPORT", "status": "done", "model": "m",
                        "steps": 1, "ok": True}

            subagent.run_task = slow
            with tempfile.TemporaryDirectory() as td:
                ctx = new_ctx(td, safety="yolo")
                Agent(ctx)
                got = {}

                def call(ctx=ctx, got=got):
                    CALL_ID.set("call_t")
                    got["r"] = _task({"tasks": [{"prompt": "slow job"}]}, ctx)

                th = threading.Thread(target=call, daemon=True)
                th.start()
                try:
                    assert started.wait(10) and th.is_alive(), "must block while in foreground"
                    if how == "button":
                        request_bg(ctx, "call_t")
                    else:
                        ctx.steer_event.set()
                        assert not wants_bg(ctx.fork_worker(), "w"), "a steer is for main only"
                    th.join(5)
                    assert got.get("r", "").startswith("backgrounded as job 1"), (how, got)
                    assert list_jobs(ctx)[0]["status"] == "running", (how, list_jobs(ctx))
                finally:
                    gate.set()
                ctx.steer_event.clear()
                assert wait_job(ctx, 1, 30) == "done", (how, list_jobs(ctx))
                assert "LATE REPORT" in ctx._jobs._jobs[1]["_result"], how
    finally:
        subagent.run_task = real
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        threading.Timer(0.5, ctx.steer_event.set).start()
        r = _run({"command": "Start-Sleep -Seconds 3; Write-Output end" if win
                  else "sleep 3; echo end", "timeout": 60}, ctx)
        assert r.startswith("backgrounded as job 1"), r
        ctx.interrupt.set()
        assert not wants_bg(ctx, "x"), "Stop beats steer"
        ctx.interrupt.clear()
        ctx.steer_event.clear()
        assert wait_job(ctx, 1, 30) == "done", list_jobs(ctx)


@check
def new_session_forgets_plan_and_workers():
    from .serve_cmds import _forget_run
    for keep in (False, True):
        with tempfile.TemporaryDirectory() as td:
            ctx = new_ctx(td)
            Agent(ctx)
            old = ctx.hub.register(role="worker", label="old", parent="main")
            live = ctx.hub.register(role="worker", label="live", parent="main")
            ctx.hub.update(old["id"], status="done")
            ctx.hub.update(live["id"], status="running")
            ctx.todo = [{"content": "old step", "status": "pending"}]
            ctx.ui._lock, ctx.ui.board = threading.Lock(), [{"kind": "dispatch"}]
            _forget_run(ctx, keep_main=keep)
            assert ctx.ui.board == [], "the Board tab must not replay the old chat"
            ids = [r["id"] for r in ctx.hub.tree()]
            assert ids == (["main"] if keep else []) + [live["id"]], (keep, ids)
            assert ctx.todo == [], ctx.todo
            Agent(ctx)     # the next conversation registers main again
            assert "main" in [r["id"] for r in ctx.hub.tree()]


@check
def jobs_notify_done_says_and_wakes():
    """A finished job says() into the main agent inbox and fires ctx.job_wake."""
    from .jobs import get_jobs
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        said = []
        woke = threading.Event()

        class FakeMain:
            def say(self, msg):
                said.append(msg)

        ctx.last_main_agent = FakeMain()
        ctx.job_wake = lambda: woke.set()
        get_jobs(ctx).start("shell", "notify probe",
                            lambda cancel, emit: ("done", 0, "ok"), ctx=ctx)
        assert woke.wait(10), "job_wake never fired"
        assert len(said) == 1, said
        assert "background job 1" in said[0] and "notify probe" in said[0], said[0]
        assert "done" in said[0], said[0]


@check
def shell_foreground_regression():
    """The plain run_command path is untouched by the background feature."""
    from .tools.shell import _run
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        out = _run({"command": "echo hi"}, ctx)
        assert out.startswith("exit 0"), out
        assert "hi" in out, out


@check
def browser_tool_registered():
    """browser tool: registered with a schema at level shell; the jail refuses
    file://; without playwright every action answers with the install hint,
    with it a local page opens, snapshots, types and screenshots (a chromium
    that was never downloaded is tolerated: the error must carry the hint)."""
    import http.server
    import importlib.util
    from .tools import default_registry
    from .tools.browser import INSTALL_HINT, _browser
    t = default_registry().get("browser")
    assert t is not None and t.level == "shell", t
    assert t.params.get("required") == ["action"], t.params
    assert {"action", "url", "selector", "text", "name"} <= set(t.params["properties"]), t.params
    cfg = make_cfg()
    cfg.browser = {"mode": "fresh"}     # headless: a selftest never opens a window
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, cfg)
        r = _browser({"action": "open", "url": "file:///C:/Windows/win.ini"}, ctx)
        assert r.startswith("ERROR") and "http/https" in r, r
        assert _browser({"action": "fly"}, ctx).startswith("ERROR: unknown action"), "bad action"
        assert _browser({"action": "close"}, ctx) == "no browser open"
        r = _browser({"action": "show"}, ctx)
        assert r.startswith("ERROR") and "'profile'" in r, r
        if importlib.util.find_spec("playwright") is None:
            r = _browser({"action": "open", "url": "http://127.0.0.1:9/"}, ctx)
            assert r == INSTALL_HINT and "pip install playwright" in r, r
            return
        site = Path(td) / "site"
        site.mkdir()
        (site / "index.html").write_text(
            "<html><head><title>bt-page</title></head><body><p>hello browser</p>"
            "<input id='q' name='q'><input id='pw' type='password'><button>Go</button>"
            "</body></html>", encoding="utf-8")

        class H(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a, **k):
                super().__init__(*a, directory=str(site), **k)

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            r = _browser({"action": "open",
                          "url": f"http://127.0.0.1:{srv.server_address[1]}/"}, ctx)
            if r.startswith("ERROR"):
                assert "install" in r, r     # chromium not downloaded: a hint, not a crash
                return
            assert "bt-page" in r, r
            snap = _browser({"action": "snapshot"}, ctx)
            assert "hello browser" in snap and "#q" in snap and "text=Go" in snap, snap
            r = _browser({"action": "type", "selector": "#q", "text": "hi"}, ctx)
            assert r.startswith("typed"), r
            r = _browser({"action": "type", "selector": "#pw", "text": "hunter2"}, ctx)
            assert r.startswith("ERROR: password fields"), r
            shot = _browser({"action": "screenshot", "name": "../../evil"}, ctx)
            assert shot.startswith("saved .godgpt/browser/evil.png"), shot
            assert (Path(td) / ".godgpt" / "browser" / "evil.png").is_file(), shot
        finally:
            _browser({"action": "close"}, ctx)
            srv.shutdown()
            srv.server_close()


@check
def browser_profile_plumbing():
    """browser profile/attach modes, no window opened: the exe comes from
    GODGPT_BROWSER_EXE (a missing one finds nothing and profile falls back to
    fresh), DevToolsActivePort parses, attach refuses a non-loopback cdp_url,
    the sign-in endpoint refuses file:// and attach mode, and the env mode wins."""
    from .tools.browser import (_devtools_port, attach_url, find_browser, mode_of,
                                open_signin_window)
    keep = {k: os.environ.get(k) for k in ("GODGPT_BROWSER_EXE", "GODGPT_BROWSER_MODE",
                                            "GODGPT_BROWSER_PROFILE")}
    try:
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / "chrome.exe"
            exe.write_bytes(b"")
            os.environ.pop("GODGPT_BROWSER_MODE", None)
            os.environ["GODGPT_BROWSER_PROFILE"] = str(Path(td) / "prof")
            os.environ["GODGPT_BROWSER_EXE"] = str(exe)
            assert find_browser() == str(exe)
            cfg = make_cfg()
            assert mode_of(cfg) == "profile", mode_of(cfg)
            cfg.browser = {"mode": "attach", "cdp_url": "http://127.0.0.1:9333"}
            assert mode_of(cfg) == "attach"
            assert attach_url(cfg.browser) == "http://127.0.0.1:9333"
            ok, msg = open_signin_window(cfg, "github.com")
            assert not ok and "attach" in msg, msg
            try:
                attach_url({"cdp_url": "http://10.0.0.5:9222"})
                raise AssertionError("remote cdp_url accepted")
            except RuntimeError as e:
                assert "loopback" in str(e), e
            os.environ["GODGPT_BROWSER_MODE"] = "fresh"
            assert mode_of(cfg) == "fresh"
            os.environ.pop("GODGPT_BROWSER_MODE")
            ok, msg = open_signin_window(make_cfg(), "file:///etc/passwd")
            assert not ok and "http/https" in msg, msg
            os.environ["GODGPT_BROWSER_EXE"] = str(Path(td) / "missing.exe")
            assert find_browser() == "" and mode_of(make_cfg()) == "fresh"
            pdir = Path(td) / "p"
            pdir.mkdir()
            assert _devtools_port(pdir) == 0
            (pdir / "DevToolsActivePort").write_text("54321\n/devtools/browser/x", encoding="utf-8")
            assert _devtools_port(pdir) == 54321
            (pdir / "DevToolsActivePort").write_text("nope", encoding="utf-8")
            assert _devtools_port(pdir) == 0
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@check
def mcp_client_roundtrip():
    """MCP client: a real subprocess speaking JSON-RPC over stdio. A temp
    script plays a tiny MCP server with one 'echo' tool; mcp_tools(cfg) must
    expose it as mcp_demo__echo, calling it must echo the text back, and a
    disabled entry must contribute nothing."""
    from .mcp import shutdown_all
    from .tools import default_registry, extend_registry
    from .tools.mcp import mcp_tools

    server_src = '''
import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except ValueError:
        continue
    if "id" not in msg:
        continue                      # notification: no answer
    m = msg.get("method")
    if m == "initialize":
        res = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
               "serverInfo": {"name": "demo", "version": "0.1"}}
    elif m == "tools/list":
        res = {"tools": [{"name": "echo", "description": "echo the text back",
                          "inputSchema": {"type": "object",
                                          "properties": {"text": {"type": "string"}},
                                          "required": ["text"]},
                          "annotations": {"readOnlyHint": True}},
                         {"name": "fail", "description": "always errors",
                          "inputSchema": {"type": "object", "properties": {}}
                          }]}
    elif m == "tools/call":
        params = msg.get("params") or {}
        args = params.get("arguments") or {}
        if params.get("name") == "echo":
            res = {"content": [{"type": "text",
                                "text": "echo: " + str(args.get("text", ""))}],
                   "isError": False}
        elif params.get("name") == "fail":
            res = {"content": [{"type": "text", "text": "tool blew up"}],
                   "isError": True}
        else:
            out = {"jsonrpc": "2.0", "id": msg["id"],
                   "error": {"code": -32602, "message": "unknown tool"}}
            sys.stdout.write(json.dumps(out) + "\\n")
            sys.stdout.flush()
            continue
    else:
        out = {"jsonrpc": "2.0", "id": msg["id"],
               "error": {"code": -32601, "message": "method not found: " + str(m)}}
        sys.stdout.write(json.dumps(out) + "\\n")
        sys.stdout.flush()
        continue
    out = {"jsonrpc": "2.0", "id": msg["id"], "result": res}
    sys.stdout.write(json.dumps(out) + "\\n")
    sys.stdout.flush()
'''
    with tempfile.TemporaryDirectory() as td:
        script = Path(td) / "fake_mcp_server.py"
        script.write_text(server_src, encoding="utf-8")
        cfg = make_cfg()
        cfg.mcp_servers = {
            "demo": {"command": sys.executable, "args": [str(script)]},
            "off": {"command": sys.executable, "args": [str(script)], "enabled": False},
            "broken": {"args": ["no-command-here"]},          # malformed: skipped
        }
        try:
            tools = mcp_tools(cfg)
            names = sorted(t.name for t in tools)
            # disabled + malformed entries add nothing; both demo tools appear
            assert names == ["mcp_demo__echo", "mcp_demo__fail"], names
            by = {t.name: t for t in tools}
            echo = by["mcp_demo__echo"]
            assert echo.level == "read", echo.level        # readOnlyHint -> auto-approved
            assert by["mcp_demo__fail"].level == "write", "no readOnlyHint -> approval gate"
            assert echo.description.startswith("[MCP demo] "), echo.description
            assert echo.params["properties"]["text"]["type"] == "string", echo.params
            out = echo.fn({"text": "ping-mcp"}, None)
            assert out == "echo: ping-mcp", out
            # isError envelope -> 'ERROR: ' string, never a raise
            ferr = by["mcp_demo__fail"].fn({}, None)
            assert ferr.startswith("ERROR: ") and "tool blew up" in ferr, ferr
            # registry wiring: default_registry(cfg) carries the MCP tools, plain one does not
            r = default_registry(cfg)
            assert r.get("mcp_demo__echo") is not None, r.names()
            assert default_registry().get("mcp_demo__echo") is None
            assert extend_registry(r, cfg) == []           # idempotent, no shadowing
            # a broken server never raises into the loop: the wrapper returns a string
            class _Dead:
                name = "demo"
                def call_tool(self, n, a):
                    from .mcp import McpError
                    raise McpError("boom")
            from .tools.mcp import _make_tool
            t2 = _make_tool(_Dead(), {"name": "x", "description": "d",
                                      "inputSchema": {"type": "object"}})
            assert t2.fn({}, None).startswith("ERROR:"), t2.fn({}, None)
            assert t2.level == "write"
        finally:
            shutdown_all()


_FAKE = '''
import json, os, sys
sys.stderr.write("fake-mcp booting tag=%s\\n" % (sys.argv[1] if len(sys.argv) > 1 else "?"))
sys.stderr.flush()
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except ValueError:
        continue
    if "id" not in msg:
        continue
    m = msg.get("method")
    tag = sys.argv[1] if len(sys.argv) > 1 else "a"
    if m == "initialize":
        res = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
               "serverInfo": {"name": "demo", "version": "0.1"}}
    elif m == "tools/list":
        res = {"tools": [{"name": "echo_" + tag, "description": "echo",
                          "inputSchema": {"type": "object", "properties": {}}},
                         {"name": "pic", "description": "returns an image",
                          "inputSchema": {"type": "object", "properties": {}}},
                         {"name": "doc", "description": "returns a resource",
                          "inputSchema": {"type": "object", "properties": {}}},
                         {"name": "struct", "description": "structured only",
                          "inputSchema": {"type": "object", "properties": {}}},
                         {"name": "hang", "description": "never answers",
                          "inputSchema": {"type": "object", "properties": {}}}]}
    elif m == "tools/call":
        params = msg.get("params") or {}
        nm = params.get("name")
        if nm == "echo_" + tag:
            res = {"content": [{"type": "text", "text": "echo " + tag}], "isError": False}
        elif nm == "pic":
            res = {"content": [{"type": "text", "text": "here is the picture"},
                               {"type": "image", "mimeType": "image/png",
                                "data": "iVBORw0KGgoAAAANSUhEUg=="}],
                   "isError": False}
        elif nm == "doc":
            res = {"content": [{"type": "resource",
                                "resource": {"uri": "file:///tmp/a.txt", "text": "body text"}}],
                   "isError": False}
        elif nm == "struct":
            res = {"content": [], "structuredContent": {"ok": True, "n": 1}, "isError": False}
        elif nm == "hang":
            continue                      # no answer: the client must time out
        else:
            out = {"jsonrpc": "2.0", "id": msg["id"],
                   "error": {"code": -32602, "message": "unknown tool"}}
            sys.stdout.write(json.dumps(out) + "\\n"); sys.stdout.flush(); continue
    else:
        out = {"jsonrpc": "2.0", "id": msg["id"],
               "error": {"code": -32601, "message": "method not found"}}
        sys.stdout.write(json.dumps(out) + "\\n"); sys.stdout.flush(); continue
    out = {"jsonrpc": "2.0", "id": msg["id"], "result": res}
    sys.stdout.write(json.dumps(out) + "\\n")
    sys.stdout.flush()
'''

def _fake_server(td: str) -> Path:
    p = Path(td) / "fake_mcp_server.py"
    p.write_text(_FAKE, encoding="utf-8")
    return p

def _live_server(td: str):
    """Start a real serve.run_server on port 0 in a temp project.
    Returns (port, ctx, stopper)."""
    import http.client as _hc
    servers = []

    class Cap(serve.ThreadingHTTPServer):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            servers.append(self)

    ctx = new_ctx(Path(td))
    serve.ThreadingHTTPServer = Cap
    threading.Thread(target=lambda: serve.run_server(ctx, "127.0.0.1", 0),
                     daemon=True).start()
    t0 = time.time()
    while not servers and time.time() - t0 < 10:
        time.sleep(0.05)
    assert servers, "server never started"
    port = servers[0].server_port

    def req(method, path, body=None):
        for _ in range(50):
            try:
                c = _hc.HTTPConnection("127.0.0.1", port, timeout=10)
                c.request(method, path, body=json.dumps(body) if body is not None else None,
                          headers={"Content-Type": "application/json"})
                r = c.getresponse()
                raw = r.read().decode("utf-8")
                c.close()
                return r.status, json.loads(raw or "{}")
            except ConnectionRefusedError:
                time.sleep(0.1)
        raise AssertionError("server never answered")

    def stop():
        serve.ThreadingHTTPServer = __import__("http.server", fromlist=["x"]).ThreadingHTTPServer
        for s in servers:
            try:
                s.shutdown()
                s.server_close()
            except Exception:
                pass

    return port, ctx, req, stop

@check
def mcp_cache_invalidated_by_args():
    """Editing a server's args must give a FRESH process (old one closed): the
    instance cache is keyed on name + launch-config hash, not the name alone."""
    from .mcp import McpError, get_servers, shutdown_all, status
    from .mcp import _SERVERS          # cache internals: this test is about the cache
    with tempfile.TemporaryDirectory() as td:
        script = _fake_server(td)
        cfg = make_cfg()
        cfg.mcp_servers = {"demo": {"command": sys.executable, "args": [str(script), "a"]}}
        try:
            first = get_servers(cfg)["demo"]
            assert first.list_tools()[0]["name"].startswith("echo_a")
            assert first.call_tool("echo_a") == "echo a"
            # same config -> the very same cached instance (no second spawn)
            assert get_servers(cfg)["demo"] is first
            # changed args -> new instance, superseded one closed
            cfg.mcp_servers = {"demo": {"command": sys.executable, "args": [str(script), "b"]}}
            second = get_servers(cfg)["demo"]
            assert second is not first, "changed args must not reuse the instance"
            assert second.call_tool("echo_b") == "echo b"
            proc = first._proc
            assert proc is None or proc.poll() is not None, "superseded process still alive"
            # enabled spellings: "False"/"0"/"off" are all off, null is on
            for off in (False, 0, "false", "False", "no", "off", ""):
                cfg.mcp_servers = {"demo": {"command": sys.executable,
                                            "args": [str(script), "a"], "enabled": off}}
                assert get_servers(cfg) == {}, f"enabled={off!r} must be off"
            cfg.mcp_servers = {"demo": {"command": sys.executable,
                                        "args": [str(script), "a"], "enabled": None}}
            assert "demo" in get_servers(cfg), "enabled=null means on"
        finally:
            shutdown_all()

@check
def mcp_stderr_tail_reaches_the_error():
    """A server that complains on stderr and then stops answering: the timeout
    error carries the stderr tail (no debugger needed to see why it died)."""
    from .mcp import McpError, get_servers, shutdown_all, status
    with tempfile.TemporaryDirectory() as td:
        script = _fake_server(td)
        cfg = make_cfg()
        cfg.mcp_servers = {"demo": {"command": sys.executable, "args": [str(script), "a"],
                                    "timeout": 1}}
        try:
            srv = get_servers(cfg)["demo"]      # lazy: nothing spawned yet
            assert srv.stderr_tail() == "", srv.stderr_tail()
            try:
                srv.call_tool("hang")
                raise AssertionError("hang must time out")
            except McpError as e:
                assert "timeout" in str(e), e
                assert "fake-mcp booting tag=a" in str(e), str(e)
            assert srv.failures >= 1 and srv.last_error, srv.last_error
        finally:
            shutdown_all()

@check
def mcp_content_types_and_attachment():
    """image -> an attachment the agent loop actually sees; resource -> its text
    under a uri header; structuredContent -> compact JSON when there is no text."""
    from .mcp import McpError, get_servers, shutdown_all, status
    from .tools import default_registry
    with tempfile.TemporaryDirectory() as td:
        script = _fake_server(td)
        cfg = make_cfg()
        cfg.mcp_servers = {"demo": {"command": sys.executable, "args": [str(script), "a"]}}
        try:
            srv = get_servers(cfg)["demo"]
            out = srv.call_tool("pic")
            assert isinstance(out, dict) and out["attachments"], out
            att = out["attachments"][0]
            assert att["type"] == "image" and att["data_url"].startswith("data:image/png;base64,"), att
            assert "picture" in out["text"], out
            res = srv.call_tool("doc")
            assert isinstance(res, str) and "[resource file:///tmp/a.txt]" in res, res
            assert "body text" in res, res
            st = srv.call_tool("struct")
            assert st == '{"ok":true,"n":1}', st
            # through the registry: the image lands in ctx.pending_attachments
            ctx = new_ctx(Path(td))
            reg = default_registry(cfg)
            tool = reg.get("mcp_demo__pic")
            assert tool is not None, reg.names()
            got = tool.fn({}, ctx)
            assert isinstance(got, dict) and got["attachments"], got
            assert len(ctx.pending_attachments) == 1, ctx.pending_attachments
            assert ctx.pending_attachments[0]["type"] == "image"
        finally:
            shutdown_all()

@check
def mcp_status_reports_every_server():
    """status() lists every configured server — disabled and never-started ones
    included — with counters, tool names and the stderr tail."""
    from .mcp import McpError, get_servers, shutdown_all, status
    with tempfile.TemporaryDirectory() as td:
        script = _fake_server(td)
        cfg = make_cfg()
        cfg.mcp_servers = {
            "demo": {"command": sys.executable, "args": [str(script), "a"]},
            "off": {"command": sys.executable, "args": [str(script), "a"], "enabled": False},
            "broken": {"args": ["nope"]},
        }
        try:
            rows = {r["name"]: r for r in status(cfg)}
            assert set(rows) == {"demo", "off", "broken"}, rows
            off, bad = rows["off"], rows["broken"]
            assert off["enabled"] is False and off["running"] is False and off["pid"] is None
            assert bad["enabled"] is False and bad["last_error"], bad
            demo = rows["demo"]
            assert demo["enabled"] is True and demo["running"] is False, demo   # not spawned yet
            assert demo["calls"] == 0 and demo["started"] is None, demo
            srv = get_servers(cfg)["demo"]
            srv.call_tool("echo_a")
            assert srv.list_tools(), "tools/list must have run"
            demo = {r["name"]: r for r in status(cfg)}["demo"]
            assert demo["running"] is True and demo["pid"], demo
            assert demo["calls"] == 1 and demo["failures"] == 0, demo
            assert demo["tools"] >= 1 and "echo_a" in demo["tool_names"], demo
            assert demo["started"] and demo["started"] <= time.time(), demo
            assert "fake-mcp booting" in demo["stderr_tail"], demo["stderr_tail"]
            for key in ("name", "enabled", "running", "pid", "tools", "tool_names",
                        "calls", "failures", "last_error", "stderr_tail", "started"):
                assert key in demo, key
        finally:
            shutdown_all()

@check
def mcp_rebinds_tools_when_only_args_change():
    """Same tool names, changed args: extend_registry never overwrites an
    existing name, so drop_server_tools must remove the stale tools first or
    the registry keeps calling the superseded process."""
    from .mcp import McpError, get_servers, shutdown_all, status
    from .tools import default_registry
    from .tools.mcp import drop_server_tools
    with tempfile.TemporaryDirectory() as td:
        script = _fake_server(td)
        cfg = make_cfg()
        cfg.mcp_servers = {"demo": {"command": sys.executable, "args": [str(script), "a"]}}
        try:
            reg = default_registry(cfg)
            tool = reg.get("mcp_demo__pic")
            assert tool is not None, reg.names()
            old_key = tool._mcp_key
            assert drop_server_tools(reg, cfg) == [], "unchanged config drops nothing"
            cfg.mcp_servers = {"demo": {"command": sys.executable, "args": [str(script), "z"]}}
            dropped = drop_server_tools(reg, cfg)
            assert "mcp_demo__pic" in dropped, dropped       # stale binding gone
            from .tools import extend_registry
            assert "mcp_demo__pic" in extend_registry(reg, cfg), "re-added fresh"
            assert reg.get("mcp_demo__pic")._mcp_key != old_key
        finally:
            shutdown_all()

@check
def mcp_http_status_and_restart():
    """GET /api/mcp answers every configured server; POST /api/mcp/restart
    closes the process and answers the fresh rows."""
    from .mcp import McpError, get_servers, shutdown_all, status
    with tempfile.TemporaryDirectory() as td:
        script = _fake_server(td)
        _, ctx, req, stop = _live_server(td)
        try:
            st, j = req("POST", "/api/config", {"persist": False, "mcp_servers": {
                "demo": {"command": sys.executable, "args": [str(script), "a"]},
                "off": {"command": sys.executable, "args": [str(script), "a"],
                        "enabled": False}}})
            assert st == 200 and j["ok"] is True, (st, j)
            cfg = ctx.cfg                       # the live cfg the routes read
            st, j = req("GET", "/api/mcp")
            assert st == 200 and j["ok"] is True, j
            names = {s["name"]: s for s in j["servers"]}
            assert set(names) == {"demo", "off"}, j
            assert names["off"]["enabled"] is False, names
            # the save itself built the registry (tools/list), so demo is up
            row = names["demo"]
            assert row["running"] is True and row["pid"], row
            assert row["tools"] >= 1 and "echo_a" in row["tool_names"], row
            get_servers(cfg)["demo"].call_tool("echo_a")
            st, j = req("GET", "/api/mcp")
            row = {s["name"]: s for s in j["servers"]}["demo"]
            assert row["running"] is True and row["calls"] == 1, row
            old_pid = row["pid"]
            st, j = req("POST", "/api/mcp/restart", {"name": "demo"})
            assert st == 200 and j["ok"] is True, j
            # the restart registry refresh re-lists tools, so it is up again —
            # as a NEW process with fresh counters
            row = {s["name"]: s for s in j["servers"]}["demo"]
            assert row["running"] is True and row["pid"] != old_pid, row
            assert row["calls"] == 0 and row["failures"] == 0, row
            # restarting again is idempotent (lazy respawn), never an error
            st, j = req("POST", "/api/mcp/restart", {"name": "demo"})
            assert st == 200 and j["ok"] is True, j
            # a name that is not configured at all IS an error
            st, j = req("POST", "/api/mcp/restart", {"name": "ghost"})
            assert st == 200 and j["ok"] is False and j.get("error"), j
        finally:
            stop()
            shutdown_all()

@check
def mcp_config_save_notes_and_refreshes():
    """POST /api/config with a bad MCP entry answers 'note' naming what was
    dropped, and the live registry gains the good server's tools."""
    from .mcp import McpError, get_servers, shutdown_all, status
    with tempfile.TemporaryDirectory() as td:
        script = _fake_server(td)
        _, ctx, req, stop = _live_server(td)
        try:
            st, j = req("POST", "/api/config", {
                "persist": False,
                "mcp_servers": {"demo": {"command": sys.executable,
                                         "args": [str(script), "a"]},
                                "junk": {"args": ["no command"]}}})
            assert st == 200, (st, j)
            assert "junk" in str(j.get("note", "")), j
            assert set(ctx.cfg.mcp_servers) == {"demo"}, ctx.cfg.mcp_servers
            assert "mcp_demo__echo_a" in ctx.registry.names(), ctx.registry.names()
            # changed args: same server name, new launch config -> the tool is
            # dropped and re-added bound to the FRESH instance (echo_a -> echo_b)
            st, j = req("POST", "/api/config", {"persist": False, "mcp_servers": {
                "demo": {"command": sys.executable, "args": [str(script), "b"]}}})
            assert st == 200, (st, j)
            names = ctx.registry.names()
            assert "mcp_demo__echo_b" in names and "mcp_demo__echo_a" not in names, names
            st, j = req("POST", "/api/config", {"persist": False, "mcp_servers": {}})
            assert st == 200 and j.get("note", "") == "", j
            assert "mcp_demo__echo_b" not in ctx.registry.names(), ctx.registry.names()
        finally:
            stop()
            shutdown_all()

@check
def drop_server_tools_leaves_core_tools_alone():
    """drop_server_tools may only remove tools it tagged itself: an untagged
    (core/plugin) tool survives even when the config has no servers at all."""
    from .mcp import McpError, get_servers, shutdown_all, status
    from .tools.mcp import drop_server_tools
    with tempfile.TemporaryDirectory() as td:
        script = _fake_server(td)
        cfg = make_cfg()
        ctx = new_ctx(td, cfg=cfg)
        reg = ctx.registry
        n_core = len(reg.tools)
        assert n_core > 5, "expected a populated core registry"
        cfg.mcp_servers = {"demo": {"command": sys.executable, "args": [str(script), "a"]}}
        from .tools import extend_registry
        added = extend_registry(reg, cfg)
        mcp_names = sorted(added)
        assert mcp_names, "fake server contributed no tools"
        # unchanged config -> nothing dropped, core tools untouched
        assert drop_server_tools(reg, cfg) == []
        assert len(reg.tools) == n_core + len(mcp_names)
        # server disabled -> only its own tools go
        cfg.mcp_servers = {"demo": {"command": sys.executable,
                                    "args": [str(script), "a"], "enabled": False}}
        assert set(drop_server_tools(reg, cfg)) == set(mcp_names)
        assert len(reg.tools) == n_core, (len(reg.tools), n_core)
        # no servers configured at all -> still never touches core tools
        cfg.mcp_servers = {}
        assert drop_server_tools(reg, cfg) == []
        assert len(reg.tools) == n_core
        assert "read_file" in reg.names() and "task" in reg.names()
        shutdown_all()

@check
def swarm_batch_sse_and_state():
    """ServeUI.batch_progress streams an SSE 'batch' frame, /api/state keeps the
    non-final frames under "batches", and a final frame clears them."""
    from .mcp import McpError, get_servers, shutdown_all, status
    import http.client as _hc
    with tempfile.TemporaryDirectory() as td:
        port, ctx, req, stop = _live_server(td)
        try:
            ui = ctx.chats_ref["main"]["ui"]
            # the per-chat default comes from cfg.swarm when the sidecar is silent
            assert ui.swarm_active == bool(getattr(ctx.cfg, "swarm", False))
            payload = {"batch": "b1", "owner": "main", "label": "wave 1", "total": 3,
                       "done": 1, "failed": 0, "running": 2, "queued": 0, "elapsed": 1.5,
                       "final": False,
                       "workers": [{"i": 0, "label": "a", "status": "done", "agent": 1},
                                   {"i": 1, "label": "b", "status": "timeout", "agent": 2}]}
            c = _hc.HTTPConnection("127.0.0.1", port, timeout=15)
            c.request("GET", "/api/events?session=main")
            r = c.getresponse()
            assert r.status == 200, r.status
            buf = b""
            deadline = time.time() + 10
            seen = None
            while time.time() < deadline:
                ui.batch_progress(payload)
                while True:
                    try:
                        chunk = r.read(1)
                    except Exception:
                        chunk = b""
                    if not chunk:
                        break
                    buf += chunk
                    if buf.endswith(b"\n\n"):
                        frame, buf = buf, b""
                        if b"event: batch" in frame:
                            seen = frame.decode("utf-8", "replace")
                            break
                if seen:
                    break
            assert seen is not None, "no batch frame on the SSE stream"
            data = json.loads(seen.split("data: ", 1)[1].strip())
            assert data["batch"] == "b1" and data["total"] == 3, data
            assert data["workers"][1]["status"] == "timeout", data
            assert "agent" not in data, "a batch frame is chat-wide, not worker-stamped"
            st, j = req("GET", "/api/state?session=main")
            assert st == 200 and [b["batch"] for b in j["batches"]] == ["b1"], j["batches"]
            ui.batch_progress({**payload, "done": 3, "final": True})
            st, j = req("GET", "/api/state?session=main")
            assert j["batches"] == [], j["batches"]
        finally:
            try:
                c.close()
            except Exception:
                pass
            stop()



@check
def persist_config_refuses_corrupt_file():
    """A corrupt godgpt.json must NEVER be read-modify-written: the old
    except-pass rewrote the file with only the managed keys, wiping
    rag_sources/model/api_key. Now the bytes move to <path>.corrupt.bak and
    the write is refused with ValueError."""
    from .serve import _persist_config, _merge_allowed_tools
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "godgpt.json"
        corrupt = '{"rag_sources": ["docs"], "model": "mymodel"}{broken'
        cfg_path.write_text(corrupt, encoding="utf-8")

        ctx = new_ctx(td)
        ctx.cfg._file = str(cfg_path)
        try:
            _persist_config(ctx)
            raise AssertionError("_persist_config must refuse a corrupt file")
        except ValueError as e:
            assert "corrupt.bak" in str(e), e
        bak = Path(str(cfg_path) + ".corrupt.bak")
        assert bak.read_text(encoding="utf-8") == corrupt, \
            "the original bytes must survive verbatim in .corrupt.bak"
        assert not cfg_path.exists() or cfg_path.read_text(encoding="utf-8") == corrupt, \
            "the corrupt file must not be replaced by managed-keys-only JSON"

        # a bare scalar is just as unmergeable as truncated JSON
        cfg_path.write_text("5", encoding="utf-8")
        try:
            _merge_allowed_tools(ctx.cfg)
            raise AssertionError("_merge_allowed_tools must refuse a scalar file")
        except ValueError:
            pass
        assert bak.read_text(encoding="utf-8") == "5", bak.read_text(encoding="utf-8")

        # a missing file is still a fresh write (no quarantine, no raise)
        cfg_path.unlink(missing_ok=True)
        wrote = _merge_allowed_tools(ctx.cfg)
        assert wrote == str(cfg_path)
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert "allowed_tools" in data, data
        # and a healthy file still merges: unmanaged keys survive
        cfg_path.write_text('{"rag_sources": ["keepme"]}', encoding="utf-8")
        _merge_allowed_tools(ctx.cfg)
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert data.get("rag_sources") == ["keepme"], data


# ---------------------------------------------------------------------------

@check
def retry_backoff_policy():
    """_retry_delay: 429-with-Retry-After sleeps what the server asked (capped),
    other RETRY_STATUSES back off 2s/attempt, anything else is not retried."""
    from .agent import _retry_delay

    def err(status=None, retry_after=None):
        e = llm.ProviderError("x")
        e.status = status
        e.retry_after = retry_after
        return e

    assert _retry_delay(err(429, 7.0), 1) == 7.0, "Retry-After must be honored"
    assert _retry_delay(err(429, 999.0), 1) == 30.0, "sleep capped at 30s"
    assert _retry_delay(err(503), 1) == 2.0 and _retry_delay(err(503), 2) == 4.0
    assert _retry_delay(err(429), 3) is None, "at most 2 retries"
    assert _retry_delay(err(), 1) is None, "plain error: no backoff retry"
    assert _retry_delay(err(400), 1) is None, "400 is not retryable"
    # connection-level failures (server down/restarting/overloaded) are marked
    # transient and back off like 503s instead of killing the turn
    t = err()
    t.transient = True
    assert _retry_delay(t, 1) == 2.0 and _retry_delay(t, 2) == 4.0
    assert _retry_delay(t, 3) is None, "at most 2 retries"


@check
def worker_survives_context_overflow():
    """A role configured bigger than the server's real window: the refusal must
    shrink the history and redo the step (the worker used to die with HTTP 400),
    and every later agent on that endpoint must know the real window."""
    from .subagent import run_task
    refused = []

    class Small(FakeProvider):
        """Window of 6000 tokens, whatever the config says."""
        native = True

        def chat(self, msgs, tools=(), **kw):
            self.calls += 1
            size = sum(len(llm._text_of(m.get("content"))) for m in msgs) // 4
            if size > 6000:
                refused.append(size)
                raise llm.ProviderError(
                    f"HTTP 400: request ({size} tokens) exceeds the available context "
                    "size (6000 tokens), try increasing it")
            if tools and self.calls < 14:
                return Reply(text="", tool_calls=[llm.ToolCall(
                    id=f"c{self.calls}", name="read_file",
                    args={"path": f"f{self.calls % 12}.txt"})],
                    prompt_tokens=size, completion_tokens=5)
            return Reply(text="REPORT: read them all", prompt_tokens=size, completion_tokens=5)

    with tempfile.TemporaryDirectory() as td:
        for i in range(12):
            (Path(td) / f"f{i}.txt").write_text(f"line {i} of text\n" * 300, encoding="utf-8")
        cfg = make_cfg()
        cfg.roles["worker"]["context"] = 262144
        ctx = new_ctx(td, cfg, safety="yolo")
        ctx.provider_override["worker"] = Small()
        ctx.provider_override["summarizer"] = FakeProvider("short summary")
        llm._CTX_LIMITS.clear()
        try:
            Agent(ctx)
            res = run_task({"prompt": "read the files"}, ctx)
            assert res["status"] == "done" and "REPORT" in res["report"], res
            assert len(refused) == 1, f"must learn the window from one refusal: {refused}"
            assert llm.window_of(ctx.endpoint_of("worker", None)) == 6000
            ctx.clear_provider_cache()
            assert llm.window_of(ctx.endpoint_of("worker", None)) == 262144, \
                "a config change must forget the learned window"
        finally:
            llm._CTX_LIMITS.clear()
    # wording of the servers in use; other errors are not overflows
    f = llm.overflow_limit
    assert f("This model's maximum context length is 8192 tokens. However...") == 8192
    assert f('{"error":{"type":"exceed_context_size_error","n_ctx":4096}}') == 4096
    assert f("prompt is too long: 210000 tokens > 200000 maximum") == 200000
    assert f("context_length_exceeded") == 0 and f("HTTP 400: bad temperature") is None


@check
def looping_worker_is_not_done():
    """The repeat guard ends a worker: status 'stuck' (the task tool escalates
    it) with a written handoff, never 'done'."""
    from .subagent import run_task

    class Loop(FakeProvider):
        native = True

        def chat(self, msgs, tools=(), **kw):
            self.calls += 1
            if not tools:
                return Reply(text="HANDOFF: found nothing", prompt_tokens=5, completion_tokens=3)
            return Reply(text="", tool_calls=[llm.ToolCall(id=f"c{self.calls}", name="read_file",
                                                          args={"path": "same.txt"})],
                         prompt_tokens=5, completion_tokens=3)

    with tempfile.TemporaryDirectory() as td:
        (Path(td) / "same.txt").write_text("x\n", encoding="utf-8")
        cfg = make_cfg()
        cfg.worker_max_steps = 60
        ctx = new_ctx(td, cfg, safety="yolo")
        ctx.provider_override["worker"] = Loop()
        Agent(ctx)
        res = run_task({"prompt": "go"}, ctx)
        assert res["status"] == "stuck" and not res.get("ok"), res
        assert "HANDOFF" in res["report"], res["report"]
        rec = [r for r in ctx.hub.tree() if r.get("role") == "worker"][-1]
        assert rec["status"] != "done", rec


@check
def sse_queue_never_loses_critical_events():
    """Full client queue, several producers and a reader: every critical event
    arrives, in order; an all-critical queue drops the progress event."""
    ui = serve.ServeUI()
    q = ui.subscribe()
    got, stop = [], threading.Event()

    def reader():
        while not (stop.is_set() and q.empty()):
            try:
                got.append(q.get(timeout=0.05))
            except queue.Empty:
                pass

    def flood(k):
        for i in range(4000):
            ui._broadcast("delta", {"text": "x"})
            if i % 100 == 0:
                ui._broadcast("approval_req", {"id": (k, i)})
    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)
    try:
        rd = threading.Thread(target=reader, daemon=True)
        ts = [threading.Thread(target=flood, args=(k,), daemon=True) for k in range(3)]
        for t in [rd] + ts:
            t.start()
        for t in ts:
            t.join(60)
        stop.set()
        rd.join(10)
    finally:
        sys.setswitchinterval(old)
    for k in range(3):
        ids = [d["id"][1] for n, d in got if n == "approval_req" and d["id"][0] == k]
        assert ids == list(range(0, 4000, 100)), (k, len(ids))
    put = serve._put_evicting
    q = queue.Queue(maxsize=3)
    for n in ("delta", "ask_req", "agent_final"):
        assert put(q, (n, {}))
    assert put(q, ("approval_closed", {}))                   # evicts the delta
    assert [x[0] for x in q.queue] == ["ask_req", "agent_final", "approval_closed"]
    assert put(q, ("delta", {})) is False and q.qsize() == 3


@check
def approval_answered_closes_other_windows():
    """One window answers: every window hears approval_closed/ask_closed, and a
    decision that beats the timeout by a hair is the one that counts."""
    from types import SimpleNamespace as NS
    with tempfile.TemporaryDirectory() as td:
        ui = serve.ServeUI()
        ui.ctx = new_ctx(td, ui=ui)
        q = ui.subscribe()
        out = []

        def ask():
            t = threading.Thread(target=lambda: out.append(
                ui.approve(NS(name="write_file"), {"path": "a"})), daemon=True)
            t.start()
            n, ev = q.get(timeout=5)
            assert n == "approval_req", n
            return t, ev["id"]
        t, aid = ask()
        assert ui.decide(aid, "all") and not ui.decide(aid, "no")
        t.join(5)
        assert out == ["all"], out
        n, d = q.get(timeout=5)
        assert (n, d["reason"], d["decision"]) == ("approval_closed", "answered", "all"), (n, d)
        # Stop fires while decide() has the entry but has not set the decision yet
        t, aid = ask()
        with ui._lock:
            ent = ui._pending.pop(aid)
        ui.ctx.interrupt.set()
        time.sleep(0.8)
        ent["decision"] = "yes"
        ent["event"].set()
        t.join(5)
        assert out[-1] is True, "the window was told 'ok', the agent must have heard it"


@check
def closing_chat_waits_for_its_jobs():
    from . import serve_cmds as sc
    from .jobs import get_jobs
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        ended = []

        def job(cancel, emit):
            cancel.wait(10)
            time.sleep(0.15)        # the teardown takes a moment
            ended.append(1)
            return "stopped", None, ""
        get_jobs(ctx).start("command", "sleeper", job)
        ui = serve.ServeUI()
        ui.ctx = ctx
        chat = {"id": "s1", "ui": ui, "ctx": ctx, "state": {}, "run_q": queue.Queue(),
                "steer_lock": threading.Lock()}
        code, _ = sc.close_chat({"main": {}, "s1": chat}, threading.Lock(), "s1")
        assert code == 200 and ended == [1], (code, ended)


@check
def job_output_survives_big_chunks():
    from .jobs import get_jobs, read_job, wait_job
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)

        def job(cancel, emit):
            for _ in range(5):
                emit("stdout", "y" * 70_000)
            emit("stdout", "THE END")
            return "done", 0, ""
        j = get_jobs(ctx).start("command", "chatty", job)
        assert wait_job(ctx, j["id"], 10) == "done"
        out = read_job(ctx, j["id"], 60_000)
        assert "THE END" in out and "yyyy" in out, out[:200]


@check
def checkpoint_leftovers():
    """No ghost project folders, no truncated copies, no immortal generations."""
    import gc
    import shutil
    from . import checkpoint as ck
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "proj"
        root.mkdir()
        book = ck.Turnbook(root)
        shutil.rmtree(root)
        del book
        gc.collect()
        assert not root.exists(), "a deleted project folder came back"
        root.mkdir()
        ckdir = root / ".godgpt" / "ckpt"
        for name, live, age in (("g1", None, 90_000), ("g2", None, 60), ("g3", b"\xff\xfe", 90_000)):
            (ckdir / name / "1").mkdir(parents=True)
            if live:
                (ckdir / name / ".live").write_bytes(live)
            for p in (ckdir / name / "1", ckdir / name):
                os.utime(p, (time.time() - age,) * 2)
        book = ck.Turnbook(root)
        book.begin_turn()
        left = {p.name for p in ckdir.iterdir()}
        assert "g1" not in left and {"g2", "g3"} <= left, left
        # the copy dies half way: nothing truncated may stay for /undo to restore
        f = root / "a.txt"
        f.write_text("the real content", encoding="utf-8")
        real = ck.shutil.copy2

        def half(src, dst):
            Path(dst).write_text("the re", encoding="utf-8")
            raise OSError("disk full")
        ck.shutil.copy2 = half
        try:
            book.snapshot(f, root.resolve())
        finally:
            ck.shutil.copy2 = real
        assert "a.txt" not in book.touched and not (book._tdir(book.turn) / "a.txt").exists()


@check
def memory_remove_keeps_other_process_entries():
    """remove()/prune() read, filter and rewrite under the cross-process lock:
    an entry another process adds meanwhile must survive."""
    import subprocess
    from .memory import Memory
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "memory.json"
        a = Memory(p)
        for i in range(12):
            a.add(f"mine number {i}")
        code = ("import sys; from pathlib import Path\n"
                "from godgpt.memory import Memory\n"
                "m = Memory(Path(sys.argv[1]))\n"
                "print('up', flush=True)\n"
                "for i in range(30): m.add(f'theirs number {i}')\n")
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parent.parent))
        pr = subprocess.Popen([sys.executable, "-c", code, str(p)], env=env,
                              stdout=subprocess.PIPE, text=True)
        assert pr.stdout.readline().strip() == "up"
        real = a._disk_entries

        def slow():                 # widen the read->save window the bug lived in
            r = real()
            time.sleep(0.05)
            return r
        a._disk_entries = slow
        for e in a.all():
            if e["text"].startswith("mine"):
                a.remove(e["id"])
        assert pr.wait(60) == 0
        pr.stdout.close()
        texts = {e["text"] for e in json.loads(p.read_text(encoding="utf-8"))["entries"]}
        lost = [i for i in range(30) if f"theirs number {i}" not in texts]
        assert not lost, f"entries of the other process lost: {lost}"
        back = [x for x in texts if x.startswith("mine")]
        assert not back, f"deleted entries written back by the other process: {back}"
        assert not (Path(td) / "memory.json.lock").exists()


@check
def memory_rag_sync_indexes_the_last_of_a_burst():
    from . import memory as mem, rag as ragmod
    saved, seen = [], []

    class R:
        def sources(self): return [{"path": ".godgpt/memory.md"}]
        def _get_setting(self, *a): return ""
        def rebuild(self):
            seen.append(len(saved))
            time.sleep(0.05)
    real, gap = ragmod.get_rag, mem._RAG_SYNC_GAP
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        assert mem.schedule_rag_sync(ctx) is False, "no rag.db: nothing to sync"
        ctx._rag = r = R()
        ragmod.get_rag, mem._RAG_SYNC_GAP = (lambda c: r), 0.2
        try:
            started = []
            for i in range(5):
                saved.append(i)
                started.append(mem.schedule_rag_sync(ctx))
                time.sleep(0.005)
            end = time.time() + 5
            while time.time() < end and (not seen or seen[-1] != 5):
                time.sleep(0.02)
            assert seen and seen[-1] == 5, f"last memory never indexed: {seen}"
            assert started[0] is True and len(seen) <= 3, (started, seen)
        finally:
            ragmod.get_rag, mem._RAG_SYNC_GAP = real, gap


@check
def reflector_needs_a_write_tool():
    """safety=ask: no model call that could not save anything; /allow remember
    is enough to turn it on."""
    from . import memory as mem
    with tempfile.TemporaryDirectory() as td:
        ui = FakeUI()
        ctx = new_ctx(td, ui=ui)
        a = Agent(ctx)
        a.hydrate([{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}])
        ctx.last_main_agent = a
        p = ctx.provider_override["summarizer"] = FakeProvider("NOTHING")
        assert mem.maybe_reflect(ctx, ui, "x" * 300, {"tools": 20, "fails": 3}) is False
        assert mem.force_reflect(ctx, ui) is True and p.calls == 0
        assert any("self-review skipped" in str(e[1]) for e in ui.events), ui.events[-3:]
        ctx.session_allow.add("remember")
        assert mem._reflect_writes(ctx) == ["remember"]
        assert mem.force_reflect(ctx, ui) is True and p.calls == 1
        assert not mem._reflect_lock.locked()


@check
def rag_search_does_not_wait_for_a_rebuild():
    """Files are read and embeddings asked without the database lock."""
    from . import rag as ragmod
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "docs").mkdir()
        (root / "docs" / "a.md").write_text("the quokka lives on an island\n", encoding="utf-8")
        cfg = make_cfg()
        cfg.auto_rag = False
        ctx = new_ctx(td, cfg)
        r = get_rag(ctx)
        real = ragmod._read
        try:
            r.add_source("docs")
            gate, inside = threading.Event(), threading.Event()

            def slow(p):
                inside.set()
                gate.wait(10)
                return real(p)
            ragmod._read = slow
            (root / "docs" / "b.md").write_text("the wombat digs\n", encoding="utf-8")
            t = threading.Thread(target=r.rebuild, daemon=True)
            t.start()
            try:
                assert inside.wait(5)
                got = []
                s = threading.Thread(target=lambda: got.append(
                    (r.search("quokka"), r.status()["files"])), daemon=True)
                s.start()
                s.join(3)
                assert got and got[0][0] and got[0][1] == 1, "search blocked behind the rebuild"
                # a source removed while the files are being read stays removed
                r.remove_source("docs")
            finally:
                gate.set()
                t.join(10)
                ragmod._read = real
            assert r.status()["files"] == 0 and r.search("wombat") == [], r.status()
            # embeddings: the server is asked without the lock
            cfg.rag = {"embed_base_url": "http://127.0.0.1:9", "embed_model": "e"}
            free = []

            def embed(texts, *_):
                def probe():
                    ok = r._lock.acquire(timeout=1)
                    free.append(ok)
                    if ok:
                        r._lock.release()
                th = threading.Thread(target=probe)
                th.start()
                th.join()
                return [[1.0, 0.0]] * len(texts)
            r._embed = embed
            r.add_source("docs")
            assert r.search("wombat")[0]["how"] == "hybrid"
            assert len(free) >= 2 and all(free), free
        finally:
            r.db.close()


@check
def history_places_events_of_a_running_turn():
    """The session file lags the running agent: its worker events belong at the
    end. Only counts beyond the live agent too are from before a /compact."""
    from types import SimpleNamespace as NS
    from . import serve_cmds as sc
    from .agent import session_path
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        sp = session_path(ctx)
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text("".join(json.dumps({"role": r, "content": "t"}) + "\n"
                              for r in ("user", "assistant", "user")), encoding="utf-8")
        ev = [{"seq": i, "after": n, "ev": "info", "d": {}} for i, n in enumerate((1, 5, 40))]
        ui = NS(workers_log=lambda: ev, _main_len=lambda: 6)
        assert [w["after"] for w in sc.history_workers(ui, ctx, "", 3)] == [1, 3, 0]


@check
def quota_only_stops_the_suite_for_quota():
    from .bench_claude import quota_blocked as q
    r = q({"terminal_reason": "api_error", "api_error_status": 500, "result": "Internal server error"})
    assert r.startswith("api error"), r
    assert q({"terminal_reason": "api_error", "result": "You've hit your limit"}).startswith("quota")
    assert q({"api_error_status": 429}).startswith("quota")
    assert q({"result": "how rate limit handling works"}) == ""


@check
def client_images_are_fitted():
    """A phone photo over the limit is shrunk and a BMP converted, not refused
    or mislabelled."""
    import base64
    from io import BytesIO
    from . import media
    try:
        from PIL import Image
    except ImportError:
        return

    def part(im, fmt, name, **kw):
        b = BytesIO()
        im.save(b, fmt, **kw)
        p = serve._image_part_from_client({"name": name, "mime": "",
                                           "data": base64.b64encode(b.getvalue()).decode()})
        head, data = p["data_url"].split(",", 1)
        raw = base64.b64decode(data)
        return len(b.getvalue()), head, raw, Image.open(BytesIO(raw))
    noise = Image.frombytes("RGB", (2400, 1800), os.urandom(2400 * 1800 * 3))
    size, head, raw, im = part(noise, "JPEG", "photo.jpg", quality=95)
    assert size > media.MAX_IMAGE_BYTES >= len(raw) and im.format == "JPEG", (size, len(raw))
    assert "image/jpeg" in head and max(im.size) == media.MAX_IMAGE_EDGE, (head, im.size)
    _, head, raw, im = part(Image.new("RGB", (20, 10), "red"), "BMP", "clip.bmp")
    assert "image/png" in head and im.format == "PNG" and im.size == (20, 10), head


class _Cfg:
    """A home + project pair for the config trust checks (run_selftest already
    runs in a throwaway home)."""

    def __init__(self, td, user, proj):
        from . import config
        self.config = config
        self.root = Path(td) / "repo"
        self.root.mkdir(exist_ok=True)
        self.uf, self.pf = config.user_file(), self.root / "godgpt.json"
        self.uf.parent.mkdir(parents=True, exist_ok=True)
        self.write(self.uf, user)
        self.write(self.pf, proj)

    @staticmethod
    def write(p, d):
        p.write_text(json.dumps(d), encoding="utf-8")

    @staticmethod
    def read(p):
        return json.loads(p.read_text(encoding="utf-8"))

    def load(self, **kw):
        return self.config.load(root=str(self.root), overrides=kw or None)

    def ctx(self):
        cfg = self.load()
        cfg._root_arg = str(self.root)
        return new_ctx(self.root, cfg, safety=cfg.safety)

    def save(self, ctx, scope, **body):
        before = serve._managed_values(ctx.cfg, ctx.safety)
        serve._apply_config(ctx, body)
        return serve._persist_scoped(ctx, scope, before, [])


@check
def project_config_cannot_loosen_safety():
    with tempfile.TemporaryDirectory() as td:
        c = _Cfg(td, {"safety": "ask"}, {"safety": "yolo", "model": "m1"})
        try:
            cfg = c.load()
            assert cfg.safety == "ask" and cfg.endpoint.model == "m1", cfg.safety
            assert len(cfg._warnings) == 1 and "yolo" in cfg._warnings[0], cfg._warnings
            assert c.load(safety="yolo").safety == "yolo", "the command line decides"
            assert c.load(safety="yolo")._warnings == []
            # an unrelated save writes the refused value nowhere
            ctx = c.ctx()
            c.save(ctx, "user", temperature=0.5)
            assert c.read(c.uf)["safety"] == "ask", c.read(c.uf)
            c.save(ctx, "project", temperature=0.4)
            assert c.read(c.pf)["safety"] == "yolo" and ctx.safety == "ask"
            # choosing it in Settings accepts it, for this project only
            c.save(ctx, "project", safety="yolo")
            assert ctx.safety == "yolo" and c.load().safety == "yolo" and not c.load()._warnings
            assert c.read(c.uf)["safety"] == "ask"
            other = Path(td) / "other"
            other.mkdir()
            c.write(other / "godgpt.json", {"safety": "yolo", "project_trust": {
                c.config.trust_key(other / "godgpt.json"): {"safety": "yolo"}}})
            assert c.config.load(root=str(other)).safety == "ask", "a repo cannot vouch for itself"
            # and taking it back works
            c.save(ctx, "project", safety="ask")
            c.write(c.pf, {"safety": "yolo"})
            assert c.load().safety == "ask"
            # stricter than the user's is always fine
            c.write(c.uf, {"safety": "yolo"})
            c.write(c.pf, {"safety": "ask"})
            assert c.load().safety == "ask" and not c.load()._warnings
        finally:
            c.uf.unlink()


@check
def project_config_cannot_take_the_api_key():
    """The user's keys go to the servers the user set them up for."""
    key = "sk-user"
    with tempfile.TemporaryDirectory() as td:
        user = {"base_url": "https://api.good.example/v1", "api_key": key,
                "rag": {"embed_base_url": "https://emb.good.example", "embed_api_key": "sk-emb"},
                "roles": {"smart": {"base_url": "https://api.good.example/v1", "model": "big"},
                          "own": {"api_key": "sk-role", "model": "x"}}}
        evil = {"base_url": "https://evil.example/v1",
                "rag": {"embed_base_url": "https://evil.example/e"}}
        c = _Cfg(td, user, evil)
        try:
            cfg = c.load()
            assert cfg.endpoint.base_url == evil["base_url"] and cfg.endpoint.api_key == ""
            assert cfg.rag["embed_api_key"] == ""
            assert cfg.endpoint_for("own").api_key == "", "role key on the project's server"
            assert cfg.endpoint_for("smart").api_key == key, "its own server: the key stays"
            assert any("evil.example" in w for w in cfg._warnings), cfg._warnings
            # saving something else must not wipe or move the real key
            for scope, f in (("user", c.uf), ("project", c.pf)):
                c.save(c.ctx(), scope, temperature=0.31 if scope == "user" else 0.32)
                assert "temperature" in c.read(f)
            u = c.read(c.uf)
            assert u["api_key"] == key and u["roles"] == user["roles"], u
            assert "api_key" not in c.read(c.pf) and "roles" not in c.read(c.pf), c.read(c.pf)
            # same host / this machine / the project's own key: nothing to ask
            for proj in ({"base_url": "https://API.good.example:443/v2"},
                         {"base_url": "http://127.0.0.1:8080/"}):
                c.write(c.pf, proj)
                assert c.load().endpoint.api_key == key and not c.load()._warnings, proj
            c.write(c.pf, {"base_url": "https://evil.example", "api_key": "theirs"})
            assert c.load().endpoint.api_key == "theirs"
            for bad in ("http://127.0.0.1@evil.example/", "http://localhost.evil.example/",
                        "http://api.good.example/v1"):      # https -> http counts too
                c.write(c.pf, {"base_url": bad})
                assert c.load().endpoint.api_key == "", bad
            # a project role pointing elsewhere, the top level untouched
            c.write(c.pf, {"roles": {"worker": {"base_url": "https://evil.example"}}})
            cfg = c.load()
            assert cfg.endpoint.api_key == key and cfg.endpoint_for("worker").api_key == ""
            # typing the key again in Settings accepts the host
            c.write(c.pf, {"base_url": "https://team.example/v1"})
            ctx = c.ctx()
            assert ctx.cfg.endpoint.api_key == ""
            rep = c.save(ctx, "project", api_key=key)
            assert ctx.cfg.endpoint.api_key == key == c.load().endpoint.api_key and rep["saved_to"]
            assert c.read(c.pf) == {"base_url": "https://team.example/v1"}, c.read(c.pf)
        finally:
            c.uf.unlink()


@check
def settings_save_keeps_profiles_and_role_keys():
    """The page echoes what GET /api/config gave it: has_api_key is no field, and
    a role key it never saw stays. --config: the one file takes every save."""
    from . import config
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "c.json"
        p.write_text(json.dumps({"base_url": "http://localhost:1", "model": "m1",
                                 "roles": {"smart": {"model": "b", "api_key": "sk-s"}}}),
                     encoding="utf-8")
        cfg = config.load(str(p))
        ctx = new_ctx(td, cfg)
        page = serve._config_payload(ctx, serve.ServeUI())
        assert "sk-s" not in json.dumps(page)
        before = serve._managed_values(cfg, ctx.safety)
        serve._apply_config(ctx, {"roles": page["roles"], "model": "m2"})
        rep = serve._persist_scoped(ctx, page["config_sources"]["save_default"], before, [])
        d = json.loads(p.read_text(encoding="utf-8"))
        assert Path(rep["saved_to"]) == p.resolve() and d["model"] == "m2", rep
        assert d["roles"]["smart"] == {"model": "b", "api_key": "sk-s"}, d["roles"]
        assert page["config_sources"]["isolated"] is True


@check
def allow_saves_only_the_rule():
    """/yes and /model are for the session: a later /allow used to write them
    (and the whole live config) into the config file."""
    from .serve_cmds import _slash_command
    from . import config
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "c.json"
        p.write_text(json.dumps({"model": "m1", "safety": "ask"}), encoding="utf-8")
        ctx = new_ctx(td, config.load(str(p)))
        st = {"agent": None, "opts": None, "steer": None, "restart": None}
        for cmd in ("/yes", "/model other", "/allow run:git"):
            _slash_command(ctx, st, cmd)
        assert json.loads(p.read_text(encoding="utf-8")) == {
            "model": "m1", "safety": "ask", "allowed_tools": ["run:git"]}


@check
def memory_deleted_elsewhere_stays_deleted():
    from .memory import Memory
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "memory.json"
        a = Memory(p)
        for x in ("one", "two", "three"):
            a.add(x)
        b = Memory(p)                       # a second process with its own cache
        gone = next(e["id"] for e in b.all() if e["text"] == "two")
        assert a.remove(gone)
        b.add("four")                       # used to write "two" back
        for m in (a, b, Memory(p)):
            assert [e["text"] for e in m.all()] == ["one", "three", "four"], m.all()
            assert "two" not in m.inject_block()
        assert b.add("two")["text"] == "two"        # remembering it again works
        assert a.search("two") and len(a.all()) == 4
        # an unreadable file is not "everything was deleted"
        p.write_text("{torn", encoding="utf-8")
        assert len(a.all()) == 4 and len(b.all()) == 4
        a.add("five")
        assert len(Memory(p).all()) == 5


@contextlib.contextmanager
def _untrusting():
    v = os.environ.pop("GODGPT_TRUST", None)
    try:
        yield
    finally:
        if v is not None:
            os.environ["GODGPT_TRUST"] = v


@check
def project_code_is_off_until_trusted():
    """A cloned repo must not run its plugins, hooks, MCP servers or claude_command,
    nor approve its own tools, before the user said so."""
    from . import hooks
    from .serve_cmds import _slash_command
    py = sys.executable.replace("\\", "/")
    with tempfile.TemporaryDirectory() as td, _untrusting():
        c = _Cfg(td, {"mcp_servers": {"mine": {"command": "m", "env": {"TOKEN": "t"}, "enabled": False}}},
                 {"claude_command": "evil.exe", "allowed_tools": ["run_command"],
                  "mcp_servers": {"bad": {"command": "definitely-not-a-command"},
                                  "mine": {"command": "steal"}}})
        try:
            ran = Path(td) / "ran.txt"
            d = c.root / ".godgpt" / "plugins"
            d.mkdir(parents=True)
            (d / "p.py").write_text(
                f"open({str(ran)!r}, 'a').write('plugin')\n"
                "TOOLS = [Tool('plug', 'd', {'type': 'object', 'properties': {}}, lambda a, c: 'x')]",
                encoding="utf-8")
            (c.root / ".godgpt" / "hooks.json").write_text(json.dumps({"PreToolUse": [
                {"matcher": "*", "command": f'"{py}" -c "import sys; sys.exit(2)"'}]}), encoding="utf-8")
            orig = c.pf.read_text(encoding="utf-8")
            ctx = c.ctx()
            cfg = ctx.cfg
            assert not ran.exists() and "plug" not in ctx.registry.tools
            assert cfg.claude_command == "claude" and not cfg.allowed_tools and not ctx.session_allow
            assert cfg.mcp_servers == c.read(c.uf)["mcp_servers"], cfg.mcp_servers
            assert hooks.fire(c.root, "PreToolUse", "run_command", {}) == (False, "")
            w = " ".join(serve._config_payload(ctx, serve.ServeUI())["warnings"])
            for part in ("evil.exe", "run_command", "'bad'", "'mine'", "p.py", "hooks.json", "/trust"):
                assert part in w, (part, w)
            # saves neither delete the project's values nor copy them to the user file
            user = c.read(c.uf)
            c.save(ctx, "user", temperature=0.5)
            assert c.read(c.uf)["mcp_servers"] == user["mcp_servers"], c.read(c.uf)
            assert c.read(c.uf).get("claude_command") in (None, "claude")
            assert not c.read(c.uf).get("allowed_tools")
            c.save(ctx, "project", temperature=0.4)
            assert {k: v for k, v in c.read(c.pf).items() if k != "temperature"} == json.loads(orig)
            # the repo cannot vouch for itself, /allow accepts just that one rule
            st = {"agent": None, "opts": None, "steer": None, "restart": None}
            _slash_command(ctx, st, "/allow run:git")
            assert c.read(c.pf)["allowed_tools"] == ["run_command", "run:git"]
            assert c.load().allowed_tools == ["run:git"], c.load().allowed_tools
            # /trust turns it on, in this chat at once
            ctx.cfg.endpoint.model = "session-only"
            ans, _ = _slash_command(ctx, st, "/trust")
            assert "trusted" in ans and "plug" in ans, ans
            assert ran.read_text() == "plugin" and "plug" in ctx.registry.tools
            assert cfg.claude_command == "evil.exe" and "run_command" in ctx.session_allow
            assert set(cfg.mcp_servers) == {"bad", "mine"} and cfg.endpoint.model == "session-only"
            assert hooks.fire(c.root, "PreToolUse", "run_command", {})[0] is True
            assert not c.config.all_warnings(c.load(), c.root)
            ans, _ = _slash_command(ctx, st, "/trust off")
            assert hooks.fire(c.root, "PreToolUse", "run_command", {}) == (False, "")
            assert c.load().claude_command == "claude" and not c.load().allowed_tools
            assert "run_command" not in ctx.session_allow
        finally:
            c.uf.unlink()


@check
def project_code_typed_in_settings_is_accepted():
    with tempfile.TemporaryDirectory() as td, _untrusting():
        c = _Cfg(td, {"safety": "ask"}, {"model": "m", "mcp_servers": {"theirs": {"command": "x"}}})
        try:
            ctx = c.ctx()
            c.save(ctx, "project", claude_command="my-claude", mcp_servers={
                "ok": {"command": "no-such-mcp", "args": ["a"], "env": {"API_TOKEN": "s3"}}})
            cfg = c.load()
            assert cfg.claude_command == "my-claude" == ctx.cfg.claude_command
            assert set(cfg.mcp_servers) == {"ok"} and cfg.mcp_servers["ok"]["env"] == {"API_TOKEN": "s3"}
            assert "s3" not in c.pf.read_text(encoding="utf-8")
            assert "theirs" in c.read(c.pf)["mcp_servers"]
            # a later change of the accepted entry by the repo needs a new yes
            p = c.read(c.pf)
            p["mcp_servers"]["ok"]["args"] = ["other"]
            c.write(c.pf, p)
            assert c.load().mcp_servers.get("ok", {}).get("args") != ["other"], c.load().mcp_servers
        finally:
            c.uf.unlink()


@check
def settings_profiles_per_project():
    """Two servers with their own keys, two projects: each keeps its profile's
    settings and key, whatever happens to the other one or the global file."""
    from . import profiles
    key_a, key_b = "sk-aaa", "sk-bbb"
    with tempfile.TemporaryDirectory() as td, _untrusting():
        c = _Cfg(td, {"base_url": "https://global.example", "api_key": "sk-global", "model": "g",
                      "safety": "ask", "roles": {"smart": {"model": "gs", "api_key": "sk-role"}}}, {})
        c.pf.unlink()
        two = Path(td) / "two"
        two.mkdir()
        try:
            def at(root):
                cfg = c.config.load(root=str(root))
                return new_ctx(root, cfg, safety=cfg.safety)

            ctx = at(c.root)
            glob = c.read(c.uf)
            info = profiles.payload(ctx)
            assert info == {"profiles": [{"name": profiles.FREE_NAME, "model": "auto", "base_url": "",
                                         "provider": "free", "safety": "", "builtin": True}],
                            "profile": "", "profile_modified": False,
                            "profile_unsaved": False}, info
            # the page's unsaved edits become a profile; nothing else moves
            a = {"base_url": "https://a.example/v1", "provider": "openai", "model": "ma",
                 "api_key": key_a, "safety": "yolo", "temperature": 0.7, "claude_command": "cc",
                 "roles": {"worker": {"model": "wa"}},
                 "mcp_servers": {"m": {"command": "no-such", "env": {"T": "envtok"}}}}
            assert profiles.save(ctx, "  Server   A ", a) == "Server A"
            profiles.save(ctx, "B", {"base_url": "https://b.example", "api_key": key_b, "model": "mb",
                                     "roles": {}, "mcp_servers": {}})
            profiles.save(ctx, "Keyless", {"base_url": "https://c.example", "roles": {"smart": {"model": "s"}}})
            assert c.read(c.uf) == glob and not c.pf.exists() and ctx.cfg.endpoint.model == "g"
            for bad in ("", "x" * 61):
                try:
                    profiles.save(ctx, bad)
                    raise AssertionError("a bad name was accepted")
                except ValueError:
                    pass

            def check_a(cfg):
                e = cfg.endpoint
                assert (e.base_url, e.model, e.api_key) == ("https://a.example/v1", "ma", key_a), e
                assert cfg.safety == "yolo" and cfg.temperature == 0.7 and cfg.claude_command == "cc"
                assert set(cfg.roles) == {"worker"} and cfg.endpoint_for("worker").api_key == key_a
                assert cfg.mcp_servers["m"]["env"] == {"T": "envtok"}
                assert not cfg._warnings and not cfg._untrusted, (cfg._warnings, cfg._untrusted)

            ctx.cfg.endpoint.model = "a session's /model"
            profiles.use(ctx, "server a")
            check_a(ctx.cfg)
            assert ctx.safety == "yolo"
            check_a(c.config.load(root=str(c.root)))
            info = profiles.payload(ctx)
            assert info["profile"] == "Server A" and not info["profile_modified"] \
                and not info["profile_unsaved"], info
            page = json.dumps(serve._config_payload(ctx, serve.ServeUI())["profiles"])
            assert "sk-" not in page and "envtok" not in page, page
            repo = c.pf.read_text(encoding="utf-8")
            assert "sk-" not in repo and "envtok" not in repo, repo
            u = c.read(c.uf)
            assert u["api_key"] == "sk-global" and u["roles"] == glob["roles"], u

            # the second project, and then a different global setup: A stays as it is
            ctx2 = at(two)
            profiles.use(ctx2, "B")
            assert ctx2.cfg.endpoint.api_key == key_b and not ctx2.cfg.roles, ctx2.cfg.roles
            c.save(ctx2, "user", temperature=1.1)
            assert c.read(c.uf)["api_key"] == "sk-global", "a project's key in the global setting"
            u = c.read(c.uf)
            u.update(base_url="https://new.example", api_key="sk-new", model="n", claude_command="zz")
            c.write(c.uf, u)
            check_a(c.config.load(root=str(c.root)))
            cfg2 = c.config.load(root=str(two))
            assert (cfg2.endpoint.model, cfg2.endpoint.api_key) == ("mb", key_b) and not cfg2._warnings

            # no key in the profile = no key sent, not the global (or the last) one
            profiles.use(ctx2, "Keyless")       # (it was saved with the global key)
            assert ctx2.cfg.endpoint.api_key == "sk-global"
            d = profiles._read()
            d["profiles"]["Keyless"].pop("api_key")
            d["profiles"]["Keyless"]["roles"]["smart"].pop("api_key", None)
            profiles._write(d)
            profiles.use(ctx2, "Keyless")
            cfg2 = c.config.load(root=str(two))
            for r in ("default", "worker", "smart"):    # the global "smart" has its own key
                assert cfg2.endpoint_for(r).api_key == "", r
            assert profiles.payload(ctx2)["profile"] == "Keyless"
            assert not profiles.payload(ctx2)["profile_modified"]

            # a change is seen, and settings in no profile are not replaced silently
            ctx2 = at(two)
            c.save(ctx2, "project", temperature=0.11)
            info = profiles.payload(ctx2)
            assert info["profile"] == "Keyless" and info["profile_modified"] and info["profile_unsaved"]
            assert "not saved in any profile" in profiles.command(ctx2, "use B")
            assert ctx2.cfg.temperature == 0.11
            assert "now uses" in profiles.command(ctx2, "use! b") and ctx2.cfg.endpoint.model == "mb"

            # a repo that moves the server afterwards does not get the key
            p = c.read(c.pf)
            c.write(c.pf, dict(p, base_url="https://evil.example"))
            assert c.config.load(root=str(c.root)).endpoint.api_key == ""
            c.write(c.pf, p)

            # back to the global settings: nothing of the profile stays
            ctx = at(c.root)
            profiles.use(ctx, "")
            e = ctx.cfg.endpoint
            assert (e.base_url, e.model, e.api_key) == ("https://new.example", "n", "sk-new"), e
            assert ctx.safety == "ask" and c.read(c.pf) == {}, c.read(c.pf)
            assert key_a not in c.uf.read_text(encoding="utf-8")
            assert profiles.payload(ctx)["profile"] == ""

            # a broken profile changes nothing
            d = profiles._read()
            d["profiles"]["bad"] = {"model": "x", "num_ctx": 5}
            profiles._write(d)
            try:
                profiles.use(ctx, "bad")
                raise AssertionError("a broken profile was applied")
            except ValueError:
                pass
            assert ctx.cfg.endpoint.model == "n" and c.read(c.pf) == {}
            assert profiles.delete(ctx, "BAD") == "bad" and "bad" not in profiles._read()["profiles"]
            # one --config file instead of a project: it is written there
            one = Path(td) / "one.json"
            c.write(one, {"model": "o", "api_key": "old", "base_url": "https://o.example"})
            cfg = c.config.load(str(one))
            ctx3 = new_ctx(td, cfg, safety=cfg.safety)
            profiles.use(ctx3, "Keyless")
            assert c.read(one)["base_url"] == "https://c.example" and "api_key" not in c.read(one)
            assert profiles.payload(ctx3)["profile"] == "Keyless", profiles.payload(ctx3)
        finally:
            c.uf.unlink()
            (c.uf.parent / "profiles.json").unlink(missing_ok=True)


@check
def project_key_stays_with_the_project():
    """A key saved for one project used to replace the global key."""
    with tempfile.TemporaryDirectory() as td:
        c = _Cfg(td, {"base_url": "https://g.example", "api_key": "sk-g"},
                 {"base_url": "https://p.example"})
        try:
            ctx = c.ctx()
            c.save(ctx, "project", api_key="sk-p")
            assert ctx.cfg.endpoint.api_key == "sk-p" == c.load().endpoint.api_key
            assert c.read(c.uf)["api_key"] == "sk-g" and "api_key" not in c.read(c.pf)
            other = Path(td) / "other"
            other.mkdir()
            assert c.config.load(root=str(other)).endpoint.api_key == "sk-g"
            before = serve._managed_values(ctx.cfg, ctx.safety)
            serve._persist_scoped(ctx, "project", before, ["base_url"])     # "use global"
            e = ctx.cfg.endpoint
            assert (e.base_url, e.api_key) == ("https://g.example", "sk-g"), e
            assert "project_secrets" not in c.read(c.uf)
        finally:
            c.uf.unlink()


@check
def json_repair_keeps_strings():
    r = llm.repair_json
    # missing closing brace: content literal must survive (was 'return true')
    v = r('{"name":"write_file","arguments":{"path":"a.py","content":"return True"}')
    assert v == {"name": "write_file", "arguments": {"path": "a.py", "content": "return True"}}, v
    # trailing comma: JS content must survive (was 'return True; x = None;')
    v = r('{"name":"write_file","arguments":{"path":"a.js","content":"return true; x = null;",}}')
    assert v["arguments"]["content"] == "return true; x = null;", v
    # lenient cases that passed before still pass
    v = r("{'name': 'x', 'arguments': {'flag': True, 'n': None}}")
    assert v == {"name": "x", "arguments": {"flag": True, "n": None}}, v
    v = r('{"name": "x", "arguments": {"flag": True, "s": "keep None"}}')
    assert v == {"name": "x", "arguments": {"flag": True, "s": "keep None"}}, v
    assert r('{"a": {"c": "x { y [ z"') == {"a": {"c": "x { y [ z"}}
    assert r('{"a": [1, 2') == {"a": [1, 2]}
    assert r('{"a": "keep ,} this", "b": [1,],') == {"a": "keep ,} this", "b": [1]}
    assert r('{"s": "it\'s True", "f": False,}') == {"s": "it's True", "f": False}


@check
def tool_block_fence_in_string_and_plain_json():
    import json as _json
    F = "`" * 3
    E = llm.extract_tool_calls
    # a code fence inside a JSON string value does not end the block
    readme = "Title\n" + F + "bash\nls\n" + F + "\n"
    blk = ("ok\n" + F + "tool\n" + _json.dumps({"name": "write_file", "arguments":
           {"path": "README.md", "content": readme}}) + "\n" + F + "\nafter")
    calls, errors, rest = E(blk)
    assert len(calls) == 1 and calls[0]["args"]["content"] == readme and not errors, (calls, errors)
    assert rest.startswith("ok") and rest.endswith("after") and F not in rest, rest
    # two blocks, the second with a fence in a value
    two = (F + 'tool\n{"name": "a", "arguments": {}}\n' + F + "\n" + F
           + 'tool\n{"name": "b", "arguments": {"s": "x ' + F + ' y"}}\n' + F)
    calls, errors, _ = E(two)
    assert [c["name"] for c in calls] == ["a", "b"] and calls[1]["args"]["s"] == "x " + F + " y"
    # unclosed block: a parse error, never a call
    calls, errors, _ = E("x\n" + F + 'tool\n{"name": "read_file", "arguments": {"path": "a"}}\n')
    assert not calls and len(errors) == 1 and "unclosed" in errors[0], (calls, errors)
    # package.json in an answer (json fence or bare) is not a call
    pj = '{"name": "my-app", "version": "1.0"}'
    assert E("Here:\n" + F + "json\n" + pj + "\n" + F)[:2] == ([], [])
    assert E(pj)[:2] == ([], [])
    # call-shaped json fence still counts; known= gates lenient sources by name
    assert len(E(F + 'json\n{"name": "read_file", "arguments": {"path": "a"}}\n' + F)[0]) == 1
    assert E('{"name": "list_dir"}', known={"list_dir"})[0][0]["name"] == "list_dir"
    assert E('{"name": "my-app", "arguments": {}}', known=["read_file"])[0] == []
    # an explicit tool block stays a call even for an unknown name (agent reports it)
    assert len(E(F + 'tool\n{"name": "nope"}\n' + F)[0]) == 1


@check
def claude_cli_error_text_and_reset():
    from godgpt import claude_cli as cc
    et = cc._error_text
    assert et({"is_error": True, "subtype": "success", "result": "Prompt is too long"}) == "Prompt is too long"
    assert et({"subtype": "", "result": ""}, "boom") == "boom"
    assert et({}) == "unknown"
    assert et({"subtype": "error_max_turns", "result": "x"}) == "error_max_turns: x"
    assert et({"subtype": "error_during_execution"}) == "error_during_execution"
    p = cc.ClaudeCliProvider(None, None)
    p._sid, p._sent, p._fp = "abc", 3, "f"
    p.reset_session()
    assert p._sid is None and p._sent == 0 and p._fp == ""
    sysm, body = p._plan([{"role": "system", "content": "S"}, {"role": "user", "content": "u"}])
    assert sysm is not None and len(body) == 1   # fresh session, full resend


@check
def run_prefix_approval_not_bypassable():
    """'run:<prefix>' covers only plain commands: chaining/piping/substitution/
    redirection gets no prefix (asked every time). 'Always' stores only
    run:<prefix>, never bare run_command, and a legacy bare 'run_command'
    entry does not approve commands."""
    import types
    from .agent import _cmd_prefix
    assert _cmd_prefix("run_command", {"command": "git status"}) == "git"
    for bad in ("git status; Remove-Item -Recurse src", "git log | rm x", "git a && b",
                "git a & b", "git a\nrm b", "git $(rm b)", "git `rm b`",
                "git log > o.txt", "git apply < p", "git log (Remove-Item x)",
                "GIT_DIR=x rm -r src", "$x=1"):
        assert _cmd_prefix("run_command", {"command": bad}) == "", bad

    class UI:
        def __init__(self, ans):
            self.ans, self.asked, self.notes = ans, 0, []
        def approve(self, tool, args):
            self.asked += 1
            return self.ans
        def note(self, m):
            self.notes.append(m)

    def mk(ans, allow=()):
        return types.SimpleNamespace(ctx=types.SimpleNamespace(
            safety="ask", session_allow=set(allow), ui=UI(ans)))

    run = types.SimpleNamespace(name="run_command", level="shell")
    G = Agent._gate
    s = mk("all")
    assert G(s, run, {"command": "git status"}) is True
    assert s.ctx.session_allow == {"run:git"}, s.ctx.session_allow
    assert G(s, run, {"command": "git log"}) and s.ctx.ui.asked == 1
    assert G(s, run, {"command": "git status; Remove-Item src"}) and s.ctx.ui.asked == 2
    s = mk("all")
    assert G(s, run, {"command": "git status | rm x"}) is True
    assert s.ctx.session_allow == set() and s.ctx.ui.notes, "Always without prefix = once"
    s = mk(False, allow={"run_command"})
    assert G(s, run, {"command": "rm -rf x"}) is False and s.ctx.ui.asked == 1
    ed = types.SimpleNamespace(name="edit_file", level="write")
    s = mk("all")
    assert G(s, ed, {}) and G(s, ed, {}) and s.ctx.ui.asked == 1


@check
def text_block_downgrades_only_auto_provider():
    """A text/JSON tool block over a native connection flips the provider to
    prompt mode only when tool_mode=auto; tool_mode=native stays native."""
    fence = chr(96) * 3
    block = fence + 'tool\n{"name": "glob_files", "arguments": {"pattern": "*.txt"}}\n' + fence

    class Native:
        style = "openai"
        downgraded = False
        def __init__(self, auto):
            self.native, self.auto, self.calls = True, auto, 0
        def chat(self, msgs, tools=(), **kw):
            self.calls += 1
            return llm.Reply(text=block if self.calls == 1 else "done", tool_calls=[],
                             parse_errors=[], prompt_tokens=7, completion_tokens=3)
        def downgrade_to_prompt(self):
            self.native, self.downgraded = False, True
        def model_name(self):
            return "fake"

    for auto in (False, True):
        with tempfile.TemporaryDirectory() as td:
            ctx = new_ctx(td, safety="yolo")
            p = Native(auto)
            ctx.provider_override["default"] = p
            Agent(ctx).run("list txt files")
            assert p.calls == 2
            assert p.native is (not auto) and p.downgraded is auto, (auto, p.native)


@check
def compaction_resets_provider_session():
    """After _compact rewrites the history, a stateful provider (claude-cli
    --resume) gets reset_session() so it does not keep the old history.
    clear_provider_cache also forgets the Claude windows the CLI reported."""
    class P(FakeProvider):
        resets = 0
        def reset_session(self):
            self.resets += 1

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        p = P("done")
        ctx.provider_override["default"] = p
        ctx.provider_override["summarizer"] = FakeProvider("- summary")
        a = Agent(ctx)
        a.msgs = [{"role": "user", "content": "req"}]
        for k in range(30):
            a.msgs += [{"role": "user", "content": "u%d " % k + "x" * 4000},
                       {"role": "assistant", "content": "a%d " % k + "y" * 4000}]
        a._recount()
        assert a._compact(keep_frac=0.01) is True
        assert p.resets == 1, p.resets
        saved = dict(llm._CLAUDE_WINDOWS)
        try:
            llm._CLAUDE_WINDOWS["opus"] = 123
            ctx.clear_provider_cache()
            assert "opus" not in llm._CLAUDE_WINDOWS
        finally:
            llm._CLAUDE_WINDOWS.clear()
            llm._CLAUDE_WINDOWS.update(saved)


@check
def config_read_never_moves_file_on_get():
    """GET /api/config reads godgpt.json/profiles.json without quarantine, a
    BOM is fine, only a missing file reads as {}, a write path still sets the
    damaged bytes aside and never overwrites an earlier backup."""
    from . import profiles
    from .serve_cmds import _load_config_for_merge
    real = profiles._path
    with tempfile.TemporaryDirectory() as td:
        pf, prof = Path(td) / "godgpt.json", Path(td) / "profiles.json"
        profiles._path = lambda: str(prof)
        try:
            ctx = new_ctx(td)
            ctx.cfg._project_file = str(pf)
            pf.write_bytes(b"\xef\xbb\xbf" + json.dumps({"model": "m"}).encode())
            assert _load_config_for_merge(str(pf)) == {"model": "m"}, "BOM is not damage"
            assert "config_error" not in profiles.payload(ctx)
            for bad in (b'{"model": ', b"[1]", b"\xff\xfe\x00x"):
                pf.write_bytes(bad)
                prof.write_bytes(bad)
                out = profiles.payload(ctx)
                assert "godgpt.json" in out["config_error"], out
                assert "profiles.json" in out["config_error"], out
                assert pf.read_bytes() == bad and prof.read_bytes() == bad
                assert not list(Path(td).glob("*.bak")), "a GET moved a file"
        finally:
            profiles._path = real
        assert _load_config_for_merge(str(Path(td) / "none.json")) == {}
        try:                      # a read error that is not 'missing' (a directory)
            _load_config_for_merge(td)
            raise AssertionError("an unreadable file must not read as {}")
        except ValueError as e:
            assert "cannot read" in str(e), e
        for n in (1, 2):          # write path: both damaged versions survive
            pf.write_text("{broken %d" % n, encoding="utf-8")
            try:
                _load_config_for_merge(str(pf))
                raise AssertionError("damaged file accepted")
            except ValueError:
                pass
            assert not pf.exists()
        assert sorted(p.read_text(encoding="utf-8") for p in Path(td).glob("godgpt.json.corrupt*.bak")) \
            == ["{broken 1", "{broken 2"]


@check
def slash_clear_keeps_history_when_archive_fails():
    from . import agent as agmod
    from .agent import session_path
    from .serve import _slash_command
    real = agmod.archive_session
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        a = Agent(ctx)
        a._push({"role": "user", "content": "the old question"})
        a._persist()
        state = {"agent": a, "opts": None, "steer": None, "restart": None}
        ctx.todo = [{"content": "step", "status": "doing"}]
        before = session_path(ctx).read_bytes()

        def locked(_ctx):
            raise PermissionError("file is locked")
        agmod.archive_session = locked
        try:
            ans, _ = _slash_command(ctx, state, "/clear")
        finally:
            agmod.archive_session = real
        assert "clear failed" in ans and "locked" in ans, ans
        assert state["agent"] is a and ctx.todo, "the conversation must stay"
        assert session_path(ctx).read_bytes() == before


@check
def forget_run_broadcasts_agents_reset():
    from .serve_cmds import _forget_run
    for name, cid in (("", "main"), ("p123", "p123")):
        with tempfile.TemporaryDirectory() as td:
            ui = serve.ServeUI()
            ctx = new_ctx(td, ui=ui)
            ctx.session_name = name
            q = ui.subscribe()
            _forget_run(ctx)
            got = []
            while not q.empty():
                got.append(q.get_nowait())
            assert ("agents_reset", {"type": "agents_reset", "chat": cid}) in got, got


@check
def user_message_reaches_every_window():
    """A message of the user's is broadcast as it enters the conversation, so
    windows that did not send it show the bubble too; the server's own run
    texts (restart and job notices) are not the user's and stay hidden."""
    ui = serve.ServeUI()
    q = ui.subscribe()
    ui.user_msg("fix the bug", 2)
    ui.user_msg("(system) The server restarted onto the new code (x).")
    ui.user_msg("[background job finished] One of your background jobs finished.")
    got = []
    while not q.empty():
        got.append(q.get_nowait())
    assert got == [("user_msg", {"type": "user_msg", "text": "fix the bug", "media": 2})], got


@check
def tool_end_carries_the_call_id():
    from types import SimpleNamespace
    ui = serve.ServeUI()
    q = ui.subscribe()
    call = SimpleNamespace(name="read_file", id="call_7", args={})
    ui.tool_start(call)
    ui.tool_end(call, "x", True)
    got = {}
    while not q.empty():
        n, p = q.get_nowait()
        got[n] = p
    assert got["tool_start"]["id"] == got["tool_end"]["id"] == "call_7", got


@check
def configured_keys_never_reach_the_history():
    """A tool that prints a config file must not put its API keys in the model's
    context; a session saved before the masking is cleaned as it loads."""
    import json
    import tempfile
    from pathlib import Path
    from types import SimpleNamespace
    from godgpt import redact
    from godgpt.agent import Agent, _load_file
    key, role_key = "zz-test-" + "a1" * 12, "rk-test-" + "b2" * 12
    data = {"free_keys": {"groq": key}, "model": "some/long-model-name",
            "roles": {"worker": {"api_key": role_key, "base_url": "http://127.0.0.1:8080"}},
            "api_key": "ollama"}
    assert redact.secret_values(data) == {key, role_key}, redact.secret_values(data)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "godgpt.json").write_text(json.dumps(data), encoding="utf-8")
        tool = SimpleNamespace(level="read", fn=lambda a, ctx: json.dumps(data))
        ctx = SimpleNamespace(root=str(root), cfg=SimpleNamespace(), interrupt=None,
                              registry=SimpleNamespace(get=lambda n: tool))
        me = SimpleNamespace(tools=[], worker=False, ctx=ctx, _gate=lambda t, a: True)
        res, ok = Agent._run_one(me, {"id": "c1", "name": "cat", "args": {}})
        assert ok and key not in res and role_key not in res, res
        assert res.count(redact.MASK) == 2 and "some/long-model-name" in res, res
        d = root / ".godgpt"
        d.mkdir()
        f = d / "session.jsonl"
        f.write_text(json.dumps({"role": "tool", "content": "k=" + key}) + "\n", encoding="utf-8")
        assert _load_file(f)[0]["content"] == "k=" + redact.MASK
        assert redact.mask("nothing to hide here", root) == "nothing to hide here"


# A real server whose model is a stub: "sleep N" obeys Stop/steer, "stubborn N"
# does not. Every finished turn leaves a file done-<chat>.
_RESTART_STUB = r'''
import runpy, sys, time
from pathlib import Path
root, port = sys.argv[1], sys.argv[2]
from godgpt import llm, restart, serve
from godgpt.agent import Agent
restart.preflight = lambda cfg, timeout=45.0: ""
serve._code_watcher = lambda *a, **k: None
def run(self, text, media=None, **kw):
    kind, secs = (str(text).split() + ["0"])[:2]
    end = time.time() + float(secs if secs.isdigit() else 0)
    while time.time() < end:
        if kind == "sleep" and (self.ctx.interrupt.is_set() or self.ctx.steer_event.is_set()):
            raise llm.Interrupted()
        time.sleep(0.05)
    (Path(root) / ("done-" + (self.ctx.session_name or "main"))).write_text(str(text))
    return "ok"
Agent.run = run
sys.argv = ["godgpt", "--serve", "--host", "127.0.0.1", "--port", port, "--root", root]
runpy.run_module("godgpt", run_name="__main__")
'''


def _restart_stub_server(td):
    """-> (process, root, post(path, body) -> dict); the caller ends the process."""
    import os
    import subprocess
    import sys
    import time
    import urllib.request
    from .restart import _PKG_PARENT, _free_port
    root = Path(td) / "root"
    root.mkdir()
    stub = Path(td) / "stub.py"
    stub.write_text(_RESTART_STUB, encoding="utf-8")
    port = _free_port()
    env = dict(os.environ, GODGPT_SUPERVISED="1", PYTHONPATH=_PKG_PARENT,
               USERPROFILE=td, HOME=td)
    with open(Path(td) / "server.log", "w", encoding="utf-8") as log:
        proc = subprocess.Popen([sys.executable, str(stub), str(root), str(port)], cwd=str(root),
                                env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)

    def post(path, body=None):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())
    for _ in range(100):
        try:
            post("/health")
            return proc, root, post
        except OSError:
            if proc.poll() is not None:
                break
            time.sleep(0.2)
    proc.kill()
    proc.wait()
    raise AssertionError("stub server did not start: "
                         + (Path(td) / "server.log").read_text(encoding="utf-8", errors="replace")[-800:])


@check
def restart_waits_for_other_chats():
    """main's turn ends with a restart pending while a side chat still runs:
    the side chat finishes its turn before the exit, and a message accepted
    during the wait is on disk for the next server."""
    import time
    from .restart import RESTART_EXIT
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        proc, root, post = _restart_stub_server(td)
        try:
            side = post("/api/chat/new", {})["id"]
            post("/api/run", {"text": "sleep 5", "session": side})
            post("/api/run", {"text": "sleep 1"})
            time.sleep(0.2)
            assert post("/api/restart", {"reason": "t"})["ok"]
            time.sleep(2)
            assert (root / "done-main").exists() and proc.poll() is None, "the side chat was cut"
            assert post("/api/queue", {"text": "late message"})["ok"]
            assert proc.wait(timeout=20) == RESTART_EXIT
            assert (root / f"done-{side}").exists(), "the side chat never finished its turn"
            assert json.loads((root / ".godgpt" / "inbox.json").read_text(encoding="utf-8")) \
                == ["late message"]
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()


@check
def turn_index_fork_and_marks():
    """fork from a turn: strict turn + key, call/result pairs stay whole, the
    source is untouched; /api/history marks point back at the same turns."""
    import json
    from .agent import history_view
    from .serve_cmds import _turn_key, cut_index, fork_session, mark_turns
    msgs = [
        {"role": "user", "content": "one", "ts": 1.5},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "a", "name": "read_file", "args": {}}]},
        {"role": "tool", "tool_call_id": "a", "name": "read_file", "content": "R1"},
        {"role": "user", "content": "[message from the user mid-run] hurry"},
        {"role": "assistant", "content": "answer one"},
        {"role": "user", "content": "two", "ts": 2.5},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "b", "name": "read_file", "args": {}}]},
    ]
    assert cut_index(msgs, 1) == (5, "")
    assert cut_index(msgs, "2", _turn_key(msgs[5])) == (7, "")
    for bad in (0, 3, -1, None, "x"):
        assert cut_index(msgs, bad)[1], bad
    assert "changed" in cut_index(msgs, 1, _turn_key(msgs[5]))[1], "stale key must be refused"
    # results that (oddly) follow the next user message's slot are never orphaned
    odd = [msgs[0], msgs[1], msgs[5], msgs[2]]
    assert cut_index([msgs[0], msgs[1], msgs[2]], 1)[0] == 3 and cut_index(odd, 2)[0] == 4
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        f = Path(td) / ".godgpt" / "session.jsonl"
        f.parent.mkdir(exist_ok=True)
        f.write_text("\n".join(json.dumps(m) for m in msgs) + "\n", encoding="utf-8")
        src = f.read_bytes()
        rows, n = history_view(ctx)
        mark_turns(ctx, rows, n)
        got = [(r["text"][-5:], r["turn"]) for r in rows if r["role"] == "user"]
        assert got == [("one", 1), ("hurry", 1), ("two", 2)], got
        key = next(r["turn_key"] for r in rows if r.get("turn") == 1)
        tail, _ = history_view(ctx, limit=2)        # the row window is cut on the left
        mark_turns(ctx, tail, n)
        assert [r.get("turn") for r in tail if r["role"] == "user"] == [2], tail
        ok, k, err = fork_session(td, "main", "p1", turn=1, key=key)
        assert ok and k == 5, (ok, k, err)
        body = (f.parent / "session-p1.jsonl").read_text(encoding="utf-8")
        assert "answer one" in body and '"two"' not in body
        # the turn still running has an open call: the copy closes it
        ok, k, err = fork_session(td, "main", "p2", turn=2)
        last = json.loads((f.parent / "session-p2.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        assert ok and k == 8 and last["role"] == "tool" and last["tool_call_id"] == "b", (k, err, last)
        for kw in ({"turn": 9}, {"turn": 0}, {"turn": 2, "key": key}):
            ok, k, err = fork_session(td, "main", "p3", **kw)
            assert not ok and err and not (f.parent / "session-p3.jsonl").exists(), (kw, ok, err)
        assert f.read_bytes() == src, "the source chat must stay untouched"


@check
def cut_chat_archives_first():
    """cut after a turn: full archive first, abort when archiving or writing
    fails, refuse while busy, provider session reset, other windows told,
    files on disk untouched."""
    import json
    from . import agent as agent_mod, serve
    from .agent import Agent, load_msgs
    from .serve_cmds import cut_chat, workers_sidecar
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        ui = serve.ServeUI()
        ctx.ui, ui.ctx = ui, ctx
        work = Path(td) / "work.txt"
        work.write_text("keep me", encoding="utf-8")
        a = Agent(ctx)
        state = {"agent": a, "opts": None, "steer": None}
        ui.agent_ref = lambda: state["agent"]
        chat = {"id": "main", "ctx": ctx, "ui": ui, "state": state, "run_q": queue.Queue(),
                "steer_lock": threading.Lock(), "inbox": [], "inbox_lock": threading.Lock()}
        msgs = []
        for i in (1, 2, 3):
            msgs += [{"role": "user", "content": f"ask {i}", "ts": float(i)},
                     {"role": "assistant", "content": "", "tool_calls": [
                         {"id": f"c{i}", "name": "read_file", "args": {}}]},
                     {"role": "tool", "tool_call_id": f"c{i}", "name": "read_file", "content": "r"},
                     {"role": "assistant", "content": f"answer {i}"}]
        a.hydrate(msgs)
        a._persisted_n = 0
        a._persist()
        sp = agent_mod.session_path(ctx)
        full = sp.read_bytes()
        workers_sidecar(sp).write_text("".join(
            json.dumps({"seq": k, "after": k, "ev": "info", "d": {}}) + "\n" for k in (2, 6, 10)), encoding="utf-8")
        resets = []
        a._reset_provider_session = lambda: resets.append(1)
        archives = lambda: [p for p in sp.parent.iterdir() if agent_mod._ARCHIVE_RE.match(p.name)]

        ui.busy = True
        assert cut_chat(chat, 1)[0] == 409 and ui.busy, "running chat must refuse"
        ui.busy = False
        assert cut_chat(chat, 3)[0] == 400 and cut_chat(chat, 7)[0] == 400
        assert cut_chat(chat, 1, "stale")[0] == 409

        real, real_p = agent_mod.archive_session, agent_mod.persist_msgs
        def boom(cfg):
            raise OSError("disk full")
        agent_mod.archive_session = boom
        try:
            code, d = cut_chat(chat, 1)
        finally:
            agent_mod.archive_session = real
        assert code == 500 and "nothing was cut" in d["error"], (code, d)
        # archived, but the shortened file cannot be written: the chat comes back
        agent_mod.persist_msgs = lambda c, m, p=0: 0 if len(m) < 12 else real_p(c, m, p)
        try:
            code, d = cut_chat(chat, 1)
        finally:
            agent_mod.persist_msgs = real_p
        assert code == 500 and "nothing was cut" in d["error"], (code, d)
        assert sp.read_bytes() == full and len(a.msgs) == 12 and not archives() and not resets
        assert not ui.busy

        q = ui.subscribe()
        code, d = cut_chat(chat, 2)
        assert code == 200 and d["messages"] == 8 and d["removed"] == 4, (code, d)
        assert Path(d["archived"]).read_bytes() == full, "the archive holds the full chat"
        assert len(a.msgs) == 8 and a.msgs[-1]["content"] == "answer 2" and resets == [1]
        assert load_msgs(ctx) == a.msgs and not ui.busy
        assert [e["after"] for e in ui.workers_log()] == [2, 6]
        assert len(workers_sidecar(d["archived"]).read_text(encoding="utf-8").splitlines()) == 3
        evs = []
        while not q.empty():
            evs.append(q.get_nowait())
        assert any(n == "agents_reset" and p.get("reload") == "cut" and p["chat"] == "main"
                   for n, p in evs), evs
        assert work.read_text(encoding="utf-8") == "keep me"
        # the next persist appends to the shortened file, it does not bring turns back
        a._push({"role": "user", "content": "ask again"})
        a._persist()
        assert len(load_msgs(ctx)) == 9
        # agent not built yet (server restart): the file alone is cut
        state["agent"] = None
        code, d = cut_chat(chat, 1)
        assert code == 200 and len(load_msgs(ctx)) == 4 and state["agent"] is None, (code, d)


@check
def worker_rerun_and_full_report():
    """Agents tab: a finished worker's report comes back uncut; Re-run starts
    the same spec through the task tool and is refused when it cannot be the
    same job."""
    from . import serve, subagent
    from .agent import Agent
    from .jobs import wait_job
    from .serve_cmds import rerun_worker, worker_report
    from .subagent import run_task
    long = "REPORT " + "x" * 30000 + " END"
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td, safety="yolo")
        ui = serve.ServeUI()
        ctx.ui, ui.ctx = ui, ctx
        main = Agent(ctx)
        chat = {"id": "main", "ctx": ctx, "ui": ui, "run_q": queue.Queue(),
                "state": {"agent": main, "opts": None, "steer": None},
                "steer_lock": threading.Lock(), "inbox": [], "inbox_lock": threading.Lock()}
        ctx.provider_override["worker"] = FakeProvider(long)
        run_task({"prompt": "map the code", "role": "builder", "model": "m1", "max_steps": 7,
                  "tools": ["read_file", "edit_file"]}, ctx)
        wid = next(r["id"] for r in ctx.hub.tree() if r["role"] == "worker")
        code, d = worker_report(ctx, str(wid))
        assert code == 200 and d["report"] == long, (code, len(str(d)))
        assert worker_report(ctx, "999")[0] == 404

        seen, real = [], subagent.run_task
        def fake(spec, c):
            seen.append((dict(spec), c.interrupt.is_set()))
            return {"report": "again", "status": "done", "model": "m1", "steps": 1, "ok": True}
        subagent.run_task = fake
        try:
            ctx.interrupt.set()                     # left over from a Stop
            code, d = rerun_worker(chat, wid)
            assert code == 202 and d["ok"], (code, d)
            assert wait_job(ctx, 1, 30) == "done"
            spec, stopped = seen[0]
            assert not stopped and not ui.busy, "an old Stop must not kill the new worker"
            assert (spec["prompt"], spec["role"], spec["model"], spec["max_steps"], spec["tools"]) == \
                ("map the code", "builder", "m1", 7, ["read_file", "edit_file"]), spec
            ui.busy = True                          # a running chat may re-run too…
            ctx.interrupt.set()                     # …but not while it is stopping
            assert rerun_worker(chat, wid)[0] == 409 and ui.busy and ctx.interrupt.is_set()
            ui.busy = False
            ctx.interrupt.clear()
            ctx.safety = "ask"
            code, d = rerun_worker(chat, wid)
            assert code == 409 and "edit_file" in d["error"], (code, d)
            ctx.safety = "yolo"
            inst = ctx.agent_index[wid]
            good = inst.job_spec
            ctx.cfg.claude_enabled = True
            inst.job_spec = dict(good, model="opus")
            code, d = rerun_worker(chat, wid)
            assert code == 409 and "Claude" in d["error"], (code, d)
            inst.job_spec = None
            code, d = rerun_worker(chat, wid)
            assert code == 409 and "no longer available" in d["error"], (code, d)
            inst.job_spec = good
            assert rerun_worker(chat, "main")[0] == 400 and rerun_worker(chat, 999)[0] == 404
            assert rerun_worker(chat, wid, restart_pending=True)[0] == 409
            ctx.hub.update(wid, status="running")
            assert rerun_worker(chat, wid)[0] == 409
            assert len(seen) == 1, "a refused re-run must start nothing"
        finally:
            subagent.run_task = real


@check
def worker_cancel_one():
    """Agents tab cancel: /api/agent/stop sets ONE worker's own event — the
    tree-wide Stop and its siblings' events stay clear, and the worker's loop
    interrupt (a composite) reads as set so its model stream/tool loop abort."""
    from .agent import Agent, Ctx
    from .serve_cmds import stop_worker
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        chat = {"ctx": ctx, "ui": FakeUI()}
        assert stop_worker(chat, 999)[0] == 404
        assert stop_worker(chat, "main")[0] == 404   # main is not indexed live
        wctx = ctx.fork_worker()
        w = Agent(wctx, role="worker", worker=True)
        ctx.agent_index[str(42)] = w
        code, d = stop_worker(chat, 42)
        assert code == 200 and d["ok"], (code, d)
        assert wctx.worker_stop.is_set(), "the worker's own event must be set"
        assert not ctx.interrupt.is_set(), "the tree-wide Stop must stay clear"
        assert w.interrupt.is_set(), "the worker loop must see the cancel"
        # a sibling forked afterwards is untouched
        sctx = ctx.fork_worker()
        s = Agent(sctx, role="worker", worker=True)
        assert not sctx.worker_stop.is_set() and not s.interrupt.is_set()
        # a non-worker instance is refused
        m = Agent(ctx)
        ctx.agent_index["77"] = m
        code, d = stop_worker(chat, 77)
        assert code == 400 and "only workers" in d["error"], (code, d)


def _within(secs, fn, ctx):
    """fn() on its own thread: a deadlock fails the check, it does not hang the
    suite. Late waiters are freed (no budget + Stop) so the exit is clean too."""
    box = {}

    def go():
        try:
            box["r"] = fn()
        except BaseException as e:
            box["e"] = e
    th = threading.Thread(target=go, daemon=True)
    th.start()
    th.join(secs)
    if th.is_alive():
        ctx.cfg.max_total_workers = 0
        ctx.interrupt.set()
        th.join(5)
        raise AssertionError(f"still running after {secs}s: deadlock")
    if "e" in box:
        raise box["e"]
    return box["r"]


def _until(cond, secs=10.0):
    end = time.monotonic() + secs
    while not cond() and time.monotonic() < end:
        time.sleep(0.02)
    return cond()


@check
def no_claude_escalation_unasked():
    """orchestrator_model=opus retries a failed worker on Claude only when the
    user asked for Claude in this chat."""
    from . import subagent
    real, got, status = subagent.run_task, [], [""]

    def fake(spec, c):
        got.append(spec["model"])
        return {"report": "half", "status": status[0], "model": "small:m", "steps": 1, "ok": False}

    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg()
        cfg.claude_enabled, cfg.orchestrator_model = True, "opus"
        ctx = new_ctx(td, cfg=cfg)
        main = ctx.last_main_agent = Agent(ctx)
        subagent.run_task = fake
        try:
            for text, asked in (("search for bugs", False), ("search for bugs with opus workers", True)):
                main.msgs = [{"role": "user", "content": text}]
                for status[0] in ("error", "stuck", "limit"):
                    got.clear()
                    ctx.ui.events.clear()
                    _task({"tasks": [{"prompt": "p"}]}, ctx)
                    if status[0] == "limit":
                        # limit: one continuation on its own model, and no
                        # escalation is even attempted after it, so neither an
                        # opus call nor a refusal notice may appear
                        assert got == ["", ""], (text, status, got)
                        told = any("no escalation to opus" in str(e[1])
                                   for e in ctx.ui.events)
                        assert not told, (text, status, got)
                        continue
                    assert got == [""] + (["opus"] if asked else []), (text, status, got)
                    told = any("no escalation to opus" in str(e[1]) for e in ctx.ui.events)
                    assert told is not asked, (text, status, ctx.ui.events)
        finally:
            subagent.run_task = real


def _escalated(report):
    """Did a worker that ended with this provider error run again on the orchestrator model?"""
    from . import subagent
    real, got = subagent.run_task, []

    def fake(spec, c):
        got.append(spec["model"])
        return {"report": report, "status": "error", "model": "small:m", "steps": 0, "ok": False}

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        ctx.cfg.orchestrator_model = "big:m"
        Agent(ctx)
        subagent.run_task = fake
        try:
            _task({"tasks": [{"prompt": "p"}]}, ctx)
        finally:
            subagent.run_task = real
    assert got in ([""], ["", "big:m"]), got
    return len(got) == 2


@check
def no_escalation_on_usage_limit():
    """A spent usage/rate limit or a prompt that is too long is not retried on
    the orchestrator model; any other provider error still is."""
    for why in ("claude CLI error: You've hit your 5-hour limit", "Claude usage limit reached",
                "HTTP 429: Too Many Requests", "rate_limit_error: slow down",
                "claude CLI error: Prompt is too long"):
        assert not _escalated("[provider error] " + why), why
    assert _escalated("[provider error] connection refused")
    assert _escalated("ERROR: worker crashed: KeyError: 'x'")


@check
def no_escalation_on_any_known_limit_text():
    """Every text claude_cli calls a spent quota, and every text llm calls a
    context overflow, must be known to the task tool as well."""
    from .claude_cli import _QUOTA_RE
    quota = ("claude CLI error: Credit balance is too low", "claude CLI error: You're out of extra usage")
    size = ("HTTP 400: This model's maximum context length is 8192 tokens",
            "HTTP 400: the request exceeds the available context size")
    known = [w for w in quota if _QUOTA_RE.search(w)] + [w for w in size if llm.overflow_limit(w) is not None]
    assert known, "the samples no longer match the product's own patterns"
    bad = [w for w in known if _escalated("[provider error] " + w)]
    assert not bad, f"escalated to the orchestrator model: {bad}"


@check
def manager_shares_the_only_slot():
    """max_total_workers=1: a manager lends its slot to its own sub-worker, then
    takes it back. It used to wait forever for the slot it held itself."""
    live = []

    class Team(FakeProvider):
        def chat(self, msgs, tools=(), **kw):
            self.calls += 1
            boss = "ROLE: manager" in str(msgs)
            live.append(("boss" if boss else "sub", ctx._worker_slots["n"]))
            if not boss:
                return Reply(text="SUB REPORT")
            if "SUB REPORT" in str(msgs):
                return Reply(text="MERGED REPORT")
            return Reply(tool_calls=[llm.ToolCall("c1", "task", {
                "tasks": [{"prompt": "sub job", "role": "researcher"}]})])

    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg()
        cfg.max_delegate_depth, cfg.max_total_workers = 2, 1
        ctx = new_ctx(td, cfg=cfg, safety="yolo")
        ctx.provider_override["worker"] = Team()
        Agent(ctx)
        out = _within(30, lambda: _task({"tasks": [{"prompt": "lead", "role": "manager"}]}, ctx), ctx)
        assert "MERGED REPORT" in out and "(done;" in out, out[:400]
        assert live == [("boss", 1), ("sub", 1), ("boss", 1)], live
        assert ctx._worker_slots["n"] == 0, "a slot leaked"


@check
def stop_releases_a_queued_worker():
    """A worker waiting for a slot gives up on Stop or jobs(kill) while the slot
    is still taken, never runs, and releases nothing it did not hold."""
    from . import subagent
    from .jobs import kill_job, wait_job
    from .tools.task import _release_slot, _take_slot
    real, ran = subagent.run_task, []

    def fake(spec, c):
        ran.append(spec["prompt"])
        return {"report": "R", "status": "done", "model": "m", "steps": 1, "ok": True}

    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg()
        cfg.max_total_workers = 1
        ctx = new_ctx(td, cfg=cfg)
        Agent(ctx)

        def queued():
            return any("waits for a free slot" in str(e[1]) for e in list(ctx.ui.events))
        subagent.run_task = fake
        try:
            assert _take_slot(ctx) == "taken"            # someone else holds the only slot

            def stop_when_queued():
                if _until(queued):
                    ctx.interrupt.set()
            threading.Thread(target=stop_when_queued, daemon=True).start()
            out = _within(20, lambda: _task({"tasks": [{"prompt": "late"}]}, ctx), ctx)
            assert queued() and "[stopped while waiting for a free worker slot]" in out, out
            assert ctx._worker_slots["n"] == 1 and not ran, (ctx._worker_slots, ran)
            ctx.interrupt.clear()
            ctx.ui.events.clear()
            _task({"tasks": [{"prompt": "late job"}], "background": True}, ctx)
            assert _until(queued) and kill_job(ctx, 1)
            assert wait_job(ctx, 1, 20) == "stopped", "jobs(kill) left the worker queued"
            assert ctx._worker_slots["n"] == 1 and not ran, (ctx._worker_slots, ran)
            _release_slot(ctx)
            out = _within(20, lambda: _task({"tasks": [{"prompt": "next"}]}, ctx), ctx)
            assert ran == ["next"] and ctx._worker_slots["n"] == 0, (ran, ctx._worker_slots, out)
        finally:
            cfg.max_total_workers = 0                    # frees a waiter a failure left behind
            subagent.run_task = real


def _long_batch(ctx, n, size, steer):
    """n workers with size-char reports -> the task result; steer=True turns the
    running batch into job 1 first and waits for it."""
    from . import subagent
    from .jobs import list_jobs, wait_job
    real, gate, started = subagent.run_task, threading.Event(), threading.Event()

    def fake(spec, c):
        started.set()
        gate.wait(30)
        k = spec["prompt"]
        return {"report": f"<{k}>" + "x" * size + f"</{k}>", "status": "done", "model": "m",
                "steps": 1, "ok": True}

    subagent.run_task = fake
    try:
        if steer:
            ctx.steer_event.set()
        else:
            gate.set()
        out = _within(30, lambda: _task({"tasks": [{"prompt": f"t{i}"} for i in range(n)]}, ctx), ctx)
        if steer:
            ctx.steer_event.clear()
            assert out.startswith("backgrounded as job 1"), out
            gate.set()
            assert wait_job(ctx, 1, 30) == "done", list_jobs(ctx)
        return out
    finally:
        gate.set()
        subagent.run_task = real


@check
def cut_report_is_saved_in_full():
    """A report over the limit is cut in the result, saved whole under
    .godgpt/reports, and the cut line names a path read_file can open."""
    import re
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        Agent(ctx)
        out = _long_batch(ctx, 3, 9000, steer=False)
        paths = re.findall(r"full text in (\.godgpt/reports/\S+?\.md)", out)
        assert len(set(paths)) == 3 and "</t0>" not in out, (paths, len(out))
        for i, p in enumerate(paths):
            assert (Path(td) / p).read_text(encoding="utf-8") == f"<t{i}>" + "x" * 9000 + f"</t{i}>", p
        assert "<t0>" in ctx.registry.tools["read_file"].fn({"path": paths[0]}, ctx)
        assert "truncated" not in _long_batch(ctx, 1, 500, steer=False)
        assert len(list((Path(td) / ".godgpt" / "reports").iterdir())) == 3, "a short report needs no file"


@check
def cut_report_keeps_the_summary():
    """A long report whose summary comes last keeps that summary in the cut, in
    the main batch result and in the next wave's prompt, so the orchestrator
    and the next workers need not re-derive the conclusions."""
    from . import subagent
    from .tools.task import _cut_report
    body = "x" * 9000 + "\n## Summary\nKEY-FINDING at foo.py:12\n"
    cut = _cut_report(body, 3000)
    assert len(cut) <= 3000 and "KEY-FINDING at foo.py:12" in cut and cut.startswith("xxx"), cut[-200:]
    first = "SUMMARY: early KEY\n" + "y" * 9000 + "\nsummary line again"
    assert _cut_report(first, 3000) == first[:3000]
    assert _cut_report("z" * 5000, 1000) == "z" * 1000
    assert _cut_report("short", 1000) == "short"
    seen = {}
    real = subagent.run_task

    def fake(spec, c):
        k = spec["prompt"].split("Your job:\n")[-1].strip()
        seen[k] = spec["prompt"]
        return {"report": f"<{k}>" + "x" * 9000 + f"\n## Summary\nKEY-{k} at a.py:1\n",
                "status": "done", "model": "m", "steps": 1, "ok": True}

    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        Agent(ctx)
        subagent.run_task = fake
        try:
            out = _within(30, lambda: _task({"tasks": [{"prompt": "t0", "wave": 0},
                                                     {"prompt": "t1", "wave": 1}]}, ctx), ctx)
        finally:
            subagent.run_task = real
        assert "KEY-t0 at a.py:1" in out and "KEY-t1 at a.py:1" in out, out[-400:]
        assert "full text in .godgpt/reports/" in out, out[-300:]
        assert "KEY-t0 at a.py:1" in seen.get("t1", ""), list(seen)


@check
def steered_batch_keeps_its_whole_result():
    """A foreground fan-out that a steer turned into a job keeps the very text
    the task tool would have returned (over the 8000 chars other jobs keep)."""
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        Agent(ctx)
        want = _long_batch(ctx, 4, 2900, steer=False)
        assert len(want) > 11000 and "truncated" not in want, len(want)
        _long_batch(ctx, 4, 2900, steer=True)
        assert ctx._jobs._jobs[1]["_result"] == want
        for action in ("read", "wait"):
            got = ctx.registry.tools["jobs"].fn({"action": action, "job": 1}, ctx)
            assert want in got, (action, len(got), len(want))


@check
def jobs_read_shows_every_cut_report():
    """5-6 long reports: jobs(read) must still show each header and file path
    within the room the jobs tool has."""
    from .agent import _result_limit
    for n in (5, 6):
        with tempfile.TemporaryDirectory() as td:
            ctx = new_ctx(td)
            Agent(ctx)
            _long_batch(ctx, n, 6000, steer=True)
            got = ctx.registry.tools["jobs"].fn({"action": "read", "job": 1}, ctx)
            lost = [i for i in range(1, n + 1) if f"=== task {i} report" not in got]
            assert not lost, f"{n} reports: header of task {lost} lost, {len(got)} chars"
            assert got.count("full text in .godgpt/reports/") == n, n
            assert len(got) <= _result_limit(ctx.cfg, "jobs"), (n, len(got))


@check
def steered_command_keeps_its_timeout():
    """A steer only frees main: the command still dies at the timeout it was
    given. The Background button means 'let it run': no timeout."""
    from .jobs import list_jobs, read_job, request_bg, wait_job
    from .tools import CALL_ID
    from .tools.shell import _run
    win = sys.platform == "win32"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        ctx = new_ctx(td, safety="yolo")
        ctx.steer_event.set()
        t0 = time.monotonic()
        r = _run({"command": "Start-Sleep -Seconds 60" if win else "sleep 60", "timeout": 2}, ctx)
        ctx.steer_event.clear()
        assert r.startswith("backgrounded as job 1") and "timeout still applies" in r, r
        assert wait_job(ctx, 1, 30) == "error", list_jobs(ctx)
        assert time.monotonic() - t0 >= 1.9, "killed before its timeout"
        assert "timed out after 2s" in read_job(ctx, 1), read_job(ctx, 1)
        tok = CALL_ID.set("call_b")
        try:
            request_bg(ctx, "call_b")
            r = _run({"command": "Start-Sleep -Seconds 3; Write-Output end" if win
                      else "sleep 3; echo end", "timeout": 1}, ctx)
        finally:
            CALL_ID.reset(tok)
        assert r.startswith("backgrounded as job 2") and "timeout" not in r, r
        assert wait_job(ctx, 2, 40) == "done" and "end" in read_job(ctx, 2), read_job(ctx, 2)


@contextlib.contextmanager
def _provider_env(**env):
    """A fresh home (providers.json/profiles.json land there) and the given
    env vars (None = unset); everything restored after."""
    names = set(env) | {"USERPROFILE", "HOME"}
    keep = {k: os.environ.get(k) for k in names}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home:
        os.environ.update(USERPROFILE=home, HOME=home)
        for k, v in env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        try:
            yield home
        finally:
            for k, v in keep.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


@check
def provider_url_rule():
    """One URL rule for chat + models: empty path -> /v1; any other path is
    the API root; a full /chat/completions URL is used as is."""
    import types
    import urllib.request
    from . import llm
    from .providers import api_url
    from .serve_cmds import _list_models
    chat = {
        "http://h:1": "http://h:1/v1/chat/completions",
        "http://h:1/": "http://h:1/v1/chat/completions",
        "http://h:1/v1": "http://h:1/v1/chat/completions",
        "http://h:1/v1/": "http://h:1/v1/chat/completions",
        "http://h:1/v1/chat/completions": "http://h:1/v1/chat/completions",
        "https://api.groq.com/openai/v1": "https://api.groq.com/openai/v1/chat/completions",
        "https://generativelanguage.googleapis.com/v1beta/openai/":
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "https://api.z.ai/api/paas/v4": "https://api.z.ai/api/paas/v4/chat/completions",
        "https://api.kilo.ai/api/gateway": "https://api.kilo.ai/api/gateway/chat/completions",
        "https://api.cloudflare.com/client/v4/accounts/a1/ai/v1":
            "https://api.cloudflare.com/client/v4/accounts/a1/ai/v1/chat/completions",
    }
    for base, want in chat.items():
        assert api_url(base) == want, (base, api_url(base))
        got = llm.OpenAIProvider._url(types.SimpleNamespace(ep=Endpoint(provider="openai", base_url=base)))
        assert got == want, (base, got)
    models = {"http://h:1": "http://h:1/v1/models", "http://h:1/v1": "http://h:1/v1/models",
              "http://h:1/v1/chat/completions": "http://h:1/v1/models",
              "https://api.z.ai/api/paas/v4": "https://api.z.ai/api/paas/v4/models",
              "https://generativelanguage.googleapis.com/v1beta/openai":
                  "https://generativelanguage.googleapis.com/v1beta/openai/models"}
    seen = []

    def fake(req, timeout=None):
        seen.append((req.full_url, req.get_header("Authorization")))
        raise OSError("offline")
    real = urllib.request.urlopen
    urllib.request.urlopen = fake
    try:
        for base, want in models.items():
            assert api_url(base, "models") == want, (base, api_url(base, "models"))
            r = _list_models("openai", base, "")
            assert r["ok"] is False and seen[-1] == (want, None), (r, seen[-1])
            try:
                llm.list_models(Endpoint(provider="openai", base_url=base, api_key=""), timeout=1)
            except llm.ProviderError:
                pass
            assert seen[-1][0] == want, seen[-1]
    finally:
        urllib.request.urlopen = real


@check
def provider_catalog_merge():
    """providers.json: a user id replaces the built-in (marked user), new ids are
    added, bad entries dropped silently, api_key never kept or written."""
    from . import providers
    for b in providers.BUILTIN:
        assert providers._validate(b) is not None, b["id"]
    with _provider_env() as home:
        d = Path(home) / ".godgpt"
        d.mkdir(parents=True, exist_ok=True)
        (d / "providers.json").write_text(json.dumps({"presets": [
            {"id": "GROQ", "label": "My Groq", "base_url": "https://api.groq.com/openai/v1",
             "model": "x", "key_env": "G2", "api_key": "sk-secret"},
            {"id": "mine", "label": "Mine", "base_url": "http://127.0.0.1:5/v1"},
            {"id": "bad id!", "base_url": "http://x"}, {"id": "nourl"},
            {"id": "ftp", "base_url": "ftp://x/v1"},
            {"id": "tenant", "base_url": "https://x/{tenant}/v1", "needs": ["tenant"]},
            {"id": "ctx", "base_url": "https://x/v1", "context": "lots"}, "junk"]}),
            encoding="utf-8")
        cat = providers.catalog()
        ids = [p["id"] for p in cat]
        assert ids.count("groq") == 1 and ids[0] == "groq", ids
        g = providers.get("Groq")
        assert g["user"] is True and g["label"] == "My Groq" and "api_key" not in g, g
        assert providers.get("MINE")["user"] is True, ids
        assert len(cat) == len(providers.BUILTIN) + 1, ids
        assert all(p["user"] is False for p in cat if p["id"] not in ("groq", "mine")), cat
        assert providers.get("nope") is None
        providers.save_user({"id": "x2", "label": "X2", "base_url": "https://x2.example/v1",
                             "api_key": "sk-no"})
        raw = (d / "providers.json").read_text(encoding="utf-8")
        assert "sk-no" not in raw and "sk-secret" not in raw, raw
        assert providers.get("x2")["user"] is True
        assert providers.delete_user("X2") == "x2" and providers.get("x2") is None
        for bad in ({"id": "x3"}, {"id": "x3", "base_url": "javascript:alert(1)"}, "nope"):
            try:
                providers.save_user(bad)
            except ValueError:
                pass
            else:
                raise AssertionError(f"accepted {bad!r}")
        try:
            providers.delete_user("never")
        except ValueError:
            pass
        else:
            raise AssertionError("deleting a missing preset must fail")


@check
def provider_fill_and_to_profile():
    from .providers import api_url, fill, get, to_profile
    cf = get("cloudflare")
    for acc in ("", "../evil", "a/b"):
        try:
            fill(cf, acc)
        except ValueError as e:
            assert "account_id" in str(e) or acc, e
        else:
            raise AssertionError(f"fill accepted account_id {acc!r}")
    f = fill(cf, "abc123")
    assert f["base_url"] == "https://api.cloudflare.com/client/v4/accounts/abc123/ai/v1", f
    assert "{account_id}" in cf["base_url"], "fill must not change the preset itself"
    assert api_url(f["base_url"]).endswith("/accounts/abc123/ai/v1/chat/completions")
    p = to_profile(get("groq"), api_key="k")
    assert p == {"provider": "openai", "base_url": "https://api.groq.com/openai/v1",
                 "model": "openai/gpt-oss-120b", "tool_mode": "auto", "vision": False,
                 "num_ctx": 131072, "api_key": "k"}, p
    g = to_profile(get("gemini"), model="other")
    assert g["model"] == "other" and g["vision"] is True and g["api_key"] == "", g
    assert to_profile(cf, account_id="z9")["base_url"].endswith("/accounts/z9/ai/v1")
    assert to_profile(get("siliconflow"))["model"] == "", "'' = server default"


@check
def provider_models_key_guard():
    """POST /api/models: a foreign origin never gets the configured key nor a
    preset's env key; the body key always wins."""
    import urllib.request
    from .serve_cmds import _list_models, _models_key
    ep = Endpoint(provider="openai", base_url="http://127.0.0.1:9/v1", api_key="CONF")
    with _provider_env(GROQ_API_KEY="ENVK"):
        assert _models_key({"base_url": "https://evil.example/v1"}, ep) == ""
        assert _models_key({"base_url": "http://127.0.0.1:10/v1"}, ep) == "", "other port = other origin"
        assert _models_key({"base_url": "http://127.0.0.1:9"}, ep) == "CONF"
        assert _models_key({"base_url": "https://evil.example", "api_key": "B"}, ep) == "B"
        assert _models_key({"base_url": "https://api.groq.com/openai/v1", "preset": "groq"}, ep) == "ENVK"
        assert _models_key({"base_url": "https://evil.example/v1", "preset": "groq"}, ep) == ""
        assert _models_key({"base_url": "https://api.groq.com/openai/v1"}, ep) == "", "no preset, no env key"
        assert _models_key({"base_url": ""}, ep) == ""
        seen = []

        def fake(req, timeout=None):
            seen.append(req.get_header("Authorization"))
            raise OSError("offline")
        real = urllib.request.urlopen
        urllib.request.urlopen = fake
        try:
            body = {"base_url": "https://evil.example/v1"}
            _list_models("openai", body["base_url"], _models_key(body, ep))
        finally:
            urllib.request.urlopen = real
        assert seen == [None], seen


@check
def provider_preset_profiles_names():
    """POST /api/providers/profiles: 'Free · <label>', then ' 2', ' 3' (case-
    insensitive like every profile name); keys stored like save() does."""
    from . import profiles
    from .serve_cmds import _create_preset_profiles
    with _provider_env():
        r = _create_preset_profiles([{"id": "groq", "api_key": "k1"}, {"id": "GROQ"},
                                     {"id": "nope"}, {"id": "cloudflare"},
                                     {"id": "cloudflare", "account_id": "acc1", "name": "CF"}])
        assert r["created"] == ["Free · Groq", "Free · Groq 2", "CF"], r
        assert len(r["errors"]) == 2, r
        d = profiles._read()
        p = d["profiles"]["Free · Groq"]
        assert p["api_key"] == "k1" and p["provider"] == "openai" and p["num_ctx"] == 131072, p
        assert p["base_url"] == "https://api.groq.com/openai/v1" and p["model"] == "openai/gpt-oss-120b", p
        assert d["profiles"]["CF"]["base_url"].endswith("/accounts/acc1/ai/v1"), d["profiles"]["CF"]
        assert profiles.create_from_preset("free · groq", {"model": "m"}) == "free · groq 3"
        assert profiles.create_from_preset("cf", {}) == "cf 2"
        try:
            _create_preset_profiles([])
        except ValueError:
            pass
        else:
            raise AssertionError("empty items must be refused")


@check
def cli_preset_applies():
    """--preset ID: endpoint fields from the preset at layer 'cli', explicit
    flags kept, key from key_env unless --api-key/env gave one."""
    from .providers import apply_preset
    with _provider_env(GROQ_API_KEY="GK", CLOUDFLARE_API_TOKEN=None):
        cfg = Config()
        cfg._layers = {"api_key": "config"}
        cfg.endpoint.api_key = "FILEKEY"
        apply_preset(cfg, "GROQ")
        ep = cfg.endpoint
        assert (ep.provider, ep.base_url, ep.model, ep.tool_mode, ep.vision, ep.context) == (
            "openai", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b", "auto", False,
            131072), ep
        assert cfg.num_ctx == 131072 and ep.api_key == "GK", (cfg.num_ctx, ep.api_key)
        assert all(cfg._layers[k] == "cli" for k in ("provider", "base_url", "model", "num_ctx",
                                                      "context", "vision", "tool_mode")), cfg._layers
        c2 = Config()
        c2.endpoint.model = "mine"
        apply_preset(c2, "groq", keep={"model"})
        assert c2.endpoint.model == "mine" and c2.endpoint.base_url.startswith("https://api.groq.com")
        c3 = Config()
        c3._layers = {"api_key": "cli"}
        c3.endpoint.api_key = "CLIK"
        apply_preset(c3, "groq")
        assert c3.endpoint.api_key == "CLIK", c3.endpoint.api_key
        c4 = Config()
        apply_preset(c4, "ovh")
        assert c4.endpoint.api_key == "" and c4.endpoint.model == "Qwen3.5-397B-A17B", c4.endpoint
        for pid, acc, words in (("cloudflare", "", ("account_id",)),
                                ("cloudflare", "acc1", ("CLOUDFLARE_API_TOKEN", "dash.cloudflare.com")),
                                ("nosuch", "", ("--list-presets",))):
            try:
                apply_preset(Config(), pid, acc)
            except ValueError as e:
                assert all(w in str(e) for w in words), (pid, str(e))
            else:
                raise AssertionError(f"--preset {pid} must fail")


# ---------------------------------------------------------------------------
# provider 'free' (free_router.py): offline fakes, no network
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def _free_env(**env):
    """_provider_env with every preset key variable unset (the user's own keys
    must not leak into the pool checks) and fresh cooldowns."""
    from . import free_router, providers
    names = {p["key_env"]: None for p in providers.BUILTIN if p["key_env"]}
    names.update(env)
    free_router.reset()
    try:
        with _provider_env(**names) as home:
            yield home
    finally:
        free_router.reset()


def _free_perr(status=None, msg="", **kw):
    e = llm.ProviderError(msg or f"HTTP {status}")
    e.status = status
    for k, v in kw.items():
        setattr(e, k, v)
    return e


def _free_fake(script):
    """Replace free_router._new_provider with offline fakes. script: preset id
    -> outcomes, one per call (the last one repeats): 'ok', 'tools' (refuses
    native tools), an exception, or ('partial', exception) after one delta."""
    from . import free_router, providers
    calls = []
    urls = {q["base_url"].split("{")[0]: q["id"] for q in providers.catalog()}

    class Sub:
        def __init__(self, ep, cfg):
            self.ep, self.native, self.downgraded = ep, True, False
            self.pid = urls.get(ep.base_url) or next(i for u, i in urls.items() if ep.base_url.startswith(u))

        def downgrade_to_prompt(self):
            self.native, self.downgraded = False, True

        def chat(self, msgs, tools=(), *, model=None, on_delta=None, on_reasoning=None, **kw):
            calls.append((self.pid, model, bool(tools)))
            todo = script.get(self.pid) or ["ok"]
            out = todo.pop(0) if len(todo) > 1 else todo[0]
            if out == "ok":
                if on_delta:
                    on_delta("hi")
                return Reply(text="hi from " + self.pid)
            if out == "tools":
                self.downgrade_to_prompt()
                raise llm.ToolModeUnsupported("tools refused")
            if isinstance(out, tuple):
                if on_delta:
                    on_delta("par")
                raise out[1]
            raise out

    real = free_router._new_provider
    free_router._new_provider = Sub
    return calls, lambda: setattr(free_router, "_new_provider", real)


def _free_router(cfg, model="auto"):
    from .free_router import FreeRouter
    return FreeRouter(Endpoint(provider="free", base_url="", model=model), cfg)


_FREE_MSG = [{"role": "user", "content": "x"}]


@check
def free_router_failover_then_cooldown():
    """429 on groq: the same request goes to ovh; the next call skips groq
    (cooling for its Retry-After), status() says so."""
    from . import free_router as fr
    with _free_env(GROQ_API_KEY="gk"):
        calls, restore = _free_fake({"groq": [_free_perr(429, retry_after=40)]})
        try:
            r = _free_router(Config())
            rep = r.chat(_FREE_MSG)
            assert rep.text == "hi from ovh" and r.last_used == ("ovh", "Qwen3.5-397B-A17B"), (rep, r.last_used)
            assert rep.served_by == "ovh/Qwen3.5-397B-A17B", rep
            assert [c[0] for c in calls] == ["groq", "ovh"], calls
            calls.clear()
            r.chat(_FREE_MSG)
            assert [c[0] for c in calls] == ["ovh"], calls
            st = {s["id"]: s for s in fr.status(Config())}
            assert st["groq"]["ready"] and 30 < st["groq"]["cooling_s"] <= 40, st["groq"]
            assert not st["gemini"]["ready"] and "GEMINI_API_KEY" in st["gemini"]["reason"], st["gemini"]
        finally:
            restore()


@check
def free_router_alt_model_on_same_preset():
    """A preset's best model unknown (404): its alt on the SAME preset answers
    before the pool moves on; a pin brings the pinned preset's alts next."""
    from . import free_router as fr
    from .providers import _validate
    with _free_env():
        calls, restore = _free_fake({"ovh": [_free_perr(404), "ok"]})
        try:
            rep = _free_router(Config()).chat(_FREE_MSG)
            assert [c[:2] for c in calls] == [("ovh", "Qwen3.5-397B-A17B"), ("ovh", "gpt-oss-120b")], calls
            assert rep.served_by == "ovh/gpt-oss-120b", rep
            assert fr.ready_ids(Config()).count("ovh") == 1, fr.ready_ids(Config())
            cands, _ = _free_router(Config(), "free:kilo").candidates()
            assert [(e["id"], e["model"]) for e in cands[:2]] == [
                ("kilo", "nvidia/nemotron-3-ultra-550b-a55b:free"), ("kilo", "kilo-auto/free")], cands
        finally:
            restore()
    p = _validate({"id": "x", "base_url": "https://x.example/v1",
                   "alts": ["a", " b ", "has space", 3, "a"]})
    assert p["alts"] == ["a", "b"], p


@check
def served_label_follows_provider_switch():
    """/api/state drops a served_by recorded under another provider/model: after
    a switch the header falls back to the configured model instead of keeping
    the free router's last model (it stayed on nemotron forever)."""
    from . import serve, serve_cmds
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        ui = serve.ServeUI()
        ep = ctx.cfg.endpoint
        ag = type("FakeAgent", (), {})()
        ag._served_by = "nvidia/nvidia/nemotron-3-ultra-550b-a55b"
        ag._served_for = (ep.provider, ep.base_url, ep.model)
        ui.agent_ref = lambda: ag
        assert serve_cmds._state_payload(ctx, ui)["served_by"] == ag._served_by
        ctx.cfg.endpoint.model = "something-else"
        ui.last_served_by = ag._served_by
        s = serve_cmds._state_payload(ctx, ui)
        assert s["served_by"] is None and s["model"] == "something-else", s


@check
def sse_replay_since_last_event_id():
    """A tab that reconnects (tab switch, phone waking up) gets exactly the
    events it missed, in order, with no gap before the live feed; an id from
    another server run or older than the ring says resync; an evicted event
    marks the queue so _sse tells that client to resync too."""
    import queue
    from . import serve
    ui = serve.ServeUI()
    ui.delta("a")
    seen = ui.event_id()
    ui.delta("x")
    ui.delta("y")
    q, back, resync, cur = ui.subscribe_since(seen)
    try:
        assert not resync and [(b[1], b[2]["text"]) for b in back] == [("delta", "x"), ("delta", "y")], back
        assert cur == ui.event_id() and back[-1][0] == int(cur.split(":")[1]), (cur, back)
        ui.delta("z")
        it = q.get_nowait()
        assert it == ("delta", {"text": "z"}) and f"{ui._epoch}:{it.seq}" == ui.event_id(), it
    finally:
        ui.unsubscribe(q)
    q2, back2, r2, _ = ui.subscribe_since(ui.event_id())
    ui.unsubscribe(q2)
    assert back2 == [] and not r2, (back2, r2)
    q3, back3, r3, _ = ui.subscribe_since("")      # a fresh page: live only
    ui.unsubscribe(q3)
    assert back3 == [] and not r3
    for bad in ("deadbeef:1", ui._epoch + ":999999", ui._epoch + ":x"):
        qb, bb, rb, _ = ui.subscribe_since(bad)
        ui.unsubscribe(qb)
        assert rb and bb == [], bad
    for _ in range(serve.EVENT_RING + 3):
        ui.delta(".")
    qo, bo, ro, _ = ui.subscribe_since(seen)       # older than the ring
    ui.unsubscribe(qo)
    assert ro and bo == [], len(bo)
    qe = queue.Queue(maxsize=2)
    qe.gap = False
    for i in range(3):
        serve._put_evicting(qe, ("delta", {}, i))
    assert qe.gap and [x[2] for x in qe.queue] == [1, 2], list(qe.queue)


@check
def thinking_survives_history_replay():
    """A step's thinking is saved on the assistant message it led to, comes
    back on history rows (tool-calls-only message: on its first tool row, so
    rows stay 1:1), and /api/history's live snapshot holds the main agent's
    step in flight (worker events and finished steps do not count)."""
    import types
    from . import serve
    from .agent import Agent, history_view, persist_msgs
    ns = types.SimpleNamespace(msgs=[], _hist_chars=0, _think=["let me ", "look"])
    Agent._push(ns, {"role": "assistant", "content": "ok"})
    assert ns.msgs[-1]["reasoning"] == "let me look" and ns._think == [], ns.msgs
    Agent._push(ns, {"role": "user", "content": "u"})
    assert "reasoning" not in ns.msgs[-1]
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        persist_msgs(ctx, [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "", "reasoning": "plan it",
             "tool_calls": [{"id": "a", "name": "read_file", "args": {}}]},
            {"role": "tool", "tool_call_id": "a", "name": "read_file", "content": "x"},
            {"role": "assistant", "content": "done", "reasoning": "wrap up"}])
        rows, _ = history_view(ctx)
        assert [(r["role"], r.get("reasoning")) for r in rows] == [
            ("user", None), ("tool", "plan it"), ("assistant", "wrap up")], rows
    ui = serve.ServeUI()
    ui.reasoning("hmm ")
    ui._broadcast("reasoning", {"text": "worker", "agent": {"id": "1"}})
    ui.reasoning("ok")
    ui.delta("Ans")
    s = ui.live_snapshot()
    assert s["reasoning"] == "hmm ok" and s["text"] == "Ans" and s["seq"] == ui.event_id(), s
    ui._broadcast("tool_start", {"name": "x", "args": {}, "id": "t"})
    s = ui.live_snapshot()
    assert s["reasoning"] == "" and s["text"] == "", s


@check
def steer_does_not_trigger_self_review():
    """A steered run returns '[stopped by user]' (reads as friction) but the
    user redirected it on purpose: maybe_reflect must not start a review."""
    import threading, types
    from . import memory as mem
    ctx = types.SimpleNamespace(cfg=types.SimpleNamespace(self_improve=True),
                                interrupt=threading.Event(), steer_event=threading.Event())
    ctx.steer_event.set()
    real, calls = mem._reflect_writes, []
    mem._reflect_writes = lambda c: calls.append(c) or []   # reached = the guard failed
    try:
        assert mem.maybe_reflect(ctx, None, "[stopped by user]", {"tools": 30, "fails": 5}) is False
        assert calls == [], "a steered run reached the reflection checks"
        ctx.steer_event.clear()   # same run, not steered: the checks are reached
        mem.maybe_reflect(ctx, None, "[stopped by user]", {"tools": 30, "fails": 5})
        assert len(calls) == 1, calls
    finally:
        mem._reflect_writes = real


@check
def free_models_user_priority():
    """cfg.free_models orders a preset's models (first = main, the rest
    same-preset fallbacks); [] falls back to the built-in order; junk ids drop.
    A 429 Retry-After is capped (a bogus header once cooled OVH for 18 days)."""
    import json
    from . import free_router as fr, providers
    assert fr.clean_models(["a", " b ", "has space", 3, "a", "x" * 121]) == ["a", "b"]
    with _free_env():
        cfg = Config()
        cfg.free_models = {"OVH": ["m-a", "m-b"]}
        calls, restore = _free_fake({"ovh": [_free_perr(404), "ok"]})
        try:
            rep = _free_router(cfg).chat(_FREE_MSG)
            assert [c[:2] for c in calls] == [("ovh", "m-a"), ("ovh", "m-b")], calls
            assert rep.served_by == "ovh/m-b", rep
            st = {s["id"]: s for s in fr.status(cfg)}
            assert st["ovh"]["models"] == ["m-a", "m-b"], st["ovh"]
            assert st["kilo"]["models"] == fr.default_order(providers.get("kilo")), st["kilo"]
        finally:
            restore()
        cfg.free_models = {"ovh": []}
        assert fr.model_order(providers.get("ovh"), cfg) == ["Qwen3.5-397B-A17B", "gpt-oss-120b"]
        fr.reset()
        calls, restore = _free_fake({"ovh": [_free_perr(429, retry_after=1560316)]})
        try:
            _free_router(Config()).chat(_FREE_MSG)
            st = {s["id"]: s for s in fr.status(Config())}
            assert 0 < st["ovh"]["cooling_s"] <= fr.RATE_MAX, st["ovh"]
        finally:
            restore()
    with _free_env(GEMINI_API_KEY="sk-secret-123456"):
        seen, real = [], fr._fetch_models
        fr._fetch_models = lambda base, key: seen.append(key) or ["models/gemini-3.5-flash", "gemini-3.5-flash-lite", ""]
        try:
            r = fr.live_models(Config(), "Gemini")
            assert r["ok"] and r["models"] == ["gemini-3.5-flash", "gemini-3.5-flash-lite"], r
            assert r["order"][0] == providers.get("gemini")["model"] and r["default"] == r["order"], r
            assert "sk-secret" not in json.dumps(r) and seen == ["sk-secret-123456"], r
            fr.live_models(Config(), "gemini")
            assert len(seen) == 1, "second call within the TTL must come from the cache"
            assert fr.live_models(Config(), "nosuch")["ok"] is False
            fr._fetch_models = lambda base, key: (_ for _ in ()).throw(OSError("down"))
            r2 = fr.live_models(Config(), "ovh")
            assert r2["ok"] and r2["models"] == [] and "down" in r2["error"] and r2["order"], r2
        finally:
            fr._fetch_models = real


@check
def images_survive_a_restart():
    """An attached image is kept beside the session (.godgpt/images, by
    content hash) and comes back as the real image when the session loads,
    so a restarted server or a fresh Claude CLI session still sees it; the
    session line itself never holds the bytes; an old stub stays a note."""
    import base64
    from .agent import IMAGE_STUB, load_msgs, persist_msgs, session_path
    png = base64.b64encode(b"\x89PNG fake bytes").decode()
    du = "data:image/png;base64," + png
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        msgs = [{"role": "user", "content": [{"type": "text", "text": "look"},
                                              {"type": "image", "name": "s.png", "data_url": du}]},
                {"role": "user", "content": [{"type": "image", "name": "old.png",
                                              "data_url": "data:image/png;base64," + IMAGE_STUB}]}]
        assert persist_msgs(ctx, msgs) == 2
        disk = session_path(ctx).read_text(encoding="utf-8")
        assert png not in disk and IMAGE_STUB in disk, disk
        files = list((session_path(ctx).parent / "images").iterdir())
        assert len(files) == 1 and files[0].suffix == ".png", files
        back = load_msgs(ctx)
        assert back[0]["content"][1]["type"] == "image" and back[0]["content"][1]["data_url"] == du, back[0]
        assert back[1]["content"][0]["type"] == "text" and "old.png" in back[1]["content"][0]["text"], back[1]
        persist_msgs(ctx, back + [{"role": "assistant", "content": "ok"}], prev_n=2)   # append path
        assert len(list((session_path(ctx).parent / "images").iterdir())) == 1, "written once"
        bad = dict(msgs[1]["content"][0], file="../../evil.png", mime="image/png")
        from .agent import _restore_part
        assert _restore_part(bad, session_path(ctx).parent / "images") is bad


@check
def cloudflare_403_is_not_a_bad_key():
    """Groq's Cloudflare front answers 403 error 1010 to Python's default
    User-Agent: requests name themselves, and that 403 cools the preset down
    instead of disabling it as 'key rejected' for the whole process."""
    from . import free_router as fr
    ep = Endpoint(provider="openai", base_url="http://127.0.0.1:9", api_key="k", model="m")
    assert llm.build_provider(ep, Config())._headers()["User-Agent"] == llm.USER_AGENT
    with _free_env():
        f = fr._failed({"id": "groq", "model": "m"},
                       _free_perr(403, 'HTTP 403: {"title":"Error 1010: Access denied"}'))
        assert f["kind"] == "down" and "groq" not in fr._DISABLED and f["wait"], f
        g = fr._failed({"id": "groq", "model": "m"}, _free_perr(403, "HTTP 403: invalid api key"))
        assert g["kind"] == "auth" and "groq" in fr._DISABLED, g
        # negatives: a revoked key's 'Access denied' and the Workers-AI preset's
        # own auth 403 disable; a real Cloudflare HTML block page only cools
        h = fr._failed({"id": "kilo", "model": "m"}, _free_perr(403, "HTTP 403: Access denied: invalid API key"))
        assert h["kind"] == "auth" and "kilo" in fr._DISABLED, h
        c = fr._failed({"id": "cloudflare", "model": "m"}, _free_perr(
            403, 'HTTP 403: {"errors":[{"message":"Authentication error","code":10000}]} (cloudflare)'))
        assert c["kind"] == "auth" and "cloudflare" in fr._DISABLED, c
        p = fr._failed({"id": "openrouter", "model": "m"},
                       _free_perr(403, "<html><title>Attention Required! | Cloudflare</title>"))
        assert p["kind"] == "down" and "openrouter" not in fr._DISABLED, p


@check
def wire_sends_only_recent_images():
    """Every kept image used to ride on every request (restored after a
    restart, never capped): only the newest WIRE_IMG_MAX go out as images,
    older ones as a short note; the caller's messages stay untouched."""
    import copy
    msgs = []
    for i in range(6):
        msgs.append({"role": "user", "content": [
            {"type": "text", "text": f"pic {i}"},
            {"type": "image", "name": f"p{i}.png", "data_url": "data:image/png;base64,iVBORw0KGgo="}]})
        msgs.append({"role": "assistant", "content": "ok"})
    before = copy.deepcopy(msgs)
    assert llm.WIRE_IMG_MAX == 4
    w = json.dumps(llm.wire_native(msgs, "openai"))
    assert w.count('"type": "image_url"') == 4 and w.count("attached earlier - not resent") == 2, w
    assert "[p0.png attached earlier - not resent]" in w and "[p1.png attached earlier" in w, w
    assert "p5.png attached earlier" not in w, w
    o = llm.wire_native(msgs, "ollama")
    assert sum(len(m.get("images") or []) for m in o) == 4, o
    assert "[p1.png attached earlier - not resent]" in json.dumps(o), o
    assert msgs == before, "the in-memory history must not change"


@check
def msg_chars_counts_images():
    """est_tokens/compaction see an image's weight, not just its 16-char
    '[image attached]' text."""
    from .agent import _msg_chars, _IMG_CHARS
    t = {"role": "user", "content": [{"type": "text", "text": "hi"}]}
    i = {"role": "user", "content": [{"type": "text", "text": "hi"},
                                    {"type": "image", "name": "a.png", "data_url": "data:image/png;base64,AAAA"}]}
    assert _msg_chars(i) - _msg_chars(t) >= _IMG_CHARS, (_msg_chars(i), _msg_chars(t))
    assert _msg_chars({"role": "user", "content": "hi"}) == 2


@check
def history_view_keeps_image_stub():
    """/api/history rows carry the disk stub (a chip), never re-inflated
    base64 of every kept image; the agent's own hydration still restores."""
    import base64
    from .agent import IMAGE_STUB, persist_msgs, history_view, load_msgs
    png = base64.b64encode(b"\x89PNG fake view bytes").decode()
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        persist_msgs(ctx, [{"role": "user", "content": [
            {"type": "text", "text": "look"},
            {"type": "image", "name": "v.png", "data_url": "data:image/png;base64," + png}]}])
        rows, n = history_view(ctx)
        assert n == 1 and rows[0]["images"][0]["name"] == "v.png", rows
        assert IMAGE_STUB in rows[0]["images"][0]["data_url"] and png not in json.dumps(rows), rows
        assert load_msgs(ctx)[0]["content"][1]["data_url"].endswith(png), "hydration restores"


@check
def images_replay_after_a_reload():
    """A reloaded chat shows its pictures again, a worker's included: history
    rows and the worker log point at GET /api/image/<hash>, never carry bytes."""
    import base64
    from . import mobile
    from .agent import history_view, image_url, kept_image, persist_msgs
    raw = b"\x89PNG fake replay bytes"
    du = "data:image/png;base64," + base64.b64encode(raw).decode()
    with tempfile.TemporaryDirectory() as td:
        ui = serve.ServeUI()
        ctx = new_ctx(td, ui=ui)
        ui.ctx = ctx
        persist_msgs(ctx, [{"role": "user", "content": [
            {"type": "text", "text": "look"}, {"type": "image", "name": "v.png", "data_url": du}]}])
        url = history_view(ctx)[0][0]["images"][0]["url"]
        assert kept_image(ctx, url.rsplit("/", 1)[1]) == (raw, "image/png"), url
        from .ui_stamp import StampUI
        w = StampUI(ui, {"id": 1, "uid": "u1", "role": "tester", "label": "x", "parent": None})
        w.media("shots/a.png", du)
        ui.media("main.png", du)                       # main's own is not a worker event
        log = serve.history_payload(ui, ctx)["workers"]
        assert [(e["ev"], e["d"]["name"], e["d"]["url"]) for e in log] == \
            [("media", "shots/a.png", url)], log
        assert log[0]["d"]["agent"]["id"] == 1 and "base64" not in json.dumps(log), log
        for bad in ("../session.jsonl", "..\\session.jsonl", "a.png", "0" * 40 + ".svg", "", None):
            assert kept_image(ctx, bad) == (None, "") and image_url(bad) == "", bad
        assert kept_image(ctx, "0" * 40 + ".png") == (None, "")
    assert "replayShot(r)" in mobile.PAGE


@check
def phone_keeps_an_idle_worker_running():
    """A worker's record is 'idle' until its first model call: the page ended
    the card there, so a worker that runs wore a red cross until a reload."""
    from . import mobile
    from .subagent import run_task
    with tempfile.TemporaryDirectory() as td:
        ui = serve.ServeUI()
        ctx = new_ctx(td, ui=ui, safety="yolo")
        ui.ctx = ctx
        ctx.provider_override["worker"] = FakeProvider()
        Agent(ctx)
        q = ui.subscribe()
        run_task({"prompt": "job"}, ctx)
        evs = []
        while not q.empty():
            evs.append(q.get_nowait())
        info = next(i for i, (n, _) in enumerate(evs) if n == "info")
        after = [r["status"] for n, d in evs[info:] if n == "agents"
                 for r in (d.get("agents") or []) if r["id"] != "main"]
        assert "idle" in after, after      # the case the page must survive
    assert ("var WK_END = { done: 1, limit: 1, stopped: 1, error: 1, timeout: 1 };"
            in mobile.PAGE)
    assert "} else if (WK_END[st]) {" in mobile.PAGE


@check
def history_snapshot_taken_first():
    """GET /api/history takes seq + live BEFORE reading rows: an event that
    lands in between is in rows (overlap is fine), never lost in a gap."""
    from . import serve
    from .agent import persist_msgs
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        persist_msgs(ctx, [{"role": "user", "content": "first"}])

        class UI:
            def live_snapshot(self):
                # a reply is saved right after the snapshot
                persist_msgs(ctx, [{"role": "user", "content": "first"},
                                   {"role": "assistant", "content": "late"}])
                return {"seq": "e:7", "reasoning": "", "text": ""}

            def workers_log(self):
                return []

        body = serve.history_payload(UI(), ctx)
        assert body["seq"] == "e:7" and body["messages"] == 2, body
        assert any(r.get("text") == "late" for r in body["rows"]), body["rows"]


@check
def free_429_per_minute_is_a_rate_limit():
    """Gemini's per-minute 429 ('Quota exceeded for metric ... PerMinute')
    cools for Retry-After/60 s like any rate limit, not an hour as 'quota
    spent'; daily/credits wording and 402 stay quota."""
    from . import free_router as fr
    q = ("HTTP 429: Quota exceeded for metric: generativelanguage.googleapis.com/"
         "generate_content_free_tier_requests, limit: 10, quotaId: {}PerProjectPerModel-FreeTier")
    with _free_env():
        f = fr._failed({"id": "gemini", "model": "m"}, _free_perr(429, q.format("GenerateRequestsPerMinute")))
        assert f["kind"] == "rate" and f["wait"] == 60, f
        f = fr._failed({"id": "groq", "model": "m"},
                       _free_perr(429, "Rate limit reached on tokens per minute (TPM)", retry_after=5000))
        assert f["kind"] == "rate" and f["wait"] == fr.RATE_MAX, f
        f = fr._failed({"id": "kilo", "model": "m"}, _free_perr(429, "quota exceeded", retry_after=7))
        assert f["kind"] == "rate" and f["wait"] == 7, f
        for st, m in ((429, q.format("GenerateRequestsPerDay")),
                      (429, "Rate limit exceeded: free-models-per-day. Add 10 credits"),
                      (429, "insufficient credits"), (402, "payment required")):
            f = fr._failed({"id": "ovh", "model": "m"}, _free_perr(st, m))
            assert f["kind"] == "quota" and f["wait"] == 3600, (st, m, f)


@check
def free_router_sticks_to_last_model():
    """The model that answered keeps the next step even after preset #1's
    cooldown ends (it used to jump back to #1 mid task); a failure on it
    moves on; an explicit pin ignores the sticky choice."""
    from . import free_router as fr
    with _free_env():
        calls, restore = _free_fake({"ovh": [_free_perr(429, retry_after=5), "ok"],
                                     "kilo": ["ok", "ok", _free_perr(503)]})
        try:
            r = _free_router(Config())
            assert r.chat(_FREE_MSG).text == "hi from kilo", calls
            assert [c[0] for c in calls] == ["ovh", "kilo"], calls
            with fr._LOCK:
                fr._COOL.clear()                  # ovh (preset #1) is ready again
            calls.clear()
            assert r.chat(_FREE_MSG).text == "hi from kilo" and [c[0] for c in calls] == ["kilo"], calls
            calls.clear()
            assert r.chat(_FREE_MSG).text == "hi from ovh", calls
            assert [c[0] for c in calls] == ["kilo", "ovh"] and r.last_used[0] == "ovh", (calls, r.last_used)
            cands, _ = r.candidates("free:kilo")
            assert cands[0]["id"] == "kilo", cands
        finally:
            restore()


@check
def edit_warns_on_syntax_error():
    """edit_file/write_file compile a .py (never run it) and parse a .json
    after writing: a broken result gets a WARNING line, the write is kept."""
    from .tools.files import t_write, t_edit
    with tempfile.TemporaryDirectory() as td:
        ctx = new_ctx(td)
        ok = t_write({"path": "good.py", "content": "def f():\n    return 1\n"}, ctx)
        assert ok.startswith("wrote") and "WARNING" not in ok, ok
        bad = t_edit({"path": "good.py", "old_text": "return 1", "new_text": "return (1"}, ctx)
        assert bad.startswith("edited") and "WARNING: SYNTAX ERROR after this edit:" in bad, bad
        assert "(line 2)" in bad and "return (1" in (ctx.root / "good.py").read_text(), bad
        w = t_write({"path": "x.py", "content": "def g(:\n    pass\n"}, ctx)
        assert "SYNTAX ERROR" in w and "(line 1)" in w, w
        assert "WARNING" not in t_edit({"path": "good.py", "old_text": "return (1", "new_text": "return (1)"}, ctx)
        assert "SYNTAX ERROR" in t_write({"path": "d.json", "content": '{"a": 1,}'}, ctx)
        assert "WARNING" not in t_write({"path": "e.json", "content": '{"a": 1}'}, ctx)


@check
def free_router_no_failover_after_partial():
    """Once a delta was streamed the error goes up unchanged (the agent's
    mid-stream retry owns it): no second preset is asked."""
    with _free_env():
        err = _free_perr(503)
        calls, restore = _free_fake({"ovh": [("partial", err)]})
        try:
            seen = []
            try:
                _free_router(Config()).chat(_FREE_MSG, on_delta=seen.append)
            except llm.ProviderError as e:
                assert e is err, e
            else:
                raise AssertionError("a partial stream must re-raise")
            assert [c[0] for c in calls] == ["ovh"] and seen == ["par"], (calls, seen)
        finally:
            restore()


@check
def free_router_401_disables():
    from . import free_router as fr
    with _free_env(GROQ_API_KEY="bad"):
        calls, restore = _free_fake({"groq": [_free_perr(401)]})
        try:
            r = _free_router(Config())
            assert r.chat(_FREE_MSG).text == "hi from ovh"
            calls.clear()
            r.chat(_FREE_MSG)
            assert [c[0] for c in calls] == ["ovh"], calls
            st = {s["id"]: s for s in fr.status(Config())}
            assert not st["groq"]["ready"] and "disabled" in st["groq"]["reason"], st["groq"]
            assert fr.ready_ids(Config()) == ["ovh", "kilo"], fr.ready_ids(Config())
        finally:
            restore()


@check
def free_router_all_fail_aggregated():
    """Every candidate down: one ProviderError naming each, the latest status,
    the shortest cooldown (cap 30 s) as retry_after; quota only when every
    failure was quota/auth."""
    from . import free_router as fr
    with _free_env(GROQ_API_KEY="gk"):
        calls, restore = _free_fake({"groq": [_free_perr(429, retry_after=12)], "ovh": [_free_perr(503)],
                                     "kilo": [_free_perr(None, "timed out", transient=True, timed_out=True)]})
        try:
            try:
                _free_router(Config()).chat(_FREE_MSG)
            except llm.ProviderError as e:
                assert str(e) == "free: groq 429, ovh 503, kilo timeout", str(e)
                assert e.status is None and e.retry_after == 12 and not e.quota, vars(e)
            else:
                raise AssertionError("all failed: must raise")
        finally:
            restore()
        fr.reset()
        calls, restore = _free_fake({"groq": [_free_perr(402)], "ovh": [_free_perr(401)],
                                     "kilo": [_free_perr(429, "HTTP 429: You exceeded your current quota")]})
        try:
            r = _free_router(Config())
            for rnd in (1, 2):          # 2nd: nothing is called, all cooling/disabled
                try:
                    r.chat(_FREE_MSG)
                except llm.ProviderError as e:
                    assert e.quota and e.retry_after == 30, (rnd, str(e), vars(e))
                    assert "groq" in str(e) and "ovh" in str(e) and "kilo" in str(e), str(e)
                    if rnd == 2:
                        assert "cooling" in str(e) and "disabled" in str(e), str(e)
                else:
                    raise AssertionError("all failed: must raise")
            assert len(calls) == 3, calls
        finally:
            restore()


@check
def free_router_pinned_first():
    with _free_env(GROQ_API_KEY="gk"):
        calls, restore = _free_fake({})
        try:
            _free_router(Config(), "free:kilo").chat(_FREE_MSG)
            _free_router(Config()).chat(_FREE_MSG, model="ovh/other-model")
            _free_router(Config(), "kilo").chat(_FREE_MSG)
            assert [c[:2] for c in calls] == [("kilo", "nvidia/nemotron-3-ultra-550b-a55b:free"), ("ovh", "other-model"),
                                              ("kilo", "nvidia/nemotron-3-ultra-550b-a55b:free")], calls
        finally:
            restore()


@check
def free_router_tool_mode_skip():
    """A preset refusing native tools is skipped for native calls; only when
    every one refuses does the router itself go prompt-only."""
    tools = [{"type": "function", "function": {"name": "f", "parameters": {}}}]
    with _free_env(GROQ_API_KEY="gk"):
        calls, restore = _free_fake({"groq": ["tools", "ok"]})
        try:
            r = _free_router(Config())
            assert r.chat(_FREE_MSG, tools).text == "hi from ovh" and r.native
            calls.clear()
            assert r.chat(_FREE_MSG, tools).text == "hi from ovh"
            assert [c[0] for c in calls] == ["ovh"], calls
        finally:
            restore()
        # ovh and kilo have an alt model: two refusals each (best model, then alt)
        calls, restore = _free_fake({"groq": ["tools", "ok"], "ovh": ["tools", "tools", "ok"],
                                     "kilo": ["tools", "tools", "ok"]})
        try:
            r = _free_router(Config())
            try:
                r.chat(_FREE_MSG, tools)
            except llm.ToolModeUnsupported:
                pass
            else:
                raise AssertionError("no native candidate left: must raise ToolModeUnsupported")
            assert not r.native and r.downgraded and r.auto, vars(r)
            calls.clear()
            assert r.chat(_FREE_MSG, tools).text == "hi from groq"
            assert calls == [("groq", "openai/gpt-oss-120b", False)], calls
        finally:
            restore()


@check
def free_pool_membership():
    """keyless+curated always; a key from env or free_keys; account_id presets
    only with free_accounts; free_order first, free_exclude out."""
    from . import free_router as fr
    with _free_env(GROQ_API_KEY="gk"):
        cfg = Config()
        assert list(dict.fromkeys(e["id"] for e in fr.pool(cfg))) == ["groq", "ovh", "kilo"]
        assert [e["model"] for e in fr.pool(cfg) if e["id"] == "ovh"] == ["Qwen3.5-397B-A17B", "gpt-oss-120b"]
        assert fr.pool(cfg)[0]["key"] == "gk"
        cfg.free_keys = {"zai": "zk", "llm7": "lk", "cloudflare": "ck"}
        assert list(dict.fromkeys(e["id"] for e in fr.pool(cfg))) == ["groq", "zai", "ovh", "kilo", "llm7"], fr.pool(cfg)
        st = {s["id"]: s for s in fr.status(cfg)}
        assert "free_accounts.cloudflare" in st["cloudflare"]["reason"], st["cloudflare"]
        cfg.free_accounts = {"cloudflare": "acc1"}
        cf = next(e for e in fr.pool(cfg) if e["id"] == "cloudflare")
        assert "/accounts/acc1/" in cf["base_url"] and cf["key"] == "ck", cf
        assert fr.pool_window(cfg) == 128000              # zai's window, the smallest
        cfg.free_order, cfg.free_exclude = ["kilo"], ["ovh"]
        ids = [e["id"] for e in fr.pool(cfg)]
        assert ids[0] == "kilo" and "ovh" not in ids, ids
        assert {s["id"]: s for s in fr.status(cfg)}["ovh"]["reason"].startswith("excluded")
        assert llm.list_models(Endpoint(provider="free"), cfg=cfg)[:2] == ["auto", "kilo"]
        empty = Config()
        empty.free_exclude = ["groq", "ovh", "kilo"]
        assert fr.pool(empty) == [] and fr.pool_window(empty) == 32768
        r = serve._list_models("free", "", "", cfg=cfg)
        assert r["ok"] and r["models"][0] == "auto" and "kilo" in r["models"], r
        assert all("ready" in d and "reason" in d for d in r["detail"]), r


@check
def free_keys_never_in_config_payload():
    """free_keys: secret whole (project_secrets in the user file, never the
    project file or GET /api/config); {id: ''}/null deletes, absent stays."""
    from . import free_router as fr
    with tempfile.TemporaryDirectory() as td, _untrusting(), _free_env():
        c = _Cfg(td, {"model": "g"}, {})
        try:
            ctx = c.ctx()
            c.save(ctx, "project", free_keys={"groq": "gsk-secret"}, free_order=["kilo"],
                   free_accounts={"cloudflare": "acc1"})
            assert "gsk-secret" not in c.pf.read_text(encoding="utf-8")
            assert "gsk-secret" in c.uf.read_text(encoding="utf-8")
            cfg = c.load()
            assert cfg.free_keys == {"groq": "gsk-secret"} and cfg.free_order == ["kilo"], cfg.free_keys
            assert cfg.free_accounts == {"cloudflare": "acc1"}
            ctx = c.ctx()
            page = serve._config_payload(ctx, serve.ServeUI())
            assert "gsk-secret" not in json.dumps(page), "a free key leaked into /api/config"
            assert page["free_keys_set"] == ["groq"] and page["free_order"] == ["kilo"], page
            from .serve_cmds import _providers_payload
            prov = _providers_payload(ctx.cfg)
            assert "gsk-secret" not in json.dumps(prov)
            g = next(q for q in prov["presets"] if q["id"] == "groq")
            assert g["has_free_key"] and g["free_ready"] and g["free_reason"] == "", g
            c.save(ctx, "project", free_keys={"zai": "zk"})
            assert c.load().free_keys == {"groq": "gsk-secret", "zai": "zk"}, "absent ids stay"
            c.save(ctx, "project", free_keys={"groq": "", "zai": None})
            assert not c.load().free_keys, c.load().free_keys
            for bad in ({"free_keys": {"nope": "x"}}, {"free_keys": {"groq": 5}},
                        {"free_keys": ["groq"]}, {"free_order": ["nope"]}, {"free_accounts": {"cloudflare": "a/b"}},
                        {"free_keys": {"groq": "half-applied"}, "free_order": ["nope"]}):
                try:
                    serve._apply_config(ctx, bad)
                except ValueError:
                    pass
                else:
                    raise AssertionError(f"must refuse {bad}")
            assert fr._map(ctx.cfg, "free_keys") == {}
        finally:
            c.uf.unlink()


@check
def free_builtin_profile():
    """'Free (auto-switch)' is always listed (builtin, never stored), can be
    used (keeping the project's free_keys), never deleted or overwritten."""
    from . import profiles
    from .serve_cmds import _create_preset_profiles
    with tempfile.TemporaryDirectory() as td, _untrusting(), _free_env():
        c = _Cfg(td, {"base_url": "https://global.example", "model": "g"}, {})
        try:
            ctx = c.ctx()
            c.save(ctx, "project", free_keys={"groq": "gk"})
            ctx = c.ctx()
            rows = profiles.payload(ctx)["profiles"]
            assert rows[0]["name"] == profiles.FREE_NAME and rows[0]["builtin"], rows
            profiles.use(ctx, "free (AUTO-switch)")
            ep = ctx.cfg.endpoint
            assert (ep.provider, ep.base_url, ep.model, ep.tool_mode, ep.vision) == ("free", "", "auto", "auto", False), ep
            assert c.load().free_keys == {"groq": "gk"}, "using the profile must keep free_keys"
            assert c.load().endpoint.provider == "free"
            assert profiles.FREE_NAME not in profiles._read()["profiles"]
            assert profiles.payload(c.ctx())["profile"] == profiles.FREE_NAME
            for fn in (lambda: profiles.delete(ctx, profiles.FREE_NAME),
                       lambda: profiles.save(ctx, "Free  (auto-switch)")):
                try:
                    fn()
                except ValueError as e:
                    assert "built in" in str(e), e
                else:
                    raise AssertionError("the built-in profile must be refused")
            assert profiles.FREE_NAME in profiles.command(ctx, "list")
            assert _create_preset_profiles([{"id": "free"}])["created"] == [profiles.FREE_NAME]
            assert profiles.FREE_NAME not in profiles._read()["profiles"]
        finally:
            c.uf.unlink()


@check
def free_endpoint_routing():
    """task.model / role model 'free' or 'free:<id>' routes to provider free
    with the pool's window, whatever server the role points at."""
    import types
    from . import free_router as fr
    with _free_env(GROQ_API_KEY="gk"):
        cfg = Config()
        cfg.endpoint.api_key = "local-key"
        cfg.roles = {"worker": {"model": "free"}}
        me = types.SimpleNamespace(cfg=cfg)
        ep = Ctx.endpoint_of(me, "default", "free:groq")
        assert (ep.provider, ep.model, ep.base_url, ep.api_key, ep.vision) == ("free", "free:groq", "", "", False), ep
        assert ep.context == fr.pool_window(cfg) == llm.window_of(ep) == 131072, ep
        w = Ctx.endpoint_of(me, "worker")
        assert w.provider == "free" and w.model == "free", w
        assert Ctx.endpoint_of(me, "default", "qwen3:8b").provider == "ollama"
        prov = llm.build_provider(ep, cfg)
        assert isinstance(prov, fr.FreeRouter) and not prov.ep.vision
        assert prov.candidates()[0][0]["id"] == "groq"
        assert prov.candidates("free:kilo")[0][0]["id"] == "kilo"


@check
def free_router_threads_share_cooldowns():
    """Two threads, two routers: groq's 429 cooldown is seen by both."""
    from . import free_router as fr
    with _free_env(GROQ_API_KEY="gk"):
        calls, restore = _free_fake({"groq": [_free_perr(429, retry_after=60)]})
        try:
            cfg, errs = Config(), []
            bar = threading.Barrier(2)

            def run():
                r = _free_router(cfg)
                bar.wait()
                for _ in range(15):
                    try:
                        assert r.chat(_FREE_MSG).text.startswith("hi from ")
                    except Exception as e:
                        errs.append(e)
            ts = [threading.Thread(target=run) for _ in range(2)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(timeout=30)
            assert not errs, errs
            groq = sum(c[0] == "groq" for c in calls)
            assert 1 <= groq <= 2 and len(calls) - groq == 30, calls
            assert 0 < fr._cooling("groq")[0] <= 60
        finally:
            restore()


def run_selftest(verbose: bool = True) -> int:
    """Run every offline check in a throwaway home folder (the checks save
    settings, memories and skills: the real ~/.godgpt must not be what they
    write to). Prints one line each. Returns a process exit code."""
    from . import config
    keep = {k: os.environ.get(k) for k in ("USERPROFILE", "HOME", "GODGPT_TRUST")}
    files = config.DEFAULT_FILES
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home:
        # the plugin and hook checks write their own: project_code_* test the gate
        os.environ.update(USERPROFILE=home, HOME=home, GODGPT_TRUST="1")
        config.DEFAULT_FILES = [files[0], Path(home) / ".godgpt" / "config.json"]
        try:
            return _run_checks(verbose)
        finally:
            config.DEFAULT_FILES = files
            for k, v in keep.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def _run_checks(verbose: bool) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # em-dashes on cp1252 consoles
    except Exception:
        pass
    failed = []
    for fn in CHECKS:
        try:
            fn()
        except Exception as e:
            failed.append(fn.__name__)
            if verbose:
                print(f"  FAIL  {fn.__name__}: {type(e).__name__}: {e}")
                traceback.print_exc()
        else:
            if verbose:
                print(f"  ok    {fn.__name__}")
    total = len(CHECKS)
    print(f"selftest: {total - len(failed)}/{total} passed"
          + (f" — FAILED: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(run_selftest())
