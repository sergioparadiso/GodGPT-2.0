# GodGPT2

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Self-test](https://img.shields.io/badge/self--test-333%2F333-brightgreen)](docs/REFERENCE.md#self-test)
[![Dependencies](https://img.shields.io/badge/dependencies-none-blue)](#try-it)

**An AI coding agent that turns any model into a team.**

You bring the model — even a small free one running on your laptop. GodGPT2
gives it a workshop: file tools, a shell, error recovery, memory — and a crew
of helper agents it manages by itself.

Two ideas drive everything:

**1. Small models can do real work.**
Small models make mistakes — mangled commands, half-written JSON — and most
tools just crash. GodGPT2 repairs them mid-run instead. A free 8B model on
your desktop stops being autocomplete and starts shipping code.

**2. No agent works alone.**
Ask one thing; the agent splits it into a crew: researchers, builders,
testers — and some workers run their *own* crews. The expensive model plans,
the cheap models type. Nothing else local does this.

![One agent fans out to a three-level worker swarm on the live board](godgpt-demo.gif)

**Nothing leaves your machine. Nothing to install** — plain Python 3.10+,
no `pip install`, no account, no telemetry.

## How it works

One loop, shared state, swarming tools — every box is one module in `godgpt/`:

![GodGPT2 agent architecture: interfaces drive the Agent loop, which holds Ctx, calls a Provider and runs Registry tools; the task tool fans out to Subagents that spawn worker Agents](docs/architecture.png)

## Swarm it hard

![SWARM IT HARD — swarm mode makes fan-out the default](swarm-it-hard.png)

Normally you have to beg an agent to "use subagents." Flip **swarm mode** and
delegation just happens, every task, on its own.

Add **unattended mode** and it keeps going while you sleep: it answers its own
questions, retries hiccups, and you wake up to finished work and a summary.

## From your phone

![Three phones: a live streamed run, the worker swarm with per-worker status, and the chats drawer](phone-mockup.png)

`python -m godgpt --phone` prints a token link: open it on your phone and you get the same chat, the same approvals, and the live worker strip — streamed over SSE from your own PC. No app store, no cloud, nothing leaves your network.

## Android app (APK)

**[Download `godgpt-phone.apk`](https://github.com/sergioparadiso/GodGPT-2.0/releases/latest/download/godgpt-phone.apk)** (about 170 MB, from the [latest release](https://github.com/sergioparadiso/GodGPT-2.0/releases/latest)) — a native chat with your PC: steering, images, worker cards, plan, past conversations, a model and thinking level per chat.

1. Open the APK on your phone and allow installing from this source when Android asks.
2. In VS Code turn on the setting `godgpt2.phonePairing`.
3. Open the app on the same Wi-Fi: it finds your PC by itself. Tap *Pair*, check that the 6-digit code matches the one VS Code shows, and click *Allow*. From then on it reconnects on its own.

The app can also share an on-device Gemma model (LiteRT-LM) with your PC as the model profile `phone`. Pairing runs over pinned TLS on TCP 8723, with discovery on UDP 8721; see [docs/PHONE_PAIRING.md](docs/PHONE_PAIRING.md). Build it yourself with `cd phone-app; flutter build apk --release` (source in [`phone-app/`](phone-app/)).

## Proof

Every number below comes from pass/fail tests written in Python — not an AI
grading itself. Doubt us? One command reruns the whole suite on your machine:
`python -m godgpt --bench`.

Same 20 tasks, two tools (Claude Code can't attempt 6 of them, so it scores
out of 14):

| | GodGPT2 | Claude Code |
|---|---|---|
| with a free local model | **20/20 · 165 s · $0** | 14/14 · 306 s · $5.13 |
| with Claude opus | 20/20 · 314 s · subscription | 14/14 · 155 s · $2.87 |

And the harness effect alone — **same model, different tool**:

> `gemma4:12b`: **10/14 in 3.5 min** in GodGPT2 vs **5/14 in 22 min** elsewhere.
> The model didn't change. The harness did.

Details: [methodology](docs/REFERENCE.md#benchmarks--comparison) ·
[the study](docs/PAPER.md).

## Also in the box

- **Runs where you work** — terminal, VS Code panel, or your phone's browser
- **Any model** — Ollama, LM Studio, vLLM (or your Claude subscription,
  opt-in, [mind the ToS](docs/REFERENCE.md#driving-your-claude-code-subscription-claude-cli))
- **It remembers** — lessons from each session carry into the next; it even
  writes itself how-to guides
- **Boring safety** — asks before touching things, can't leave the project
  folder, no content rules, no telemetry

## Tested models

Any OpenAI-compatible endpoint should work — but these are the models
we actually ran, with results where we benched them:

| model | where | result |
|---|---|---|
| **Qwen3.8-Flash-Next** | any OpenAI-compatible server | **my daily driver** — the model this whole harness was built and tuned on: 20/20 bench tasks, 0 failed calls |
| gemma4:12b | Ollama, local | 10/14 shared tasks — the *same weights* score 5/14 in Hermes |
| gpt-oss:20b | Ollama, local | 9/14 shared tasks |
| Claude opus | your Claude subscription, `--provider claude-cli` | 20/20 |
| Claude sonnet | your Claude subscription, `--provider claude-cli` | 9/10 on the earlier 10-task suite |
| Qwen4 30B | any OpenAI-compatible server | daily-driver during development; no published bench row yet |
| Nemotron | OpenAI-compatible endpoint | used in development; no published bench row yet |

Anything with chat + tool-calling works (Ollama, LM Studio, vLLM,
OpenAI-compatible clouds); base-completion models (e.g.
`qwen3.8:latest`) answer HTTP 400 and will fail fast. Rows without a
bench number are models we ran day-to-day work on — run
`python -m godgpt --bench` on yours and add the row.

**This is not bug-free.** It is a fast-moving personal project, not a
polished product: the self-test is green (286/286), but your model,
your OS and your repo *will* find things we haven't. Crashes, bad
repairs, a worker that won't die — [open an
issue](https://github.com/sergioparadiso/GodGPT-2.0/issues) with the
model and the command you ran. Bug reports are the most useful thing
you can give us: the harness *is* the product.

## Try it

**Option A — VS Code (no terminal):** download [`godgpt2-1.0.56.vsix`](https://github.com/sergioparadiso/GodGPT-2.0/releases), then in VS Code: **Ctrl+Shift+P → “Install from VSIX”** → pick the file. Open any folder, hit the GodGPT2 icon, set a model in the settings panel (Ollama, LM Studio, vLLM, or the free pool) and chat. The extension bundles the whole engine — you only need [Python 3.10+](https://python.org).

**Option B — terminal:** clone this repo and run it from the folder you want the agent to work in:

```bat
ollama pull qwen3:8b
cd C:\path\to\your-project
python -m godgpt --swarm "fix the failing tests in this repo"
```

Three lines. No argument opens the chat REPL. Everything else is in the
**[reference](docs/REFERENCE.md)**.

## Docs

- [docs/REFERENCE.md](docs/REFERENCE.md) — the full reference
- [docs/PAPER.md](docs/PAPER.md) — *The Harness Is the Product*: the study
- [docs/ROADMAP.md](docs/ROADMAP.md) — where this is going
- [vscode-extension/](vscode-extension/README.md) — the VS Code client
- [CONTRIBUTING.md](CONTRIBUTING.md) — ground rules for PRs
