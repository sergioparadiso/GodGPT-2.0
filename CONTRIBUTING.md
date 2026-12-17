# Contributing to GodGPT2

Small PRs, honest benchmarks, zero dependencies. That's the whole culture.

## Ground rules

- **Stdlib only.** The Python package imports nothing outside the standard
  library (Pillow/playwright are optional extras behind capability checks).
  A PR that adds a `pip install` requirement needs a very good reason.
- **Every claim is a predicate.** New benchmark tasks live in `godgpt/bench.py`
  and are scored by deterministic Python, never an LLM judge. If you change
  harness behavior, run `python -m godgpt --self-test` (must stay green,
  285+ checks) and, for anything perf-relevant, `python -m godgpt --bench`.
- **The jail and the approval gate are load-bearing.** Nothing may widen the
  project-root jail or bypass tool approvals without an explicit config opt-in.
- `docs/REFERENCE.md` is the reference; keep it and the CLI help in sync with
  behavior changes.

## Dev loop

```bash
python -m godgpt --self-test          # the whole suite, no model needed
python -m godgpt -p "hello"           # one-shot smoke run (needs a model server)
cd vscode-extension && npm install && npm run compile   # extension dev
```

The webview is plain classic scripts (`vscode-extension/webview/*.js`, no
build step); `node --check` each file you touch. Keep throwaway probes and
screenshots out of the repo — anything durable belongs in `godgpt/` or
`docs/`.

## Before opening a PR

1. `python -m godgpt --self-test` → all green.
2. If you touched the webview: reload the panel against `python -m godgpt
   --serve` and click through the path you changed.
3. If you changed agent behavior: paste a short before/after transcript or
   bench numbers into the PR. Evidence beats vibes.

## Pull request policy

Anyone can contribute; one person merges. Concretely:

- **Open a PR any time** — fork and push, no prior approval needed.
  Bug fixes, bench rows for new models, docs and small features are the
  most welcome.
- **`main` is protected:** every change goes through a PR with at least
  one approving review. The maintainer (@sergioparadiso) is the only
  person who approves and merges; direct pushes by non-admins are
  rejected by GitHub, not by politeness.
- **Evidence or it didn't happen:** the PR template asks for the
  `selftest: N/N passed` line (and bench numbers for perf-relevant
  changes). A PR that can't show green gets asked for it, not merged.
- **Small PRs merge faster.** A 30-line fix lands in days; a 2 000-line
  refactor probably becomes a discussion about splitting it.
- **Big or architectural ideas:** open an issue first and discuss before
  writing the code — the design rules above (stdlib-only, local-first,
  no guardrails) are not up for silent change.
- **Licensing:** submitting a PR means you agree your contribution is
  offered under the MIT license of this repo, and that you have the
  right to contribute it (no scraped or licensed-in code).
- **No obligation:** the maintainer reviews when time allows and may
  close anything that fights the ground rules; that's not personal.

## What we won't merge

- Content guardrails or topic filters (the safety model is the approval gate +
  the jail, by design).
- Cloud-only features that break the local-first story.
- Telemetry of any kind.

## The `claude-cli` provider

Opt-in, off by default, and its use of a consumer Claude subscription through
third-party tooling may conflict with Anthropic's consumer terms — see the ToS
note in `docs/REFERENCE.md`. Changes there must keep it strictly opt-in and
must not automate login.
