# Changelog

Notable changes per release. Earlier releases are described in the GitHub
release notes and the git history.

## 1.0.57 (2026-12-18)

### Added

- **Harness counters in the bench.** Every task now reports `llm_calls`,
  `json_repairs`, `correction_turns`, `provider_retries` and
  `fallback_switches`. They appear in the per-task line, in the suite summary
  (totals plus medians of LLM calls and correction turns), in the results JSON
  and in `history.jsonl`. Harnesses that cannot measure them (Claude Code,
  Hermes) show `n/a`, never a fake 0.
- **Tree-wide event counters.** `AgentHub.note_event` counts repairs,
  correction turns, provider retries and fallback switches across the main
  agent, its workers and both turns of a two-turn task.
- A JSON repair is counted only when strict parsing failed and the salvage
  produced usable arguments, at most once per tool call.

### Fixed

- **Ollama tool-call parse errors no longer kill the run.** Ollama parses
  native tool calls itself. When a model emits almost-JSON arguments, Ollama
  fails with "invalid arguments in call to tool" / "error parsing tool call"
  and GodGPT's own salvage never saw the text. With `tool_mode=auto` this is
  now treated as a tool-mode failure: the provider downgrades to text blocks
  and redoes the step, where JSON repair and the one-line correction turn
  apply. Seen with `gemma4:12b` on its first delegation call. Unrelated
  server errors stay ordinary provider errors.

### Tests

- 4 new self-tests: hub event counters, the repair flag on parsed tool calls,
  counters reaching the hub through a real agent run, and the Ollama
  parse-error downgrade (in-stream and HTTP 500, plus a negative case).
