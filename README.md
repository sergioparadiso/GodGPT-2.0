# GodGPT2

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Self-test](https://img.shields.io/badge/self--test-286%2F286-brightgreen)](docs/REFERENCE.md#self-test)
[![Dependencies](https://img.shields.io/badge/dependencies-none-blue)](#try-it)

**An AI coding agent that turns any model into a team.**

You bring the model â€” even a small free one running on your laptop. GodGPT2
gives it a workshop: file tools, a shell, error recovery, memory â€” and a crew
of helper agents it manages by itself.

Two ideas drive everything:

**1. Small models can do real work.**
Small models make mistakes â€” mangled commands, half-written JSON â€” and most
tools just crash. GodGPT2 repairs them mid-run instead. A free 8B model on
your desktop stops being autocomplete and starts shipping code.

**2. No agent works alone.**
Ask one thing; the agent splits it into a crew: researchers, builders,
testers â€” and some workers run their *own* crews. The expensive model plans,
the cheap models type. Nothing else local does this.

![One agent fans out to a three-level worker swarm on the live board](godgpt-demo.gif)

**Nothing leaves your machine. Nothing to install** â€” plain Python 3.10+,
no `pip install`, no account, no telemetry.

## How it works

One loop, shared state, swarming tools â€” every box is one module in `godgpt/`:

![GodGPT2 agent architecture: interfaces drive the Agent loop, which holds Ctx, calls a Provider and runs Registry tools; the task tool fans out to Subagents that spawn worker Agents](docs/architecture.png)

## Swarm it hard

![SWARM IT HARD â€” swarm mode makes fan-out the default](swarm-it-hard.png)

Normally you have to beg an agent to "use subagents." Flip **swarm mode** and
delegation just happens, every task, on its own.

Add **unattended mode** and it keeps going while you sleep: it answers its own
questions, retries hiccups, and you wake up to finished work and a summary.

## Proof

Every number below comes from pass/fail tests written in Python â€” not an AI
grading itself. Doubt us? One command reruns the whole suite on your machine:
`python -m godgpt --bench`.

Same 20 tasks, two tools (Claude Code can't attempt 6 of them, so it scores
out of 14):

| | GodGPT2 | Claude Code |
|---|---|---|
| with a free local model | **20/20 Â· 165 s Â· $0** | 14/14 Â· 306 s Â· $5.13 |
| with Claude opus | 20/20 Â· 314 s Â· subscription | 14/14 Â· 155 s Â· $2.87 |

And the harness effect alone â€” **same model, different tool**:

> `gemma4:12b`: **10/14 in 3.5 min** in GodGPT2 vs **5/14 in 22 min** elsewhere.
> The model didn't change. The harness did.

Details: [methodology](docs/REFERENCE.md#benchmarks--comparison) Â·
[the study](docs/PAPER.md).

## Also in the box

- **Runs where you work** â€” terminal, VS Code panel, or your phone's browser
- **Any model** â€” Ollama, LM Studio, vLLM (or your Claude subscription,
  opt-in, [mind the ToS](docs/REFERENCE.md#driving-your-claude-code-subscription-claude-cli))
- **It remembers** â€” lessons from each session carry into the next; it even
  writes itself how-to guides
- **Boring safety** â€” asks before touching things, can't leave the project
  folder, no content rules, no telemetry

## Try it

```bat
ollama pull qwen3:8b
cd C:\path\to\your-project
python -m godgpt --swarm "fix the failing tests in this repo"
```

Three lines. No argument opens the chat REPL. Everything else is in the
**[reference](docs/REFERENCE.md)**.

## Docs

- [docs/REFERENCE.md](docs/REFERENCE.md) â€” the full reference
- [docs/PAPER.md](docs/PAPER.md) â€” *The Harness Is the Product*: the study
- [docs/ROADMAP.md](docs/ROADMAP.md) â€” where this is going
- [vscode-extension/](vscode-extension/README.md) â€” the VS Code client
- [CONTRIBUTING.md](CONTRIBUTING.md) â€” ground rules for PRs
