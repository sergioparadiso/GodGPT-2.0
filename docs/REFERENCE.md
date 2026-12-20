# GodGPT2 — Full Reference

> Product page and pitch: [README.md](../README.md) · Research paper: [PAPER.md](PAPER.md) · Roadmap: [ROADMAP.md](ROADMAP.md)

The complete reference for GodGPT2 — every feature, flag, config key, benchmark
methodology and troubleshooting note. The README is the landing page; this file
is the full manual. MIT-licensed — see [LICENSE](../LICENSE) and
[CONTRIBUTING.md](../CONTRIBUTING.md).

## Contents

- [Features](#features)
- [Install](#install)
- [Free hosted providers (presets)](#free-hosted-providers-presets)
  - [One "Free" profile that switches by itself](#one-free-profile-that-switches-by-itself)
- [Configuration](#configuration)
  - [Settings profiles](#settings-profiles)
  - [Env vars](#env-vars)
  - [Running against vLLM](#running-against-vllm)
  - [Driving your Claude Code subscription (`claude-cli`)](#driving-your-claude-code-subscription-claude-cli)
  - [Role routing (big brain, small hands)](#role-routing-big-brain-small-hands)
  - [Per-task model selection](#per-task-model-selection)
- [Media](#media)
- [RAG — knowledge you choose](#rag--knowledge-you-choose)
- [Auto-improvement — the agent gets smarter](#auto-improvement--the-agent-gets-smarter)
- [Hooks & custom commands](#hooks--custom-commands)
- [Benchmarks & comparison](#benchmarks--comparison)
  - [How it stacks up against Claude Code and Copilot](#how-it-stacks-up-against-claude-code-and-copilot)
  - [Measuring it: `--bench`](#measuring-it---bench)
  - [External validity: SWE-bench (`--bench-swe`)](#external-validity-swe-bench---bench-swe)
  - [Separating the harness from the model: `--bench-matrix`](#separating-the-harness-from-the-model---bench-matrix)
  - [Public validity: Terminal-Bench](#public-validity-terminal-bench)
  - [Splitting the table: parity vs moat, and sweeping smaller models](#splitting-the-table-parity-vs-moat-and-sweeping-smaller-models)
  - [Measured: the same harness, two models (2026-12-02)](#measured-the-same-harness-two-models-2026-12-02)
- [Safety](#safety)
- [Orchestration](#orchestration)
- [Context compaction](#context-compaction)
- [Unattended mode ("unstoppable" overnight)](#unattended-mode-unstoppable-overnight)
  - [Swarm mode](#swarm-mode)
- [REPL commands](#repl-commands)
- [CLI flags](#cli-flags)
- [VS Code extension](#vs-code-extension)
- [Self-test](#self-test)
- [Architecture map](#architecture-map)
- [Troubleshooting](#troubleshooting)
- [Roadmap](#roadmap)

## Features

- Three providers: **Ollama** (native `/api/chat`), any **OpenAI-compatible** server
  (vLLM, LM Studio, llama.cpp server) via `/v1/chat/completions`, and **`claude-cli`** —
  your Claude Code subscription as the model, no API key.
- Tool calling in three modes: `native`, `prompt` (text blocks), or `auto` (native,
  with automatic downgrade when the server says no).
- File tools (`read_file`, `list_dir`, `write_file`, `edit_file`), search
  (`search_text`, `glob_files`), shell, all jailed to `--root`.
- **`todo`** plan tool and **`task`** → 1–4 worker subagents run **in parallel** with a
  fresh small context and a read-only toolset; each returns a bounded report, on a model
  the orchestrator picks per task ([Per-task model selection](#per-task-model-selection)).
- **Waves & dependency DAG** inside one `task` call: tag entries with a `wave`
  number (wave 1 starts only after every wave-0 worker returns and gets those
  reports prepended), or — finer — `needs: [n]`: a task starts the moment the
  tasks it needs return and receives exactly those reports. A builder whose one
  researcher finished doesn't idle while unrelated researchers keep digging;
  cycles are broken with a note instead of a deadlock. One call becomes a
  research → build → verify pipeline (see bench tasks `wave-relay` and
  `wave-pipeline`).
- **Role→model routing**: a big model answers and plans, a small model runs the workers,
  a small model compacts history.
- **User-curated RAG + auto-RAG**: index your docs/notes/code (`/rag add docs` or the
  extension's RAG tab); with no sources configured, `docs/` and README-like files are
  auto-indexed so retrieval works from the first run. Relevant excerpts are injected
  automatically, plus a `rag_search` tool ([RAG](#rag--knowledge-you-choose)).
- **Auto-improvement**: persistent project memory injected into every prompt, a
  background self-review reflector that writes lessons and step-by-step *skills*
  after runs, and delegation reflection (the orchestrator weighs whether fanning out
  to workers pays off, before and after each fan-out)
  ([Auto-improvement](#auto-improvement--the-agent-gets-smarter)).
- **Unattended mode** (`-u`): the agent works for hours unwatched — never stops to ask
  a question (writes `ASSUMED:` todo lines instead), crash-retries provider hiccups,
  obeys turn/time caps ([Unattended mode](#unattended-mode-unstoppable-overnight)).
- **Swarm mode** (panel checkbox or `--swarm`): a persistent per-chat toggle that makes
  delegation the default — the agent fans work out to parallel workers, managers and
  waves on its own instead of waiting to be asked; composes with unattended for
  overnight fan-out batches ([Swarm mode](#swarm-mode)).
- **Media**: attach images (`/img`, auto-shrunk ≤1568px when Pillow is installed), a
  `read_image` tool, and `generate_image` via an OpenAI-compatible
  `/v1/images/generations` endpoint. 🎙 dictate in it/en — mic button in the composer
  and on `/m` ([Media](#media)).
- **Browser, with your sign-ins**: a `browser` tool drives your installed Chrome or
  Edge (playwright, optional; `pip install playwright` is all it needs) — open a page,
  snapshot its text and clickable elements, click, type, screenshot into
  `.godgpt/browser/` for `read_image`. It runs in a **visible window on its own GodGPT
  profile** (`~/.godgpt/browser-profile`): sign in to a site there once
  (**GodGPT2: Open Browser for Sign-in** in VS Code, or let the agent ask you with
  `show`) and the agent is signed in too, across chats and restarts. Each chat and
  worker gets its own tab. The agent never types passwords: it brings its tab to the
  front and waits for you. `godgpt.json` → `"browser": {"mode": …}`:
  `profile` (default), `attach` (a Chrome you started with `--remote-debugging-port`,
  `cdp_url`, loopback only) or `fresh` (headless, no sign-ins; also the fallback with
  no Chrome/Edge installed); `"prefer": "edge"` picks Edge first. The executable and
  profile folder come from `GODGPT_BROWSER_EXE` / `GODGPT_BROWSER_PROFILE` only, never
  from a project's config. A VS Code webview cannot do this: login pages refuse to be
  framed. http(s) only.
- **MCP client**: external Model Context Protocol servers are launched on demand and
  driven over stdio by a dependency-free JSON-RPC client — their tools appear as
  `mcp_<server>__<tool>` and pass the same approval gates as the built-ins. The config
  shape (command / args / env / enabled) lives in **Settings > MCP servers**.
- **Context compaction** above `compact_ratio × context`, using the summarizer role.
- REPL with one-shot mode (`--print`), session resume (`--continue`), per-tool approval
  rules (`/allow run:git`), and `--self-test`.
- An HTTP + SSE server (`--serve`) so the **VS Code extension** (and anything else) can
  drive the same agent. The chat panel streams `run_command` output live inside the
  tool card, opens a native git diff when you click an edited file's name, and lets
  you **talk to any live agent** (main or worker) from the Agents tab — the message
  lands in that agent's history before its next model call (`POST /api/agent/say`).
- **Review-first approvals**: an `edit_file`/`write_file` approval card shows the
  actual unified diff (not raw JSON), **Y/A/N** decide it from the keyboard, and a
  🔍 *Review first* button opens a **reviewer chat** — a second, independent
  context with a read-only toolset that audits the proposed diff and answers
  `SHIP` or `FIX FIRST` before you ever click Allow. The same button on any
  applied diff card sends the change to a reviewer after the fact
  (`POST /api/chat/new {role:"reviewer"}`).
- Keyboard-first panel: `Tab` completes slash commands, `?` lists every shortcut,
  `Ctrl+O` toggles the tool trail, half-typed messages survive a chat switch,
  and a mid-run message parks in the **server-side inbox** (visible to every
  window, drained between turns, survives restarts).
- **Fork a chat**: the ⑂ button on any chat chip copies that chat's persisted
  conversation into a brand-new chat that replays it (`POST /api/chat/fork`,
  `upto=N` keeps only the first N user turns) — the source keeps running,
  untouched. Every message of yours also carries **Fork from here** and **Cut chat
  after here**: a cut archives the full chat to History first, and every open
  window replays the shorter one (files on disk are untouched; `/rewind` does that).
- A finished worker on the Agents tab has **Copy report** (the whole report, not the
  cut one main saw) and **Re-run**, which starts the same job again in the background.

## Install

Nothing to install. Requirements:

1. Python **3.10+** on PATH (`python --version`). On Windows, `godgpt.bat` finds a
   usable interpreter for you (see [Troubleshooting](#troubleshooting) if `python` is
   the disabled Microsoft Store alias).
2. A model server: [Ollama](https://ollama.com) or any OpenAI-compatible one.

Optional:

```
pip install pillow      # shrinks big images before sending them to the model
```

(`uv` works fine too: `uv run --python 3.12 -m godgpt --help` from the repo root.)

## Free hosted providers (presets)

GodGPT ships a catalog of LLM APIs with permanent free tiers, taken from
[mnfst/awesome-free-llm-apis](https://github.com/mnfst/awesome-free-llm-apis)
(snapshot 2026-12-13). All of them run through the OpenAI-compatible client.

- **Recommended:** groq, gemini, openrouter, nvidia, cohere, cloudflare (needs `--account-id`),
  zai, axforge and vaaya. ovh and kilo need no key at all.
- **More** (read the caveats): aion, gonka, inpherio, runcrate, llm7, modelscope and siliconflow.

```bat
:: table of presets, their key env var and caveats
godgpt.bat --list-presets
:: keyless
godgpt.bat --preset ovh -p "hello"
:: key taken from the preset's env var
set GROQ_API_KEY=gsk_...
godgpt.bat --preset groq
```

The same presets appear in **Settings** (VS Code and the `/m` phone page):

- **Free provider preset** fills in the URL, model and limits.
- **Create profiles from presets…** creates many profiles in one go, one per provider, each with its own key.
- **Save as my preset** adds your own entries. Presets you add are stored in `~/.godgpt/providers.json`
  (`{"presets": [...]}`). That file never holds a key.

How the base URL is used: a bare root such as `http://host:8080` gets `/v1` appended. A URL with a path,
such as `.../openai/v1`, `.../v1beta/openai` or `.../api/paas/v4`, is used as it is.

Free tiers change often and some log or train on prompts. Check each preset's notes before using it.

### One "Free" profile that switches by itself

Pick the built-in profile **Free (auto-switch)** (or `--provider free`, `--preset free`) and GodGPT
routes every request to a free provider. When one returns a rate limit, quota, auth error or outage,
the request moves to the next one, which cools down for a while (429: Retry-After or 60 s; quota: 1 h;
bad key: until restart). The cooldowns are shared by every chat and worker.

- **Pool:** keyless presets (ovh, kilo) always join. A keyed preset joins once its key is set, either in
  its env var or in the **Free pool** panel shown in Settings when the provider is `free`. Keys entered
  there are stored as `free_keys` in the user file's `project_secrets`, never in `godgpt.json`, and
  `/api/config` only reports which ids have one.
- **Order:** catalog order, or set `free_order`; leave presets out with `free_exclude`. Cloudflare also
  needs `free_accounts: {"cloudflare": "<account id>"}`.
- **Pinning:** model `auto` uses the whole pool; `groq` or `free:groq` tries Groq first;
  `groq/openai/gpt-oss-20b` also picks the model. Workers can use `task.model "free"` the same way.
- A reply that already started streaming is never switched mid-answer.

## Configuration

Precedence (later wins): built-in defaults → config file → env vars → CLI flags.
Config file: `./godgpt.json` (or `--config PATH`, or `~/.godgpt/config.json`;
`GODGPT_CONFIG` also selects it). Copy `godgpt.json.example` and edit.

```json
{
  "provider": "ollama",
  "base_url": "http://localhost:11434",
  "api_key": "",
  "model": "qwen3:8b",
  "tool_mode": "auto",
  "vision": true,
  "context": 16384,
  "roles": {
    "worker": { "model": "qwen3:4b" },
    "summarizer": { "model": "qwen3:4b" }
  },
  "safety": "ask",
  "allowed_tools": [],
  "self_improve": true,
  "auto_rag": true,
  "parallel_reads": true,
  "orchestrator_model": "",
  "image_gen": { "base_url": "", "api_key": "", "model": "" }
}
```

| Key | Meaning |
|---|---|
| `provider` | `"ollama"`, `"openai"` (any OpenAI-compatible server), `"claude-cli"` (Claude Code subscription, no API key) or `"free"` (auto-switching pool of free hosted presets) |
| `base_url` | Server root — Ollama root (`http://localhost:11434`), or vLLM root **without** `/v1` (both forms are accepted) |
| `api_key` | Sent as `Authorization: Bearer …` (required by OpenAI-compatible servers; vLLM accepts any non-empty value like `"EMPTY"` unless you set one) |
| `model` | Default model for answering/planning; `""` = **auto** — the first id the server's `/v1/models` (or `/api/tags`) offers, resolved once at startup |
| `tool_mode` | `auto` (default) \| `native` \| `prompt` (text blocks) |
| `vision` | `true` = the model gets real image parts; `false` = images arrive as stub notes |
| `context` | Context window: sent to Ollama as `num_ctx` and used for the compaction budget (`--num-ctx` / `GODGPT_NUM_CTX` override both) |
| `roles` | `worker` \| `summarizer` \| `planner` → partial endpoint overrides (`provider`, `base_url`, `api_key`, `model`, `tool_mode`, `vision`, `context`) — route roles to other models or servers; any other key defines a named profile the orchestrator can name in `task.model` ([Per-task model selection](#per-task-model-selection)). A company role (`builder`, `tester`, …) defined here also routes that job title's workers |
| `temperature` | Sampling temperature (default 0.2) |
| `max_tokens` | OpenAI-compatible only; `0` = server default |
| `max_steps` | Tool-call steps per user message, main agent (default 50) |
| `worker_max_steps` | Steps per subagent task (default 15) |
| `max_workers` | `task` workers that run at the same time per fan-out (default 4); more tasks than that are queued |
| `max_delegate_depth` | Worker levels: `1` flat (default), `2` = managers staff their own team |
| `max_total_workers` | Live workers tree-wide at once (default 0 = unlimited) |
| `worker_roles` | Custom departments: `{name: {persona, tools}}` usable as `task.role` |

The four org knobs above (`max_workers`, `max_delegate_depth`, `max_total_workers`,
`worker_roles`) are also live-editable: `GET/POST /api/config` exposes them and the
extension's Settings tab has a field for each, so you can grow or flatten the org
mid-session without restarting the server.

| Key | Meaning |
|---|---|
| `max_result_chars` | Tool results truncated to this (default 6000) |
| `tool_result_chars` | Per-tool overrides of that cap, e.g. `{"run_command": 4000, "read_file": 12000}` — what one call may dump into the window |
| `compact_ratio` | Compact history above `ratio × context` (default 0.72) |
| `keep_alive` | Ollama `keep_alive` (default `5m`) |
| `think` | Ollama `think` option: `true` / `false` / omit |
| `request_timeout` | Seconds per HTTP request (default 300) |
| `safety` | `ask` \| `auto` \| `yolo` |
| `allowed_tools` | Pre-approved rules: `"edit_file"`, `"run:git"`, … |
| `root` | Project root everything is jailed to (default `.`, flag `--root`) |
| `image_gen` | `{base_url, api_key, model}` for the `generate_image` tool; or `{provider: "comfyui", base_url, workflow}` for a ComfyUI server |
| `audio_transcription` | `{base_url, api_key, model}` of any OpenAI-compatible `/v1/audio/transcriptions` server (whisper.cpp, faster-whisper, OpenAI) — attached audio becomes text before the model sees it |
| `stt` | `{model, language, device, compute_type, enabled, groq}` — local faster-whisper, the **default** dictation backend; `model` default `base`, needs `pip install faster-whisper`; `enabled: false` disables the local leg; `groq: true` arms the Groq server leg (off by default, needs a `free_keys.groq` key) |
| `claude_command` | path to the Claude Code CLI for the `claude-cli` provider (default `claude`) |
| `self_improve` | auto-improvement master switch (default `true`): memory injection + post-run self-review reflector ([Auto-improvement](#auto-improvement--the-agent-gets-smarter)) |
| `auto_rag` | with no RAG sources configured, auto-index `docs/` and README-like files in the background (default `true`) |
| `parallel_reads` | run independent read-only tool calls concurrently (default `true`) |
| `orchestrator_model` | model id or named profile: workers that hit their step limit or crash retry once on it (default `""` = off) |
| `fallback_models` | ordered list of model ids the **main agent** falls back to when its model errors before streaming anything (up to 8); the first one that answers sticks for the run (default `[]` = off) |
| `resume_session` | a restarted `--serve` reloads `.godgpt/session.jsonl` and continues the conversation (default `true`) |
| `rag_sources` | seed list of RAG sources: `"docs"` or `{"path": "docs", "glob": "*.md"}` — the live list lives in `<root>/.godgpt/rag.db`; edits never rewrite this file |
| `rag` | `{auto, k, embed_base_url, embed_model, embed_api_key, embed_prefixes, archive_keep}`: auto-injection on/off, hits per message (default 3), optional embeddings for hybrid search, chat-archive rotation length (newest N files kept, default 40, `0` = keep all) |
| `mcp_servers` | `{name: {command, args, env, enabled}}` — external MCP servers launched on demand (edited under **Settings → MCP servers**; runs only in a trusted folder) |
| `plugins` | load third-party tool plugins from `.godgpt/plugins/*.py` (default `true`) |
| `tool_search` | lazy tool discovery: ship only the core tool schemas per request, find the rest with `search_tools` (default `true`; `false` = every schema on every request) |
| `core_tools` | extra always-loaded tool names alongside the built-in core set (default `[]`) |
| `claude_enabled` | opt-in switch for the `claude-cli` provider (default `false` — nothing launches your subscription by accident) |
| `auto_restart` | dev mode: a supervised `--serve` restarts itself when `godgpt/*.py` changes on disk (default `false`) |
| `port` / `host` | `--serve` bind port/host (defaults **8712** / `127.0.0.1`; the CLI flags win) |
| `folders` | folders the `/m` phone page may switch the server to (`"D:/Projects/*"` = every subfolder) |
| `phone_port` | port the phone page is offered on beside every `--serve` (default 8720, `0` = off) |
| `phone_https` | serve the phone page over HTTPS with a self-signed cert from `~/.godgpt/phone_tls/` (default `false`; phones need a secure context for the mic) |
| `free_keys` / `free_accounts` / `free_order` / `free_exclude` / `free_models` | the `free` provider: per-preset keys (secrets — user file only), Cloudflare account ids, rotation order, presets kept out, per-preset model priority (see [Free hosted providers](#free-hosted-providers-presets)) |

### Settings profiles

Save the whole Settings page (server, model, API key, safety, roles, MCP servers, limits)
under a name and set up other projects from it: **Settings → Profile**, pick one,
**Use in this project**. The same from the chat or the REPL: `/profile` lists them,
`/profile save <name>`, `/profile use <name>`, `/profile global` (follow the global
settings again), `/profile delete <name>`.

- Using a profile copies it into the project's `godgpt.json`. Changing the profile or the
  global settings later does not change projects that are already set up.
- Profiles live in `~/.godgpt/profiles.json`. API keys stay in `~/.godgpt/` as well, stored
  per project: they are never written to the project folder, and a key saved for one
  project does not replace the global one.
- `allowed_tools` and `worker_roles` belong to the project and are not part of a profile.

### Env vars

`GODGPT_PROVIDER`, `GODGPT_BASE_URL`, `GODGPT_API_KEY`, `GODGPT_MODEL`,
`GODGPT_TOOL_MODE`, `GODGPT_WORKER_MODEL`, `GODGPT_SUMMARIZER_MODEL`,
`GODGPT_SAFETY`, `GODGPT_NUM_CTX`, `GODGPT_CONFIG`, `GODGPT_CLAUDE_CMD`,
`GODGPT_SELF_IMPROVE` (`0` disables the reflector/memory injection), `NO_COLOR`,
`GODGPT_TRUST=1` (trust every project folder, see [Safety](#safety); for CI).

### Running against vLLM

Start the server **with tool support**:

```bash
vllm serve Qwen/Qwen3-14B --enable-auto-tool-choice --tool-call-parser hermes
```

(newer vLLM images use `--tool-call-parser qwen3` instead of `hermes` for Qwen3 —
check `vllm --help`; pick whichever your image knows).

```json
{
  "provider": "openai",
  "base_url": "http://127.0.0.1:8000",
  "api_key": "EMPTY",
  "model": "Qwen/Qwen3-14B",
  "tool_mode": "auto",
  "vision": false,
  "context": 32768,
  "roles": {
    "worker": { "model": "Qwen/Qwen3-4B" },
    "summarizer": { "model": "Qwen/Qwen3-4B" }
  }
}
```

If you forget `--enable-auto-tool-choice` (or the parser flag), the server answers 400
as soon as a request carries tools — GodGPT2 detects exactly that, retries the same turn
in text-block mode and keeps working. You lose a little reliability, nothing more; set
`"tool_mode": "prompt"` to skip the attempt.

### Driving your Claude Code subscription (`claude-cli`)

> **⚠ ToS risk — read before enabling.** Anthropic's Consumer Terms and Usage
> Policy restrict using consumer Claude subscriptions (claude.ai / Claude Code
> plan) through third-party tools and automated pipelines; enforcement ranges
> from rate limits to account suspension, and the rules change. This provider
> is **opt-in and off by default**, uses only the CLI's own public flags, and
> counts against *your* subscription — but if you enable it, you accept that
> risk yourself. If that worries you, use an API key (`ANTHROPIC_API_KEY` with
> the `openai`-style or Anthropic API billing, which is explicitly licensed for
> programmatic use) or any local model — the harness is tuned for those anyway.

```json
{ "provider": "claude-cli", "model": "sonnet" }
```

With `claude` installed and logged in — no `api_key` anywhere, usage counts against
your subscription — GodGPT keeps the agent loop, its tools, its jail and its history,
and uses the CLI purely as a text oracle: each turn serializes the conversation to
`claude -p --output-format stream-json --max-turns 1` and parses the reply back. Claude
Code's own tools, skills, MCP servers, hooks and system prompt are left out (about 16k
tokens less per call); a CLI too old for those flags gets `--disallowedTools` only. Session continuity is the
CLI's own memory: the first call opens a session (`--session-id`), later calls send
only the new messages (`--resume`); if compaction rewrote the history, a fresh session
opens instead of a corrupt resume.

- `model` takes the CLI's aliases: `sonnet`, `opus`, `haiku`, `best` (`--list-models`
  prints them). The CLI only writes text, so tool calls always travel as text blocks.
- Each call is a subprocess — fine for the main agent, wasteful for 4 parallel
  workers; keep the `worker` role on Ollama.
- Workers go to Claude (`task.model` `opus`, `sonnet`, `haiku`) only when your current
  request asks for it ("use opus workers"); otherwise the configured worker model runs. A
  bare "retry", "continue" or "both" keeps the request going; any other message without
  Claude in it ends it, and the model is only told about Claude while it holds. A
  `roles` profile that points at `claude-cli` is your own configuration and always works.
- A role whose own model is `opus`, `sonnet`, `haiku`, `best` or `opusplan` (for example
  `roles.worker.model: "opus"`) runs on the Claude CLI whatever server it points at, as
  long as `claude_enabled` is on. A full `claude-…` id there stays on its server, since an
  OpenAI-compatible proxy may serve it.
- A Claude worker compacts at Claude's own context window, as the CLI reports it
  (200k until its first reply), not at the main model's. A `context` on the profile wins.
- When the subscription's usage limit is reached, the call is not retried and no
  replacement worker starts; `fallback_models` still apply to the main agent.
- CLI not on PATH: `claude_command` in config, `--claude-command PATH`, or
  `GODGPT_CLAUDE_CMD`.

### Role routing (big brain, small hands)

One endpoint config, different models per job:

```json
{
  "model": "qwen3:14b",
  "roles": {
    "worker":     { "model": "qwen3:4b" },
    "summarizer": { "model": "qwen3:4b" }
  }
}
```

The 14B answers and plans; 4B workers investigate the codebase in parallel; a 4B
compacts the history when it nears the window. Quick overrides without a config file:
`--worker-model qwen3:4b` or `GODGPT_WORKER_MODEL=qwen3:4b`
(also `GODGPT_SUMMARIZER_MODEL`).

### Per-task model selection

Role routing gives every worker the same model; the orchestrator can also pick one
**per task**. Whenever it has the `task` tool, the main agent's system prompt carries
the menu — the default worker model, every `roles` entry as a named profile with its
provider/model/server, and a note that any other model id the server hosts works —
and it chooses on its own: a small fast model for mechanical jobs (grep, list files,
summarize one file), the strongest model for design, debugging and multi-step
reasoning. No user prompt involved; each `task` entry just gained an optional
`model`, so one fan-out can mix tiers:

```json
{
  "model": "qwen3:8b",
  "roles": {
    "worker":     { "model": "qwen3:4b" },
    "summarizer": { "model": "qwen3:4b" },
    "smart":      { "provider": "openai", "base_url": "http://127.0.0.1:8000",
                    "api_key": "EMPTY", "model": "Qwen/Qwen3-32B" }
  }
}
```

```tool
{"name": "task", "arguments": {"tasks": [
  {"prompt": "list every TODO comment under src/"},
  {"prompt": "find all callers of parse_chunk()", "model": "qwen3:14b"},
  {"prompt": "design the retry/backoff scheme for downloader.py", "model": "smart"}
]}}
```

A name that is a key of `roles` uses that named profile **whole** — provider, url and
model included, so the task can land on a different server; any other string is a raw
model id on the worker role's server; omit `model` for the plain worker role. Each
distinct model gets its own provider session (with `claude-cli`, one CLI session per
model).

## Media

- `/img <path>` attaches an image to your next message; `/files <paths…>` attaches
  several. Big images are shrunk to ≤1568px on the long edge when Pillow is installed
  (the common vision encoder cap) — without Pillow they're sent as-is.
- The model only **sees** images when `vision` is `true` and the model is a vision
  model. With `vision: false` the attachment degrades to a stub note
  (`[image foo.png, 812 KB — NOT shown to the model …]`) instead of crashing.
- Audio files are **transcribed** to text before the model sees them when
  `audio_transcription` points at an OpenAI-compatible `/v1/audio/transcriptions`
  server (whisper.cpp, faster-whisper, OpenAI) — in the REPL (`/files`) and in the
  webview alike. Without it (and for video) they attach as stub notes.
- **Voice input (dictation)**: the 🎙 button in the VS Code chat composer and on the
  `/m` phone page records and transcribes **live** — the take is cut into 4-second
  segments that the server transcribes (`POST /api/transcribe`) while you keep talking,
  so words land in the composer during the recording; the transcript is never auto-sent.
  While it listens you see a live waveform next to
  the button, and tapping again while the permission prompt is still open cancels the
  start instead of hot-mic-ing you later. Backend chain: (1) the `audio_transcription`
  endpoint if set, (2) **local faster-whisper** (the `stt` config; first run downloads
  the model) — the default, so dictation stays on your machine, (3) Groq whisper
  (`whisper-large-v3-turbo`) **only if you arm it** with `"stt": {"groq": true}`;
  holding a `free_keys.groq` key is not enough. Works with Italian + English — any
  language faster-whisper/Groq support; auto-detected unless `stt.language` is set. On the `/m` page the browser's Web Speech API is the
  last-resort fallback. Mic capture inside the VS Code webview can be blocked by
  Electron permissions — the `/m` page in a real browser always works.
  **Phones need HTTPS**: Chrome hands the microphone only to a secure context, so
  a phone on `http://<lan-ip>:port` is refused even when the site permission says
  allowed. Serve the page over HTTPS with a self-signed cert —
  `python -m godgpt --serve --host 0.0.0.0 --phone-https` (or `"phone_https": true`
  in godgpt.json) — then open the printed `https://…` link and accept the
  one-time certificate warning; the cert lives in `~/.godgpt/phone_tls/`.
  `--phone` (Tailscale Serve) already provides a trusted HTTPS URL.
- Agents read images themselves with the `read_image` tool (returns a stub note and
  attaches the image when the endpoint has vision).
- `generate_image` calls the OpenAI-compatible `/v1/images/generations` endpoint from
  the `image_gen` config block (works with DALL·E-compatible local servers) and attaches
  the result. It is a `media`-level tool, so it asks first under `safety: ask`.
- **ComfyUI**: set `image_gen` to `{provider: "comfyui", base_url: "http://127.0.0.1:8188",
  workflow: "path/to/api_workflow.json"}` — the prompt is injected into the workflow's
  `CLIPTextEncode` node, size into `EmptyLatentImage`, seed into `KSampler`; the finished
  image is polled from `/history` and fetched via `/view`.

## RAG — knowledge you choose

Beyond what it can read in `--root`, the agent can know what **you** tell it to know:
docs, design notes, API references, style guides, whole folders of code — chunked
(~80 lines, overlapping), indexed, and retrieved when relevant.

- **Sources**: `/rag add docs "*.md"` in the REPL (the glob is optional), plus
  `/rag remove <path>`, `/rag rebuild`, `/rag search <q>`, `/rag status`; over HTTP,
  `GET /api/rag` (status) and `POST /api/rag` with `{"action":
  "add"|"remove"|"rebuild"|"search"|"embed_models"|"embed"|"embed_download", …}`; or the **RAG tab** in the VS Code
  extension. Paths are files or folders, jailed to `--root`. `rag_sources` in
  `godgpt.json` only seeds the list on first sight — the live list lives in
  `<root>/.godgpt/rag.db`, so edits never rewrite your config.
- **Ranking**: SQLite FTS5 BM25 out of the box — stdlib only, no model needed. Choose an
  embedding model and search becomes hybrid BM25 + cosine, rank-fused; embeddings stay
  strictly optional.
- **Embedding model**: pick it in the RAG tab (choose, *use*; *list models* asks a server)
  or with `/rag embed` (list), `/rag embed <model> [server url]`, `/rag embed off`.
  Two kinds:
  - **built in**, no server: `blink-code-16M` ([Minish](https://huggingface.co/minishlab/blink-code-16M),
    MIT), for code and technical English. *download & use*, or
    `/rag embed download blink-code-16M`, fetches 18 MB from Hugging Face once (checksums are
    checked) into `~/.godgpt/models`; GodGPT2 runs it itself, with or without numpy.
  - **on a server**: anything with an OpenAI-style `/v1/embeddings`: Ollama, vLLM, or a second
    `llama-server --embeddings`. An Ollama server can also download a model it lacks
    (*download with Ollama*, or `/rag embed download nomic-embed-text [server url]`).

  With no model chosen, or while its server is down, search is BM25 alone. A model on a server is
  tried once before it is saved (`rag.embed_base_url` + `rag.embed_model`), then the index
  is embedded in the background. Switching models re-embeds everything: vectors of two
  models are never mixed. Chunks are up to 4000 characters, so prefer a model with a
  context of 2048 tokens or more. Models that expect a prefix (`search_query: `,
  `passage: `, …) get it: nomic, e5, bge, mxbai, arctic, Qwen3 and EmbeddingGemma are
  recognized by name; for others set `rag.embed_prefixes` to
  `{"<model id>": ["<before a query>", "<before a document>"]}`. A key typed in the tab is kept in
  `~/.godgpt/embed_keys.json` and only sent to the server it was typed for.
- **Large indexes**: from 5000 embedded chunks on, vectors are grouped into cells with
  [e-means](https://arxiv.org/abs/2611.09501) and a search reads about a tenth of them.
  This makes search faster, not better: it aims for the same hits as a full scan. It needs
  `pip install numpy`; without numpy every search is a (slower) full scan.
- **Use**: on `--serve` runs every message you send is auto-prefaced with a
  `[Project knowledge]` block of the best hits (`rag.k`, default 3; `rag.auto: false`
  turns this off; short or repeated queries are skipped). Every run — REPL included —
  can also query the index on its own with the read-only `rag_search` tool.

`/rag rebuild` is incremental: files are sha-checked, so only new or changed ones are
re-chunked and deleted ones drop out of the index.

**Auto-RAG** (`auto_rag: true`, the default): a project with no sources configured yet
gets `docs/`, `doc/`, `wiki/`, `notes/` and README/ARCHITECTURE/CONTRIBUTING files
auto-indexed in the background on first use — knowledge retrieval works from the very
first run, zero setup. Remove those sources in the RAG tab and auto-seeding never
returns (the live list is the source of truth).

## Auto-improvement — the agent gets smarter

Three loops make every session cheaper than the last. All are off `self_improve`
(`true` by default) and live under `<root>/.godgpt/`:

- **Auto-memory** — the `remember`/`recall` tools keep a durable store
  (`memory.json`: lessons, facts, preferences, skills). The top entries are injected
  into the main system prompt every run, so the agent starts each session knowing
  what it learned in the last ones. After every substantial run — troubled *or*
  clean — a background **self-review reflector** (cheap summarizer model, tiny step
  budget, never blocks you) reads the transcript tail and writes at most two durable
  memories. The Memory tab shows, adds and forgets entries; `GET/POST /api/memory`
  exposes the same. Every write also refreshes `memory.md`, a markdown twin that is
  auto-registered as a RAG source — so memories become BM25/embedding-searchable
  knowledge (`rag_search`), not just the small always-injected block. Removing that
  source in the RAG tab is a durable opt-out.
- **User instructions (CLAUDE.md)** — like Claude Code, GodGPT2 reads instruction
  files you write: `~/.godgpt/CLAUDE.md` (everywhere), then `CLAUDE.md` /
  `.claude/CLAUDE.md` / `CLAUDE.local.md` from the project up to the drive root
  (`AGENTS.md` is used at a level only when none of those exist there). `@path/file`
  imports expand inline (guarded, max 4 hops). `/init` drafts the file; a REPL line
  starting with `# ` quick-adds a bullet. The rendered block lands in every system
  prompt (cached, mtime-checked).
- **Auto-skill** — when a run discovers a *working procedure* (how to screenshot the
  webview, how to release, which env var the tests need), the reflector saves it as a
  `skill` memory: a step-by-step recipe that gets injected next time, so the agent
  replays competence instead of rediscovering it.
- **Delegation reflection** — before each `task` fan-out the main agent weighs
  whether spawning workers pays for itself (independent, context-heavy reads: yes;
  one focused read or work needing its own context: no), and after the fan-out notes
  in one line whether it did. Workers that run out of budget resume with their own
  progress and a doubled budget; workers that still fail escalate once to
  `orchestrator_model` if set.
- **Manual review** — the reflector only fires when a run showed friction or substance.
  `python -m godgpt --review` forces it right now on the last session: it replays
  `.godgpt/session.jsonl`, runs the same summarizer pass, and writes whatever
  lessons/skills it finds. Useful after a session where the auto-heuristics stayed
  quiet but you know something was learned.

## Hooks & custom commands

**Slash commands in the webview**: anything starting with `/` sent from the VS
Code chat is answered by the server itself — `/plan`, `/compact`, `/undo`,
`/rewind [n]`, `/capture [id]`, `/clear`, `/context`, `/model [name]`, `/yes`,
`/tools`, `/allow <rule>`, `/vision on|off`, `/init`, `/note <rule>`,
`/profile <sub>`, `/trust [off]`, `/plugins`, `/jobs`,
`/memory [list|add [kind] <text>|forget <id>|search <q>]`,
`/commands`, `/help`, and your custom `.godgpt/commands/*.md` (those expand into
a prompt and run normally). Unknown commands say so instead of burning a model
call. A blue **PLAN** chip appears in the header while plan mode is on; click it
to toggle.

**Hooks** (`.godgpt/hooks.json`) run your shell commands around every tool call —
the Claude Code contract, kept small:

```json
{ "PreToolUse":  [{"matcher": "run_command", "command": "python tools/guard.py"}],
  "PostToolUse": [{"matcher": "edit_file",   "command": "npm run lint --silent"}] }
```

Each match gets a JSON payload on stdin (`event`, `tool`, `args`, plus `result`/`ok`
for PostToolUse) and `GODGPT_HOOK_*` env vars. A **PreToolUse exit 2 blocks the
call** and stderr becomes the reason the model sees, so it can adjust and retry;
PostToolUse non-zero appends a note to the tool result. A PreToolUse hook that
hangs or is cut short by Stop blocks the call (no verdict, no tool); a failing
PostToolUse hook never breaks the run. Hooks run only in a
[trusted folder](#safety).

**Custom commands**: any `.godgpt/commands/<name>.md` becomes `/<name>` in the REPL.
The file body is the prompt; `$ARGUMENTS` (all args) and `$1` (first word) expand,
optional `---` frontmatter is stripped. `/commands` lists them.

**Skills** (`.godgpt/skills/<name>/SKILL.md`, or `~/.godgpt/skills/` for all
projects): step-by-step recipes with progressive disclosure — only the name and
frontmatter `description:` are injected into every system prompt (the index);
the body loads only when the agent calls the `skill` tool. A library of long
procedures therefore costs almost no tokens. Project skills override user skills
of the same name. The library has a producer too: the `skill_save` tool lets the
agent (and the post-run reflector, in auto/yolo sessions) deposit a recipe right
after it successfully executed a non-obvious procedure.

**Agent files** (`.godgpt/agents/<name>.md`): every file becomes a `task.role`
the orchestrator can staff — the body is the persona, optional frontmatter
`tools: run_command, edit_file` grants the toolset (Claude Code's
`.claude/agents/`, merged over `worker_roles` config).

**Tool plugins** (`.godgpt/plugins/*.py`, or `~/.godgpt/plugins/` for every
project): a file exposing a `TOOLS = [Tool(...)]` list joins the same registry
as the built-ins — same schemas, same approval levels (a `write` plugin still
asks in `ask` mode), same worker rules. `Tool` is injected into the module
namespace, so no import is needed. A plugin that crashes on import is skipped
with a note (`/plugins` shows what loaded and what failed); name collisions with
built-ins are refused. `"plugins": false` in godgpt.json disables the loader.
A plugin is arbitrary Python at import time, so a project's plugins load only in a
[trusted folder](#safety); the ones in `~/.godgpt/plugins/` are yours and always load.

**Checkpoints** (`/undo`): before every `write_file`/`edit_file` the previous
bytes land in `.godgpt/ckpt/<turn>/`, one directory per agent turn (last 10
kept). `/undo` restores exactly what the last turn touched — modified files go
back to their pre-turn state, files the turn created are deleted. No shadow git
repo, best-effort: a failed snapshot never blocks the write itself.

## Benchmarks & comparison

### How it stacks up against Claude Code and Copilot

Feature checklists are cheap; the honest framing is *what each tool is for*:

| | **GodGPT2** | **Claude Code** | **GitHub Copilot** |
|---|---|---|---|
| What it is | harness that empowers *your* models | Anthropic's official agent, Anthropic's models | IDE autocomplete/chat, OpenAI/Anthropic/Google models |
| Models | any Ollama / vLLM / OpenAI-compatible server; small models are the point | Claude only (subscription/API) | curated cloud list, no local models |
| Cost per token | $0 on your own hardware; or your Claude subscription via `claude-cli` | API tokens or subscription quota | subscription |
| Privacy | everything stays on your machine (no telemetry, no content filter) | code goes to Anthropic | code goes to GitHub/the model vendor |
| Small-model support | the core design: prompt-mode tool calls, JSON repair, auto-downgrade, loop breaker | assumes a frontier model | assumes a frontier model |
| Self-improvement | auto-memory + auto-skill + reflector (`--review`), injected into every prompt **and RAG-indexed** | CLAUDE.md is static instructions you write | none persistent |
| User instructions | CLAUDE.md / AGENTS.md hierarchy + `@imports` + `/init` + `# ` quick-add | CLAUDE.md (the origin of the idea) | rules files |
| Extensibility | hooks (`.godgpt/hooks.json`), custom slash commands, skills with progressive disclosure | hooks/commands/skills (the origin) | none |
| Role routing | per-role and per-task model picks (big brain, small hands) | one model per session | one model per request |
| Orchestration | parallel `task` workers, budgets, escalation | subagents (similar idea) | none |
| Measurement | built-in `--bench` suite, JSON history to diff runs | none shipped | none shipped |
| Extensibility | ~1.5k lines of plain Python you can edit | closed source | closed source |

Where they win honestly: Claude Code ships Anthropic's tuned system prompts and tool
descriptions for Claude-class models, and its model is simply stronger than anything
you'll run on a laptop. Copilot's autocomplete latency-in-the-IDE is a product GodGPT2
doesn't try to be. GodGPT2's bet is the opposite corner: **the harness is the product** —
a small local model driven by good scaffolding (memory, RAG, delegation, compaction,
benchmarks) closes more of the gap than raw model access alone, and unlike both
competitors you can *measure* that claim:

### Measuring it: `--bench`

```
python -m godgpt --bench                 # full suite on the configured model
python -m godgpt --bench --task edit-file --task search-needle
python -m godgpt --bench --bench-compare # diff against the previous run
python -m godgpt --bench --bench-history # per-run history log (org size, cost trend)
python -m godgpt --bench --bench-list    # show task ids
```

**Head-to-head with Claude Code**: `--bench-claude` runs the *same* tasks, with
the *same* Python pass/fail predicates, headless through the Claude Code CLI
(`claude -p`, permissions bypassed in the disposable workspace; prompts are
translated 1:1 for tool vocabulary, never simplified). It reports what the same
outcome costs: real USD from the CLI's own JSON plus subagents spawned.
`--bench-versus` prints the side-by-side table per task — pass, seconds, tokens,
$ — from the two saved runs (or fresh, combined with `--bench-claude`). Tasks
that need a GodGPT-only feature (the six `moat` tasks: fresh-agent memory
injection, the skill library, checkpoints, the org artifact, unattended mode,
background-job orchestration — plus the memory round-trip)
are marked n/a on the Claude side with the missing capability named, not failed.
The Claude Code cells pin the `opus` model alias by default (`--claude-model`
overrides).

```
python -m godgpt --bench                 # your harness + your model
python -m godgpt --bench-claude          # Claude Code, same tasks/checks
python -m godgpt --bench-versus          # the side-by-side table
```

A fixed suite of twenty-one deterministic tasks (read-answer, create, edit, search, shell,
plan+write, delegate-to-worker, memory round-trip, a builder-role worker, a
manager that must staff its own two-researcher team, wave relays, a needs-DAG,
a four-way fan-out merge, two disjoint builders, and six **moat tasks** that
score capabilities only this harness has — memory injected into a *fresh* agent,
skill-library replay, automatic pre-write checkpoints, the worker-report org
artifact, unattended `ASSUMED:` mode, and background-job orchestration) runs each in a throwaway workspace
jailed under `.godgpt/bench/`. Pass/fail is a Python predicate over the
workspace and the final answer — never an LLM judge — so numbers are comparable across
providers and across harness versions. Each run prints per-task time, tool calls,
failures, org size (workers spawned, tree depth) and real tokens, and saves
`.godgpt/bench/latest.json` (rotating the old one to `previous.json`);
`--bench-compare` then diffs the two: pass/fail flips on the tasks both runs share,
and >25% cost drift (skipped when the task sets differ, so a subset run never looks
like a regression — subset runs save to `subset-latest.json` and compare against the
last full run, keeping the full-run pair pristine). Every run also appends one line
to `.godgpt/bench/history.jsonl`; `--bench-history` shows the trend — pass rate,
seconds, tools, workers, depth, tokens, model and harness version per run, tagged
`[full]`/`[subset]`. So you can diff yesterday's model or yesterday's harness against
today's. To compare against a baseline, run the same suite
through a different provider — e.g. `--provider claude-cli --model sonnet` drives your
Claude subscription through the identical harness, isolating *model* differences;
harness differences show up as tasks gained/lost between two GodGPT2 versions.

### External validity: SWE-bench (`--bench-swe`)

Our own suite is self-authored, so it can only show *relative* progress. SWE-bench
Verified is the community's benchmark: 500 real GitHub issues, scored by running
each repo's **real tests** (`FAIL_TO_PASS` / `PASS_TO_PASS`) inside the official
per-instance Docker image — no LLM judge anywhere, the same rule this repo's
`--bench` follows. `--bench-swe` is the adapter: it fetches instances from the
public dataset, runs **one headless GodGPT2 call inside each official image**
(GodGPT2 is stdlib-only, so the whole agent mounts read-only at `/opt/godgpt`
with `PYTHONPATH=/opt/godgpt` — no install step in the image, which is exactly
what the zero-dependency property buys), captures `git diff` as the model patch,
and writes a standard predictions JSONL. **Scoring is the community's own
harness**, never ours:

```
python -m godgpt --bench-swe --swe-dry --swe-limit 3   # dataset + docker cmds, runs nothing
python -m godgpt --bench-swe --swe-limit 5 --swe-model <m> --swe-port 8080
# add --swe-workers 3 to run instances in parallel containers (~1-2 GB each)
# add --swe-dataset Lite for the 300-instance SWE-bench Lite split (default: Verified)
python -m godgpt.swe_score --predictions_path .godgpt/bench/swe-predictions.jsonl \
    --max_workers 2 --dataset SWE-bench/SWE-bench_Lite -id my-run   # printed by the adapter
```

Two protocol rules learned the hard way on 2026-12-09, both enforced by the
adapter itself: **the agent containers are air-gapped** (an `--internal`
Docker network plus one socat sidecar that forwards *only* the model API —
with internet access the agent fetches upstream fix commits from GitHub and a
20-instance subset scored an impossible 20/20), and **on Windows scoring must
go through `godgpt.swe_score`** (swebench writes `eval.sh` CRLF; bash inside
the container then dies on `\r` and every instance scores unresolved).
How a scorer report maps to the paper row: `docs/PAPER.md` §5.9.

Status, honestly (2026-12-04): the adapter is shipped and a **pilot n=12 ran
end-to-end** — GodGPT2 + Qwen3.8-Flash-Next resolved **0/12** under the community
scorer (5 empty patches, 6 patches that broke imports, 1 applied-but-wrong; zero
infrastructure failures). Read this as a **floor probe, not the product benchmark**:
SWE-bench Verified separates frontier *models* through minimal scaffolds, while
this repo's thesis is the *harness* axis at the sub-frontier — and its protocol
cannot even express the mechanisms our own suite scores (memory, delegation,
background jobs). For scale: the official leaderboard's untrained small-model
reference is Qwen2.5-Coder-32B at 9.0%; frontier scaffolds sit at 74–77%. The
failure anatomy (import-time crashes the agent never ran its own tests to catch)
points at the next scored step: a test-running loop inside the container. A
scaffold-vs-scaffold control (same model + instances through a minimal
mini-SWE-agent-style bash scaffold) also scored **0/12** — at this model tier
the scaffold axis is flat, which is exactly why SWE-bench is our floor probe and
our suite stays the product ruler. Full analysis: PAPER §5.9; artifacts
`swe-predictions.jsonl`, `swe-pilot-report.json`, `swe-react-report.json`,
`swe-community-verified.json`. A full **Lite** run (300 instances, upgraded
scaffold, air-gapped agent containers) is in flight 2026-12-09; protocol and
the two contamination-class bugs it exposed are documented in PAPER §5.9b.

Measured, 2026-12-02, full 15-task suite: **GodGPT2 + local Qwen3.8-Flash-Next
15/15 in 137 s, 18 workers, $0** vs **Claude Code (sonnet) 14/14 in 178 s
(memory-loop n/a — no persistent memory), 13 subagents, $3.99**. On the 8
multi-agent tasks alone: 8/8 in 135 s vs 8/8 in 136 s ($3.19). Same tasks, same
predicates. The harness gap closed enough that a free local model keeps pace
with a frontier model at this scale; Claude's edge (raw reasoning) shows on
harder open-ended work, while its *integration* costs do not: subprocess-per-call
latency and per-task dollars are real on every run.

### Separating the harness from the model: `--bench-matrix`

A head-to-head between two agent CLIs answers two questions at once, which is
the honest weakness of any single versus-table: when GodGPT beats Claude Code,
was it the *harness* (agent loop, tools, delegation) or the *model* behind it?
`--bench-matrix` scores the same suite on all four cells of the grid, so each
axis can be read on its own:

| | Qwen (local) | Claude (subscription) |
|---|---|---|
| **godgpt** | your loop, Qwen | your loop, Claude (`--provider claude-cli`) |
| **claude-code** | Claude Code driving Qwen | Claude Code as shipped |

Read a **row** for the harness effect (model held fixed), a **column** for the
model effect (harness held fixed). Both directions are possible because neither
CLI is married to its vendor's model:

* GodGPT takes any OpenAI-compatible endpoint via `--base-url/--model`, or your
  Claude subscription as the *model* inside our loop via `--provider claude-cli`.
* The Claude Code CLI takes any Anthropic-compatible endpoint through
  `ANTHROPIC_BASE_URL` + `ANTHROPIC_AUTH_TOKEN` — so Claude Code's own agent
  loop, its own subagents and its own tool descriptions can be pointed at a
  local vLLM/LM Studio server serving Qwen.

```
python -m godgpt --bench-matrix --matrix-per-task \
    --qwen-base-url http://127.0.0.1:8080/v1 --qwen-model Qwen/Qwen3.8-Flash-Next \
    --claude-base-url http://127.0.0.1:8080
python -m godgpt --matrix-show            # re-print the saved grid, run nothing
```

`--claude-base-url` is what makes the Qwen-in-Claude-Code cell possible; leave
it out and the Claude column falls back to the CLI's own login (a local server
does not host `claude-*` model ids). Cells whose model cannot be reached are
skipped rather than failed, so the same command works on a box with only one
endpoint up. The grid is written to `.godgpt/bench/matrix-latest.json` after
*every* cell, so a run that takes an hour can be polled with `--matrix-show`
while it is still going. `--matrix-per-task` adds a per-task pass/fail column
for every cell, which is where you see *which* tasks a harness wins rather than
just the aggregate.

Measured, 2026-12-03 (v0.1.72, full 20-task suite including the five `moat`
tasks, one machine, consecutive cells, Claude cells pinned to `opus`; the
suite has since grown to 21 tasks with `bg-orchestration` — the next matrix
run refreshes these cells):

| harness \ model | Qwen3.8-Flash-Next (local) | Claude opus |
|---|---|---|
| **godgpt** | **20/20, 165 s, $0** | 20/20, 314 s (subscription) |
| **claude-code** | 14/14\*, 306 s, $5.13 | 14/14\*, 155 s, $2.87 |

\* 6 tasks are n/a on the Claude side (memory round-trip + the five moat
tasks), so 14 are scorable. The moat tasks — fresh-agent memory injection,
skill-library replay, automatic checkpoints, the worker-report org artifact,
unattended `ASSUMED:` mode — are where **only GodGPT2 can pass at all**: 5/5
for GodGPT2 on either model, 5/5 n/a for Claude Code. Read the grid: the
harness row (model fixed) still halves wall time on the shared tasks and adds
six tasks the competitor's architecture cannot attempt; the frontier column
buys speed on Claude Code's own loop (opus beats the local server's raw
latency) but every run costs real dollars while the local cell costs $0.

Replication on the current 21-task suite (2026-12-04, v0.1.78, local cell
only): **21/21 in 154 s, 73 tool calls, 19 workers, 0 failed calls, $0** —
including the new `bg-orchestration` moat task (background job started,
supervised mid-turn, output harvested; n/a on Claude Code). Re-replicated on
v1.0.6: **21/21 in 157 s, 0 failed calls** — client-side releases don't move
the loop.

### Public validity: Terminal-Bench

For a number the community can check, GodGPT plugs into Terminal-Bench
(laude-institute): real tasks in real Docker sandboxes, scored by each
task's own pytest suite. The adapter `godgpt_agent.py` runs the real
headless loop inside the sandbox; `claude_code_qwen_agent.py` runs Claude
Code against the *same* model, so the row difference is harness effect.
Measured 2026-12-05 on a 6-task core subset (Qwen3.8-Flash-Next in both
harnesses): **godgpt 6/6 in 5.5-97 s/task vs Claude Code 4/6 in 200-390
s/task** (npm-install overhead included). Setup, exclusions and the
the adapter scripts and Windows-host patches are study artifacts kept
with `docs/PAPER.md` §5.10, not in the runtime package; the full 63-task
head-to-head results land in `.godgpt/tbench-runs/`.

### Splitting the table: parity vs moat, and sweeping smaller models

Comparing pass rates across *different* task sets is how agent benchmarks lie.
Two rules are now structural in every table (`--bench-versus`,
`--matrix-per-task`):

* **SHARED TASKS** — the 14 tasks every harness can attempt, scored with
  identical prompts and predicates, get their own totals line. That is the
  parity number; nothing else is.
* **MOAT TASKS** — the seven GodGPT-only capabilities (memory round-trip,
  fresh-agent memory injection, skill replay, checkpoints, the org artifact,
  unattended mode, background-job orchestration) print in a separate section,
  n/a on the other side with the missing capability named, and are *never*
  counted in a parity total.

`--bench-sweep` answers the smaller-models question directly: it runs the
**shared task set** across a ladder of `harness:model` entries — our loop on
any OpenAI-compatible endpoint, the Hermes agent CLI (`hermes -z`), the Claude
Code CLI — and prints one pass-rate table plus a per-task grid showing *where*
each model breaks:

```
python -m godgpt --bench-sweep \
    --sweep godgpt:qwen3.8:latest --sweep godgpt:gemma4:12b \
    --sweep hermes:gemma4:12b --sweep hermes:gpt-oss:20b \
    --sweep claude-code:opus \
    --sweep-base-url http://127.0.0.1:11435/v1      # Ollama's OpenAI twin
python -m godgpt --sweep-show                       # re-print the saved sweep
```

`--bench-hermes` drives the Hermes agent standalone (`--hermes-model`,
`--hermes-cmd`; its model comes from `HERMES_INFERENCE_MODEL` per run and its
usage from `--usage-file`, since hermes exits 0 even when the API call failed
— the adapter reads `completed` from the usage JSON, never the exit code).
Honest limits, recorded in every hermes row: one-shot mode reports no
subagent stats (workers=0) and only a total token count.
Measured, 2026-12-03 (v0.1.72, **shared 14-task set only** — every row scored
on identical tasks; Ollama on :11435; hermes via `hermes -z`):

| entry (harness × model) | passed | wall | tokens | $ |
|---|---|---|---|---|
| **godgpt × gemma4:12b** | **10/14** | **210 s** | 325 k | **0** |
| godgpt × gpt-oss:20b | 9/14 | 205 s | 276 k | 0 |
| hermes × gemma4:12b | 5/14 | 1 321 s | 879 k | 0 |
| hermes × gpt-oss:20b | 6/14 | 851 s | 592 k | 0 |
| claude-code × opus | 14/14 | 180 s | 903 k | $2.97 |

Read the first and third rows: **the same model** (gemma4:12b), the same
tasks, the same predicates — 10/14 in our harness vs 5/14 in Hermes's, and 6×
faster doing it. That is the harness effect isolated from the model, on small
models where it matters most. Both small models break at the same rungs
(`manager-team`, `fanout-merge`: the deepest multi-agent tasks), which is
where the frontier column still earns its $2.97.

Re-run of the two godgpt rows on v0.1.78 (2026-12-04, after the background-
jobs layer): **gemma4:12b 11/14, gpt-oss:20b 10/14** — +1 each, with the
flips concentrated on the deep multi-agent rungs. The published reference
rows (hermes, claude-code) are unchanged; the v0.1.72 artifact is kept as
`sweep-v72-published.json`.

### Measured: the same harness, two models (2026-12-02)

The suite run twice on this machine, identical harness, identical predicates —
only the model changed (claude-cli numbers from v0.1.21, which fixed prompt-token
counting: the CLI puts the whole prompt in its `cache_*` usage fields):

| | local `Qwen3.8-Flash-Next` (OpenAI-compat server) | `claude-cli / sonnet` (Claude Code subscription) |
|---|---|---|
| passed | **10/10** (every run) | 10/10, 9/10 (one transient no-response) |
| wall time | 36–44 s | ~127 s (one subprocess per model call) |
| tool calls | 22–25 | 24–26 |
| failed tool calls | **0** | 4–6 (bad tool names/args, recovered by retry) |
| workers spawned (org tasks) | 5, max depth 2 | 3–5, depth 1–2 (manager sometimes does sub-jobs itself) |
| prompt tokens | ~103k (real usage) | ~830k — the CLI re-sends the conversation per subprocess; caching makes it cheap, not small |
| completion tokens | ~2.2k | ~2.5k |

Read honestly: on small deterministic tasks the harness closes the gap — both pass
essentially everything. Claude's edge (raw reasoning) doesn't show at this scale,
while its *integration* costs do: subprocess-per-call latency, occasional
tool-dialect mismatches the harness has to absorb, and prompt tokens ~8× higher
because each call is a fresh CLI process. The local model was 3× faster with zero
failed calls. Copilot is not measurable here: it exposes no agent CLI this harness
can drive — that asymmetry is itself the point of the comparison table above.
Reproduce with:

```
python -m godgpt --bench                                          # your configured model
python -m godgpt --bench --provider claude-cli --model sonnet \
        --bench-out .godgpt/bench/claude-sonnet.json              # your subscription
```

## Safety

There is **no content filtering anywhere in this tool.** No prompt guardrails, no topic
blocks, no rewriting of model output. The safety model is deliberately boring:

1. A **human gate** — one of three policies — decides what tools may run.
2. A **path jail** — every file path is confined to `--root`.

| Policy | Read-only tools | Write / shell / media |
|---|---|---|
| `ask` (default) | free | approved by you, per call; answer `a` to always-allow for the session |
| `auto` | free | approved automatically (still jailed to the root) |
| `yolo` | free | approved automatically |

Pre-approve patterns in config (`"allowed_tools": ["edit_file", "run:git"]`) or
mid-session (`/allow run:git`) — a `run:<prefix>` rule auto-approves shell commands
starting with that prefix. A command that chains, pipes, substitutes or redirects is
always asked, so is one that starts with `NAME=value`, and a bare `run_command` rule
approves nothing. Workers inherit read-only toolsets unless the session is
`yolo` or the tool is already allowed. That's the whole design: you approve, the jail
bounds, the model does whatever you let it.

**A project folder is not trusted blindly.** What a cloned repo brings along cannot
decide over your machine:

- Its plugins, hooks, MCP servers, `claude_command` and `allowed_tools` are **off until
  you type `/trust`** in the chat or the REPL (`/trust off` takes it back). The chat and
  the Settings page list what is off. What you add yourself with `/allow` or in Settings
  is accepted as you add it.
- Its `godgpt.json` cannot make `safety` looser than your own setting. Pick the value in
  Settings (save to project) to accept it.
- Your API keys are not sent to a server only the project names. Enter the key again in
  Settings to allow that server.

Your answers are kept in `~/.godgpt/config.json` under `project_trust`, never in the repo.

## Orchestration

- **Plan mode** (`/plan`, or `plan_mode` in `/api/state` + `/api/config`) — the
  session turns read-only: every non-read tool call is refused before approvals
  and hooks, workers inherit it, and the system prompt tells the agent to gather
  facts and finish with a concrete plan. Analyze before you edit, like Claude
  Code's plan mode — without leaving the loop.
- **Orchestrate, don't labor** — the main agent's standing strategy: plan first
  (`todo`), then hand the work to `task` waves and stay the conductor. Wave 0
  researchers gather facts, wave 1 builders make the edits — each builder owns a
  **disjoint** set of files and receives the research it needs in its prompt —
  a final wave tests/reviews. The main agent edits files itself only when a
  change is too small to hand off, and reconciles reports between waves.
- **`todo`** — the agent writes its plan as a task list before a 3+ step job and
  updates statuses as it goes. You watch the plan in the transcript.
- **`task`** — the agent delegates investigations: up to **4 worker subagents run in
  parallel** (change it with `max_workers`; further tasks wait for a free slot), each with a fresh, small context and (by default)
  a read-only toolset. Each worker's final message is a bounded report — findings with
  `path:line` refs — that comes back to the main agent. The main context stays small; the
  workers churn through fifty files so the big model doesn't have to.
- **Company roles** — a worker is staffed like an employee, not handed a blank slate.
  `task.role` picks a job title that sets the persona and a fitting toolset:

  | Role | Job | Tools |
  |---|---|---|
  | `researcher` | dig through code/docs, report with `path:line` | read-only |
  | `builder` | implement: write/edit files, run builds | + `write_file`, `edit_file`, `run_command`* |
  | `tester` | run tests/builds, report pass/fail with error lines | + `run_command`* |
  | `reviewer` | audit code/diffs for bugs, security, broken contracts | read-only |
  | `manager` | split the job, staff a sub-team with its own `task` calls, synthesize one report | + `task`* |

  \* write/shell tools reach a builder/tester worker only when the session's approval
  policy allows them (`--yes`, `auto`/`yolo`, or an `allowed_tools` rule) — the role
  widens what a worker *may* use, never what the safety gate permits. The orchestrator
  fans independent roles out at once (research → build → test/review pipelines, or a
  whole squad in parallel), and a job title doubles as an endpoint profile: define a
  `roles.builder` block in config to run builders on a different model/server.
- **Org chart, not just job titles** — `max_delegate_depth: 2` lets a `manager` worker
  run its own fan-out (a two-level company: you → orchestrator → managers → workers);
  the default `1` keeps the org flat. `max_total_workers` caps how many workers are
  alive at once across the whole tree, so a deep org can't explode into a hundred
  model calls; workers past the cap wait for a free slot. And `worker_roles` defines **custom departments**:

  ```json
  "worker_roles": {
    "scribe":   {"persona": "ROLE: scribe — you write and polish docs, never code.",
                 "tools": ["write_file", "edit_file"]},
    "security": {"persona": "ROLE: security — you hunt secrets and injection holes.",
                 "tools": ["run_command"]}
  }
  ```

  A custom title works exactly like a built-in one in `task.role`.

## Context compaction

Every step, the harness estimates tokens against `context`. Above
`compact_ratio × context` (default 0.72) it takes the oldest chunk of the conversation,
has the **summarizer role model** compress it to a dense summary, and rebuilds the
history as *summary + recent tail*. When the tail holds no request of yours (one long
run of tool calls), your latest request is kept word for word ahead of the summary and
the tool work around it is folded in. Tool results are also truncated
(`max_result_chars`, default 6000) with a hint on how to get the rest, which keeps the
budget honest long before compaction is needed. `/context` in the REPL shows where you
are.

## Unattended mode ("unstoppable" overnight)

`godgpt -u "…first task…"` (`--unattended`) drives the same agent turn after turn
while you sleep:

- It needs a first task — argument, piped stdin, or one typed line — and runs with
  `safety: auto` unless you pass `--safety` (writes/shells auto-approved, still
  jailed to `--root`).
- The prompt tells the model you are away: never ask, never wait for confirmation,
  pick the sensible default and write it as an `ASSUMED:` **todo** line, prefer
  reversible steps, and if one blocker wins three times, change approach — or finish
  with `DONE (partial):` naming what is blocked.
- After every turn the driver re-injects a resume message. An answer that looks like
  a question gets nudged, not accepted as done (up to 3 nudges); two turns in a row
  with no tool call end the run (plan finished). A provider crash retries the same
  turn (15 s backoff, up to 5 consecutive) instead of wasting the night, and every
  turn is journaled to history as it goes — a `--continue`-able trail even after a
  hard stop. Ctrl+C once finishes the current turn; twice stops now.
- Caps: `--max-turns N` (0 = unlimited) and `--max-minutes N` (default 480); either
  one triggers a final summary turn: state, `ASSUMED:` assumptions, exact next step
  in ≤10 lines.
- From the VS Code panel: tick **unattended** — the message is posted as
  `POST /api/run {"text": …, "unattended": true}` (plus optional `max_turns` /
  `max_minutes`) and the server turns other runs away as busy until it ends.

### Swarm mode

Unattended decides *whether the agent may ask you*; **swarm mode** decides *whether it
parallelizes by default*. It is a persistent per-chat toggle: tick **swarm** next to
unattended in the webview, or run `godgpt --swarm`. Ticking the box pushes the choice to
the server immediately (`POST /api/swarm {session, swarm}`), which persists it per chat on
the spot — the webview also mirrors it in `localStorage`, but the server is the truth, so
switching chats or reloading never silently reverts the box (since v1.0.54; before that
the choice only rode the next `/api/run`). With it on, a SWARM MODE system prompt flips delegation from a
courtesy into policy: substantial jobs get planned, then fanned out to
researcher/builder/tester subagents — managers for wide areas, waves and the
dependency DAG for pipelines — and solo work is reserved for trivial edits. The two
modes are orthogonal: unattended never asks, swarm always parallelizes; both on is the
overnight swarm — you wake up to a board full of finished agents.

## REPL commands

| Command | Effect |
|---|---|
| `/help` | command list |
| `/tools` | list tools with approval levels |
| `/model [name]` | show or switch the model |
| `/vision on\|off` | whether images are shown to the model |
| `/yes` | toggle approvals for the rest of the session (`ask` ⇄ `yolo`) |
| `/allow <rule>` | add an allowed_tools rule, e.g. `/allow run:git` (persisted to godgpt.json — survives restarts) |
| `/rag <sub>` | knowledge base: `status` \| `add <path> [glob]` \| `remove <path>` \| `rebuild` \| `search <q>` \| `embed [model\|download <model>\|off]` |
| `/memory <sub>` | what the agent remembers: `list` \| `show` (injected block) \| `add [kind] <text>` \| `forget <id>` \| `search <q>` |
| `/init` | draft a CLAUDE.md for this repo (a line starting with `# ` quick-adds a bullet to it) |
| `/commands` | list custom commands; any `.godgpt/commands/<name>.md` becomes `/<name>` (`$ARGUMENTS`/`$1` expand, frontmatter stripped) |
| `/plan` | toggle plan mode: read-only research, the agent answers with a step-by-step plan (also `POST /api/config {"plan_mode": true}`) |
| `/compact` | summarize the conversation now instead of waiting for the auto-compact threshold |
| `/undo` | rewind the file edits of the last agent turn (restores modified files, deletes files that turn created) |
| `/rewind [n]` | list checkpointed turns, or restore the whole workspace to the start of turn n |
| `/capture [id]` | turn this session into a replayable bench task (runs under `--bench` / `--bench-versus` / `--bench-sweep`) |
| `/profile <sub>` | named settings profiles: `list` \| `save <name>` \| `use <name>` \| `global` \| `delete <name>` ([Settings profiles](#settings-profiles)) |
| `/trust [off]` | let this folder's plugins, hooks and MCP servers run (`/trust off` takes it back) |
| `/plugins` | list loaded tool plugins and any that failed to import |
| `/jobs` · `/job <id>` | background jobs: list, or one job's `read` \| `kill` \| `wait [s]` |
| `/img <path>` | attach an image to the next message |
| `/files <paths…>` | attach several files |
| `/context` | token estimate and compaction headroom, with a per-category breakdown (system prompt, tool results, tool calls, …) |
| `/note <rule>` | append a rule to the project CLAUDE.md (same as a `# ` line) |
| `/agents [id]` | live worker graph; with an id, that instance's transcript |
| `/clear` | clear the conversation |
| `/exit` | quit |

## CLI flags

```
python -m godgpt [flags] ["one-shot prompt"]
```

| Flag | Meaning |
|---|---|
| `--print`, `-p` | one-shot: run the prompt, print the answer, exit |
| `--yes`, `-y` | shortcut for `--safety yolo` (no write/shell prompts; the `--root` jail stays) |
| `--safety {ask,auto,yolo}` | approval policy |
| `--config PATH` | config file (default: `./godgpt.json`, then `~/.godgpt/config.json`) |
| `--root PATH` | project root the agent is jailed to |
| `--provider {ollama,openai,claude-cli,free}` | server style (`free` = free community endpoints, see `--preset`) |
| `--claude-command PATH` | path to the Claude Code CLI for `--provider claude-cli` (env `GODGPT_CLAUDE_CMD`) |
| `--base-url URL` | server root |
| `--api-key KEY` | bearer token for OpenAI-compatible servers |
| `--model NAME` | main model |
| `--worker-model NAME` | model for `task` subagents |
| `--tool-mode {auto,native,prompt}` | tool-call transport |
| `--max-steps N` | tool steps per user message |
| `--num-ctx N` | context window (Ollama `num_ctx` + compaction budget) |
| `--vision {on,off}` | send real images to the model |
| `--list-models` | list models the server exposes, exit |
| `--list-presets` | list the free LLM provider presets, exit |
| `--preset ID` | use a free LLM provider preset (see `--list-presets`) |
| `--account-id X` | `--preset`: the account id a preset's URL needs (Cloudflare-style) |
| `--tools` | list tools and approval levels, exit |
| `--init` | write a starter `godgpt.json` |
| `--continue`, `-c` | resume the previous session |
| `--unattended`, `-u` | autopilot: keep driving the agent until the plan is done (default safety `auto`) |
| `--swarm` | swarm mode: parallel fan-out via the `task` tool is policy, not courtesy (see [Swarm mode](#swarm-mode)) |
| `--max-turns N` | unattended: turn cap (default 0 = unlimited) |
| `--max-minutes N` | unattended: time cap in minutes (default 480) |
| `--serve` | run the HTTP + SSE server (for the VS Code extension) |
| `--host`, `--port` | bind address for `--serve` (default port **8712**) |
| `--phone` | also serve the phone chat (`/m`) on the same server |
| `--phone-password` | set the user name + password the phone page asks for (interactive prompt) |
| `--phone-link` | print the link to open on the phone (plus one-time Tailscale setup) |
| `--phone-https` | serve the phone page over HTTPS with a self-signed certificate |
| `--self-test` | offline sanity check, exit |
| `--bench` | run the benchmark suite against the configured model, exit |
| `--task ID` | bench: run only this task (repeatable; ids via `--bench-list`) |
| `--bench-list` | list benchmark tasks and exit |
| `--bench-capture [ID]` | turn this session into a replayable bench task (same as `/capture`) |
| `--capture-session NAME` | with `--bench-capture`: capture a side chat instead of the main session |
| `--bench-out PATH` | bench: where to write the JSON summary |
| `--bench-compare` | bench: diff the run against the previous saved summary |
| `--bench-history` | bench: show the per-run history log, exit |
| `--bench-claude` | bench: run the same suite headless through the Claude Code CLI ($ + subagents) |
| `--claude-model M` | bench-claude: model for the Claude CLI (default: its own) |
| `--bench-hermes` | bench: run the same suite headless through the Hermes agent CLI |
| `--hermes-model M` | bench-hermes: model id for the hermes CLI (`HERMES_INFERENCE_MODEL`) |
| `--hermes-cmd PATH` | bench-hermes: path to the hermes executable |
| `--bench-versus` | bench: print the godgpt-vs-claude side-by-side table |
| `--bench-sweep` | bench: run the suite across a ladder of `harness:model` entries and print the table |
| `--sweep HARNESS:MODEL` | bench-sweep: one entry, e.g. `godgpt:qwen3.8:latest` (repeatable) |
| `--sweep-show` | bench-sweep: re-print the saved sweep table, run nothing |
| `--sweep-full` | bench-sweep: include the moat tasks too (default: shared tasks only) |
| `--sweep-base-url URL` | bench-sweep: OpenAI-compatible endpoint for `godgpt:` entries |
| `--bench-swe` | bench: score GodGPT2 on SWE-bench Verified with the community docker harness |
| `--swe-limit N` | bench-swe: number of dataset instances to attempt (default 3) |
| `--swe-dataset NAME` | bench-swe: dataset (default: Verified) |
| `--swe-dry` | bench-swe: print the docker command lines without running them |
| `--swe-model M` | bench-swe: model id on the host OpenAI-compatible server |
| `--swe-port P` | bench-swe: host port the container reaches as `host.docker.internal` (default 8080) |
| `--swe-base-url URL` | bench-swe: OpenAI-compatible URL to give the container |
| `--swe-workers N` | bench-swe: run N instances in parallel containers |
| `--bench-matrix` | bench: score the suite on the harness x model grid (4 cells) and print it |
| `--matrix-show` | bench: re-print the saved grid without running anything |
| `--matrix-per-task` | bench-matrix: also print per-task pass/fail for every cell |
| `--qwen-base-url` / `--qwen-model` / `--qwen-key` | bench-matrix: the local-model column's endpoint |
| `--godgpt-claude-model M` | bench-matrix: model name for the godgpt × claude-cli cell |
| `--claude-base-url` / `--claude-token` | point the Claude Code CLI at any Anthropic-compatible endpoint |
| `--review` | force the self-review reflector on the last session, exit |
| `--no-color` | plain text output |

## VS Code extension

`vscode-extension/` ships a chat panel that talks to the same agent over the local HTTP
API (`python -m godgpt --serve`). It can start the server for you. The panel's host is
TypeScript — build it once inside `vscode-extension/` with `npm install` then
`npm run compile` (no runtime deps). Build/install and
troubleshooting: [vscode-extension/README.md](../vscode-extension/README.md).

The panel has seven tabs: **Chat**, **Agents** (the worker graph — job-title badges for
company roles, tree by delegation parent, plus a **this chat / all chats** scope switch so
one panel can watch the whole server's net or only its own), **Board** (the chat's
delegation audit trail — dispatches, worker reports, steers — shown by default as a
**spatial agent map**: tidy-tree layout, bezier edges, the running agent pulsing, click any
node for its transcript; toggle to a flat feed or merge **every chat's** board with one
tag per row), **Memory** and **RAG** (view/edit the
agent's memories and knowledge sources), **Console** (raw event log) and
**Settings**. The **unattended** checkbox in Chat starts a run that keeps going on
its own.

The header's **History** button lists past conversations and reopens one to continue
it; **Compact** summarizes the conversation in one click (same as `/compact`);
a blue **PLAN** chip appears while plan mode is on; **Stop** aborts the model call
and kills a running command immediately.

**Multiple chats at once**: the `[+]` chip opens a second (up to 8) fully
independent chat — its own conversation, worker, approvals and on-disk session
file (`.godgpt/session-<id>.jsonl`) — while the first keeps running. Chips show
a live busy dot; switching chats never stops a run, it just detaches the view.
The API mirrors it: `session` on run/stop/steer/approve/history/agents/events,
plus `GET /api/chats`, `POST /api/chat/new|close|queue`. A message typed while a
run is busy goes to a mid-run inbox (`/api/queue`): an unattended run picks it up
between turns, a stopped run hands it back to the queue instead of auto-starting.

Chats can talk to each other: the `chat` tool (`action=list|send|read`) lets one
chat see the others, hand a message to an idle chat (it starts a run there, tagged
with who wrote it, and can answer back with the same tool) and read that chat's
latest final reply. It is a write-level tool, so it follows your approval policy
and is refused in plan mode; a busy chat is never interrupted.

**A chat in its own window**: `GodGPT2: Open Chat in New Window` picks any chat
(or creates one) and opens it in a separate editor panel that VS Code moves to its
own window — two chats side by side on real screens, both streaming live. The same
from inside the panel: hover a chat chip and click **⧉**. A message sent from
any window (or through the API) shows as your bubble in every window open on that
chat, once.

**Heavy chats stay smooth**: replaying a long saved conversation builds the DOM in
~12 ms per-frame slices instead of one blocking pass, and a streaming answer is
re-rendered as markdown every ~400 ms — formatting appears while the model talks,
not only when it stops. The live log keeps at most ~400 rows: a long unattended run
moves its oldest rows off the page (up to 1500 kept in memory) behind a **show 100
more** bar at the top, so hours of streaming no longer freeze the VS Code window.
Rows only leave while you follow the stream at the bottom; a streaming answer, a
running worker group and an unanswered approval always stay.

**The v1.0.x client pass** (what changed on top): one click opens the chat from the
**activity-bar icon** (or `Ctrl+Alt+G`) — no command palette; a long-running
`run_command` or `task` row grows a **⤓ Background** button after 8 s that hands the live
process (or worker batch) to the Jobs strip so the agent moves on — steering the chat
does the same; attached and read images render as
**clickable thumbnails** with a lightbox; the jump button doubles as an **activity
badge** ("↓ N new" / "↑ N needs you") so scrolling up to explore while the model
prints no longer costs you the plot — auto-scroll only follows when you are at the
bottom; the worker strip shows **what each worker is doing right now** under a
waiting line that names the block; **claude-cli is opt-in** (Settings toggle, off by
default — nothing spawns your subscription by accident); and the header compresses
cleanly down to a 420 px side bar.

**Nothing is lost to compaction**: the messages auto-compact drops are written to
`.godgpt/chat-archive/<chat>-<utc>.md` and indexed into RAG on a background thread,
so a month-old detail stays retrievable by `rag_search` after the context window
forgot it.

**💭 Thinking** toggles the model's reasoning stream: thinking-capable models
(Ollama `think`, vLLM/DeepSeek `reasoning_content`, Claude extended thinking)
stream their inner monologue into a quiet collapsible block above each answer —
collapsed when the answer starts, click to re-read it. Off = never shown
(persisted). Queued messages are individually manageable: each queued item shows
a row — click its text to pull it back into the composer, ✕ drops just that one,
↑ reorders — instead of only all-or-nothing Send-now/Discard.

The API it speaks (`GET /health`, `GET /api/state`, `POST /api/run` — accepts
`"unattended": true` — SSE `GET /api/events`, `POST /api/approve`, `POST /api/stop`,
`POST /api/swarm` (per-chat swarm toggle, persisted immediately),
`GET /api/sessions`, `POST /api/session/new|open`, `GET/POST /api/rag`; CORS `*`)
is documented there too — anything
that can do HTTP can drive GodGPT2.

## Self-test

```
python -m godgpt --self-test
```

Runs the harness against itself with no server and no model: tool-call JSON repair,
text-block extraction, config load, tool registry. It should print all-pass in a second;
run it after pulling or editing.

## Architecture map

![GodGPT2 agent architecture: interfaces drive the Agent loop, which holds Ctx,
calls a Provider and runs Registry tools; the task tool fans out to Subagents
that spawn worker Agents](architecture.png)

*Rendered from an HTML source with a headless-browser screenshot script
(study artifacts, not shipped); the committed PNG is the canonical copy.*

| File | Role |
|---|---|
| `godgpt/cli.py` | argparse front-end: REPL, one-shot, unattended driver, `--serve` dispatch |
| `godgpt/bench.py` | benchmark suite: deterministic tasks, scripted-provider runner, JSON history |
| `godgpt/agent.py` | the loop: steps, tool execution, safety gate, compaction |
| `godgpt/llm.py` | Ollama + OpenAI-compatible providers, JSON repair, text-block extraction, auto-downgrade |
| `godgpt/claude_cli.py` | `claude-cli` provider: Claude Code CLI as a text oracle (subscription, no API key) |
| `godgpt/rag.py` | user-curated retrieval: chunking, FTS5/hybrid search, prompt preface (`rag.db`) |
| `godgpt/embeddings.py` | the RAG embedding model: list, download, choose, save, ask `/v1/embeddings` |
| `godgpt/localembed.py` | the built-in embedding model: download, tokenizer, vectors |
| `godgpt/vecindex.py` | vector scoring and e-means cells for large indexes |
| `godgpt/prompt.py` | system prompts (main + worker), text-mode format spec, correction messages |
| `godgpt/config.py` | defaults → file → env → CLI precedence |
| `godgpt/media.py` | media sniffing, Pillow shrink, base64 parts |
| `godgpt/tools/__init__.py` | tool registry (name / description / schema / approval level) |
| `godgpt/tools/files.py` | `read_file`, `list_dir`, `write_file`, `edit_file` (root-jailed) |
| `godgpt/tools/search.py` | `search_text`, `glob_files` |
| `godgpt/tools/shell.py` | shell command runner (approval-gated; `run:<prefix>` rules) |
| `godgpt/tools/todo.py` | `todo` — the plan tool |
| `godgpt/tools/task.py` | `task` — 1–4 parallel worker subagents, model picked per task |
| `godgpt/tools/rag.py` | `rag_search` — query the user's knowledge index |
| `godgpt/tools/media.py` | `read_image`, `generate_image` |
| `godgpt/tools/git.py` | `git_status`, `git_diff`, `git_log` (read) · `git_commit`, `git_push` (approval-gated, argv-only, never force) |
| `godgpt/tools/web.py` | `web_fetch` — http(s) page as plain text, no JS; `web_search` — Bing results (title/url/snippet), no API key |
| `godgpt/tools/browser.py` | `browser` — playwright (optional) over CDP to a visible Chrome/Edge on the GodGPT profile (sign-ins persist; one tab per ctx), or `attach`/`fresh` headless: open/snapshot/click/type/screenshot/back/show/close; refuses password fields; one thread per session, http(s)-only jail; `open_signin_window` backs `POST /api/browser/show` |
| `godgpt/mcp.py` | MCP client: dependency-free JSON-RPC 2.0 over stdio — spawn an external MCP server, `initialize` handshake, `tools/list`, `tools/call`; one live instance per configured server, atexit cleanup |
| `godgpt/tools/mcp.py` | turns each enabled MCP server's tools into registry `Tool`s named `mcp_<server>__<tool>` (same approval gates; `read` iff the tool is annotated read-only) |
| `godgpt/jobs.py` | background-job registry: detached processes/tasks, output capture, completion notice + `job_wake`, `adopt` (hand a running foreground command over mid-flight) |
| `godgpt/subagent.py` | `run_task`: build one worker Agent (fresh context, role persona, per-task model) and run it, with one automatic retry on a transient provider drop |
| `godgpt/tools/memory.py` | `remember`, `recall` — persistent project memory (`.godgpt/memory.json`; top entries auto-injected into the system prompt) |
| `godgpt/tools/jobs.py` | `jobs` — manage background jobs started with `background=true` (list / read output / kill / wait) |
| `godgpt/tools/ask.py` | `ask_user` — ask the human one question (approval-style card in the webview, stdin in the CLI), 10-min timeout |
| `godgpt/tools/chat.py` | `chat` — one `--serve` chat lists / sends to / reads the server's other chats |
| `godgpt/tools/server.py` | `restart_server` — move the running server onto the code on disk (see `godgpt/restart.py`) |
| `godgpt/tools/skills.py` | `skill`, `skill_save` — read / write the on-disk skill library (backed by `godgpt/skills.py`) |
| `godgpt/instructions.py` | CLAUDE.md / AGENTS.md discovery + `@imports` → system-prompt block (cached) |
| `godgpt/hooks.py` | PreToolUse/PostToolUse shell hooks from `.godgpt/hooks.json` (exit 2 blocks the call; PostToolUse notes append to the result) |
| `godgpt/skills.py` | skill library: SKILL.md index in the prompt, bodies on demand via the `skill` tool |
| `godgpt/checkpoint.py` | per-turn file snapshots under `.godgpt/ckpt/` powering `/undo` (last write) and `/rewind <n>` (restore the workspace to the start of turn n; Claude-Code-style, no git) |
| `godgpt/profiles.py` | named settings profiles in `~/.godgpt/profiles.json`, copied into a project on use |
| `godgpt/plugins.py` | loads third-party tool plugins from `.godgpt/plugins/*.py` into the registry |
| `godgpt/serve.py` | HTTP + SSE API behind `--serve` (incl. `/api/rag`, unattended runs) |
| `godgpt/serve_cmds.py` | the serve layer's command/logic half: slash commands, config payload/apply/persist, fork/close chat, inbox parking, board aggregation (serve.py re-exports every name) |

## Troubleshooting

- **`python` does nothing / opens the Microsoft Store** — that's the disabled Windows
  app-execution alias. Use `py -3`, or the real Store build directly:
  `C:\Users\<you>\AppData\Local\Microsoft\WindowsApps\PythonSoftwareFoundation.Python.3.12_qbz5n2kfra8p0\python.exe`.
  `godgpt.bat` probes `python`, then `py -3`, then this path.
- **vLLM answers 400 about tools** — start it with
  `--enable-auto-tool-choice --tool-call-parser hermes` (or `qwen3` on newer images).
  Or run in text mode on purpose: `--tool-mode prompt`.
- **Ollama emits sloppy/failed tool calls** — tool fidelity varies wildly between
  GGUF builds. Use instruct builds with native tool support (qwen3, gemma-class);
  `--tool-mode prompt` is often *more* reliable for small models than native.
- **Images arrive as `[image … NOT shown]` stubs** — `vision` is off. Set
  `"vision": true` (and use a vision-capable model), or `/vision on` in the REPL.
- **HTTP 401** — wrong or missing `api_key`. **HTTP 404** — wrong `base_url` shape:
  Ollama wants the root (`http://localhost:11434`), vLLM the root without `/v1`
  (though `/v1` is tolerated).
- **`cannot start Claude CLI` / `claude CLI produced no result`** — Claude Code isn't
  installed or logged in, or the binary is off PATH: point at it with
  `--claude-command`, `claude_command` in config, or `GODGPT_CLAUDE_CMD`.
- **`--serve` won't bind** — port 8712 busy; `--port 8713` (and set the same
  `godgpt2.port` in VS Code).

## Roadmap

The full roadmap lives in [ROADMAP.md](ROADMAP.md). Short list:

- Audio **input**: transcription hook shipped (`audio_transcription`); direct audio parts when chat models support them is still open
- More media providers for `generate_image`: ComfyUI shipped (`image_gen.provider: "comfyui"` + workflow JSON); others welcome
- Per-tool token budgets: shipped (`tool_result_chars`)
