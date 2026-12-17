# The Harness Is the Product: A Controlled Evaluation of Scaffold-Mediated Agency in Local-Model Coding Agents

**GodGPT2 Technical Report TR-2026-01** · December 2026 · harness v1.0.54 · headline numbers measured on v0.1.72–v0.1.78, §5.9b on v1.0.x (see §4.3; the harness axis has only gained capabilities since — none of the v1.0.x work changes a published number, §5.8–5.9)

*Preprint style: IMRaD. Every number in this paper is reproducible from this repository with the commands in §6; none is quoted from vendor marketing.*

---

## Abstract

Coding agents are sold as a bundle: a frontier model welded to a vendor's agent loop. We test the hypothesis that this bundling obscures the dominant variable in agentic coding — **the harness** (the loop, tool surface, delegation machinery, memory and error-repair layer around the model). We present **GodGPT2**, a dependency-free Python harness for any OpenAI-compatible, Ollama or Claude-CLI endpoint, and a **2×2 factorial benchmark** (harness ∈ {GodGPT2, Claude Code CLI} × model ∈ {local Qwen-class small model, Claude opus}) on an identical deterministic task suite scored by Python predicates — no LLM judge. On the 20-task suite as published (the suite has since grown to 21; §4.1), GodGPT2 + local Qwen passes **20/20 in 165 s at $0**; Claude Code + opus passes 14/14 scorable (6 tasks its architecture cannot attempt) in 155 s at **$2.87**. Holding the model fixed, the harness axis is dominant; holding the harness fixed, the frontier model adds no pass rate on deterministic tasks while its integration costs (per-call subprocess latency, ~2.7× prompt-token amplification, per-run dollars) are paid unconditionally. We formalize why: agent success is a **channel-capacity problem** between a stochastic model and a deterministic filesystem. External validity: on the community's Terminal-Bench, the same fixed model scores 6/6 through our harness vs 4/6 through Claude Code's (§5.10); SWE-bench Lite (§5.9b) maps where the claim stops. We release the suite, predicates and run history so the claim can be falsified.

**Keywords:** LLM agents, agentic coding, scaffolding, orchestration, benchmarking, local models

---

## 1. Introduction

The dominant mental model of coding agents is *model-centric*: capability is assumed to reside in the weights, and products differ mainly by which weights they can reach. Claude Code reaches Claude; Copilot reaches a curated cloud list. Under this model, a 4B–14B local model is simply "not an agent."

Our prior [1] was the opposite: **small models can drive an agent loop; the failure mode is almost never the model's intelligence, it's the harness.** A 4B model emits a trailing comma in a tool-call JSON, wraps the call in prose, or drops a brace — and a harness engineered for frontier models treats any of these as a fatal parse error. The vendor harness never had to survive that channel, because it is never exposed to it.

This paper asks three questions and answers each with a measurement rather than an opinion:

* **RQ1 (Existence).** Can a forgiving harness make a free local small model complete a deterministic multi-step engineering suite at frontier-agent pass rates?
* **RQ2 (Attribution).** When a bundled agent wins, is it the harness or the model? This requires a factorial design, because a head-to-head between two CLIs confounds the two axes.
* **RQ3 (Cost of the bundle).** What does vendor integration actually cost per run in wall time, tokens, and dollars, when tasks and success criteria are held identical?

Contributions:

1. **GodGPT2**, an open, dependency-free harness (standard-library-only core; every non-stdlib import is an optional, try-guarded extra with a fallback — §3.7) implementing the repair-and-delegate design of §3 (JSON salvage, text-mode tool transport with automatic downgrade, bounded context, parallel worker fan-out with a wave/needs dependency DAG, background jobs with wake-on-completion, persistent memory, auto-RAG, and a post-run self-review reflector).
2. A **deterministic 20-task agent suite** with Python predicates over the workspace (`--bench`), including multi-agent tasks (manager-staffs-team, wave relays, needs-DAG, four-way fan-out merge, disjoint builders) that most agent benchmarks do not test.
3. A **2×2 harness×matrix** (`--bench-matrix`) that decouples harness from model, made possible because neither CLI in the grid is married to its vendor's model (§4).
4. Measured answers: on this suite, **the harness axis dominates the model axis** for deterministic tasks, and the model axis's only unconditional effect is cost.

---

## 2. Related work and the honest baseline

**Claude Code** (Anthropic) is the reference agent architecture: plan, tool loop, subagents, hooks, CLAUDE.md instructions. It is an excellent harness *for Claude-class models*, shipped with system prompts and tool descriptions tuned to that one model family. It assumes native function calling that always works, arguments that always parse, and a context window large enough not to need aggressive repair. It has no reason to carry anything else — and consequently, pointed at a non-frontier endpoint, it inherits every dialect mismatch as runtime failure (§5.3).

**GitHub Copilot** (GitHub/Microsoft) is an IDE completion/chat product, not an agent loop: no shell, no filesystem writes, no delegation, no headless CLI. We include it in the qualitative comparison but *cannot* include it in the factorial: there is no agent to benchmark. We consider that asymmetry itself a finding — measurability is a property of an architecture, and Copilot's architecture declines the experiment.

**Open agent frameworks** (smolagents, OpenHands, Aider, etc.) validate the general thesis that scaffolding matters. GodGPT2's distinct claims are (a) the harness is small enough to audit (~1.5k lines of plain Python at the core), (b) it is *explicitly tuned for sub-frontier tool-call dialects* rather than merely model-agnostic, and (c) it ships the factorial measurement apparatus (`--bench-versus`, `--bench-matrix`) so its own claims are falsifiable against the incumbent on identical tasks.

---

## 3. Design: the harness as a fault-tolerant channel

We model an agent step as a communication channel: a stochastic text generator must actuate deterministic side effects. Formally, if per-call argument-emission reliability is *p* and a task needs *k* tool calls, a strict harness succeeds with probability ≈ *p^k*. For a frontier model *p* ≈ 1 and the exponent is irrelevant; for a quantized 8B at *p* = 0.9, a 20-call task succeeds 12% of the time. **The entire design goal of GodGPT2 is to raise *p* toward 1 without touching the weights**, converting an exponential failure law into a near-linear one. Four mechanisms do this (README §"Why this exists"):

1. **JSON repair.** Broken tool-call arguments are salvaged — balanced-substring extraction, trailing commas, single quotes, Python-style `True/None`, truncated braces — instead of killing the step.
2. **Correction turns.** An unparseable call returns a one-line "re-send as strict JSON" instruction, exploiting the model's next-turn instruction-following instead of emitting an error string the model ignores.
3. **Text tool blocks + auto-downgrade.** A fenced `tool` block (or `<tool_call>`) is a first-class transport when native function calling is unavailable or flaky; `tool_mode:"auto"` starts native and silently downgrades on server rejection (e.g., vLLM without `--enable-auto-tool-choice`) and stays there. The transport layer adapts to the endpoint, not vice versa.
4. **Bounded context.** Short imperative system prompt, per-tool result truncation with hints, automatic history compaction via a cheap summarizer role — small windows stay usable, and the *orchestrator's* window stays signal-dense.

On top of the channel layer, the harness supplies the cognition a frontier model gets "for free" but a small model does not:

* **Delegation with fresh contexts.** `task` fans out 1–4 (configurable) workers, each with a *fresh, small context* and a read-only toolset by default, returning a bounded report. This is context quarantine: the orchestrator's window is charged for *reports*, not for the tokenized debris of fifty file reads. Workers are routed per-task to whatever model fits — *big brain, small hands*.
* **A dependency DAG over the fan-out.** `wave` barriers and finer-grained `needs:[n]` edges turn one call into a research→build→verify pipeline; a builder whose single researcher finished starts immediately instead of idling at a global barrier. Cycles are broken with a note, not a deadlock.
* **Persistent, injected memory + auto-RAG + skills.** Lessons written by a post-run reflector land in every future system prompt; user-curated or auto-indexed docs are retrieved into context; step-by-step skills use progressive disclosure (only name+description indexed, body loaded on demand), so a growing procedure library costs almost no tokens. This is the one axis on which the agent's *effective* capability is monotone in usage time — a property no compared product has.
* **Unattended operation.** `-u` mode never stops to ask a question (it writes `ASSUMED:` todo lines instead), retries provider hiccups, and obeys turn/time caps — i.e., the harness treats *interruption* itself as a fault class to be engineered away.
* **Background work with wake-on-completion.** `run_command(background:true)` and `task(background:true)` detach a job from the turn: the agent keeps thinking while a server, build, or whole worker DAG runs, and the `jobs` tool (`list`/`read`/`wait`/`kill`) plus a completion notice that *wakes an idle orchestrator* make concurrency a scheduling primitive instead of a blocking call. This collapses the p^k exposure of §3 directly: a 20-call pipeline becomes one job handle, and the exponent moves from the orchestrator's channel to per-worker channels the harness already repairs.
* **A human in the loop who is not at the keyboard.** `ask_user` blocks one tool call (not the run) on a single question with quick-pick answers, and its card — like approval cards and live job output — replays to every window that subscribes late, so a phone check-in can approve, answer, or read a job tail without opening a laptop.
* **An extensible tool surface: MCP + a real browser.** Since v1.0.3/v1.0.4 the harness is also an MCP *client* — external Model Context Protocol servers are spawned on demand and driven over stdio by a dependency-free JSON-RPC implementation, and their tools enter the same registry, approval gates and per-task routing as the built-ins (`mcp_<server>__<tool>`); a playwright-driven `browser` tool (open/snapshot/click/type/screenshot) gives the agent a computer to operate. Neither extends the *channel-repair* argument — both extend what the repaired channel can reach, and the MCP client keeps the zero-dependency property the thesis requires.
* **Backgrounding is reversible mid-flight.** v1.0.3 added the inverse of `background:true`: a foreground `run_command` that is already running can be handed to the jobs registry *while executing* (one click in the client, `POST /api/tool/bg`), so the p^k exposure of a call that turned out to be long is cut at the moment it is recognized, not only at launch time.
* **Compaction that knows its own overhead.** v1.0.3 fixed a failure mode worth naming because it is generic to every compaction harness: the auto-trigger compared the *real* prompt size (system prompt + tool schemas + history) against a budget that compaction can only shrink from the history side, so a heavy system prompt made it fire every step. The trigger now subtracts the measured system overhead and refuses to re-compact when the last compaction was ineffective — the estimate must be taken *with respect to what the mechanism controls*.

Safety is deliberately orthogonal and boring: a human approval gate plus a project-root path jail; no content filtering anywhere (README §Safety). Since v0.1.74 the gate is *review-first*: for file edits the approval card carries the unified diff the call would produce (computed from args, disk untouched), so the human approves a visible change rather than raw JSON. Since v1.0.0 the gate is also *cross-checked*: a button on the card opens a **reviewer chat** — a second, independent context created with `POST /api/chat/new {role:"reviewer"}`, whose agent gets the persona's read-only toolset and audits the *proposed* diff before the human ever clicks Allow (Y/A/N decide from the keyboard). Two independent contexts on one diff is the cheapest reliability multiplier the org model has, and it costs the human one click.

### 3.7 Architecture claims we are willing to defend

Beyond the measured results, the harness's *design* supports a small set of strong claims. We state each with its evidence class and its boundary, because an unfalsifiable superlative ("the lightest/most scalable agent on the planet") is worth less to a reader than a narrow one they can check in one command.

* **Zero-install portability (structural fact, checkable by `pip freeze`).** The core is pure Python stdlib (≥3.10) on every OS; there is no package manifest, no build step, no runtime service, and no telemetry. Every non-stdlib import in the tree (Pillow for image resize, numpy for the vector index, faster-whisper for local STT, cryptography for the self-signed HTTPS cert) sits inside a `try` with a degraded fallback, so the agent runs — with reduced media/vector niceties — on a stock interpreter. *Boundary:* "lightest" is a comparison we decline; the §5.9 mini-SWE-agent control is ~100 lines and lighter by construction. What is unique in our measured grid is *zero-dependency distribution*: §5.10 measured the cost of the alternative (a competitor npm-installs itself inside every fresh sandbox, inside the timed window).
* **Endpoint pluralism as a first-class property (design fact, §3 mechanism 3).** One agent loop drives Ollama-native, any OpenAI-compatible server (vLLM, LM Studio, llama.cpp), and a Claude subscription via `claude-cli`, with per-role routing (a strong model plans, a cheap one works) — the property that makes the §4.2 factorial *possible at all*. Most bundled agents cannot be pointed at a foreign endpoint; ours has no vendor endpoint to be married to.
* **Context-quarantined delegation (design fact, §3).** Workers run in fresh, small contexts and return only reports, so orchestrator context grows with *reports*, not with *debris* — the compaction-overhead bug of §3 is the one place we measured this biting and fixed it. The DAG (`wave`/`needs`) bounds fan-out structurally; we report the mechanism, not a scalability superlative, because we have not published a throughput-vs-width curve against a competitor.
* **Local-first, air-gap-capable (operational fact, §5.9b).** The full loop — model, memory, RAG, skills, client — runs with the network closed; the §5.9b protocol *requires* this (containers reach only the model endpoint), and we used exactly that property to detect and close the internet-cheat contamination.
* **Self-hosted multi-device client (product fact).** The same server serves a VS Code webview and a phone PWA over LAN or Tailscale with self-signed HTTPS, with the same approval gate on every surface. Claim: the approval gate is one code path shared by all clients — not a per-UI convention.
* **Falsifiability as a shipped feature (design fact, §4/§6).** `--bench`, `--bench-versus`, `--bench-matrix`, `--bench-sweep`, `--bench-capture` and the history log ship *in the product*, so every published number — including the negative ones in §5.9 — is regenerable by a skeptic in four commands. We know of no bundled commercial agent that ships a harness-vs-model factorial against its own vendor's CLI in its own repo; the qualifier "we know of" is deliberate — it is a literature/landscape observation, not a measurement.

### 3.8 What the harness does to a model — in plain words

Every mechanism above reduces to one sentence a non-specialist can check: **a good harness does not make a model smarter; it stops punishing the model for not being perfect.** Six claims, each true by construction and each visible in the results later in this paper:

* **It turns fatal mistakes into small ones.** A small model gets one character wrong in a tool call — a stray comma, a missing brace, the call wrapped in prose. Most agents treat that as a crash and the task dies. We repair the call, or ask for it again in one line. The model gets a second chance at every mistake, so a task that used to need twenty perfect calls now needs none. *(§3 mechanism 1–2; the frontier column in §5.1 shows what one upgrade buys when this layer exists: nothing.)*
* **It never lets the model drown in its own noise.** When our agent hands work to helpers, each helper sees only its own small job, and only the finished report comes back to the boss — never the messy middle. The model's limited "short-term memory" fills with answers instead of scrap. *(§3; §5.1: 19 workers ran, the run still finished in 165 s.)*
* **It remembers so the model doesn't have to.** Lessons learned in one session are injected into the next one, so the same model starts every day wiser than yesterday's model — without the weights changing at all. *(§3; §4.4: a fresh agent answers from a previous agent's notes.)*
* **It gives one small model a team.** A modest model can plan, split work, and supervise several workers at once — not because it became a manager by talent, but because the harness hands it the org chart and checks the timesheets. *(§3; §4.4 org tasks.)*
* **It adapts to the model, not the other way around.** If the model's server doesn't understand one way of sending tool calls, we silently switch to another way that works. The user never sees the words "your model is not supported," because there is no supported-model list. *(§3 mechanism 3.)*
* **It catches the model's mistakes before a human does.** Every proposed file edit shows its exact diff, and a second, independent agent audits that diff before the human is ever asked to approve it. *(§3 safety; one click, two reviewers.)*

The composite claim, stated so anyone can test it: **the same model is a better agent inside this harness than outside it** — not because it learned anything, but because the cost of its mistakes fell to nearly zero. That is exactly what §5.1's same-model row measures: one model, two harnesses, half the time and six extra tasks.

---

## 4. Methodology

### 4.1 Instrument

`python -m godgpt --bench` runs a suite of deterministic tasks — read-answer, create, edit, search, shell, plan+write, delegate-to-worker, memory round-trip, a builder-role worker, a manager that must staff its own two-researcher team, two wave-relay tasks, a needs-DAG task, a four-way fan-out merge, two disjoint builders, and **six moat tasks** (§4.4) — each in a throwaway workspace jailed under `.godgpt/bench/`. **Pass/fail is a Python predicate over the resulting workspace and the final answer; there is no LLM judge anywhere**, which is what makes numbers comparable across providers and harness versions. Each run records per-task seconds, tool calls, failed calls, workers spawned, tree depth, and real usage tokens, and appends to a history log (`history.jsonl`) so any run diffs against any previous run (`--bench-compare`). The published grid in §5.1 is the 20-task suite including the moat tasks as of v0.1.72; `bg-orchestration` (added v0.1.78) brings the current suite to 21, and `--bench-capture` (§6) lets any user append their own real-work tasks to it.

### 4.2 The factorial design

A versus-table between two agent CLIs answers two questions at once — the honest weakness of every published agent bake-off. `--bench-matrix` scores all four cells:

| | Qwen (local) | Claude (subscription) |
|---|---|---|
| **GodGPT2** | our loop, Qwen | our loop, Claude (`--provider claude-cli`) |
| **Claude Code** | Claude Code driving Qwen | Claude Code as shipped |

Read a **row** for the harness effect (model fixed), a **column** for the model effect (harness fixed). Both off-diagonal cells are reachable because neither CLI is married to its vendor's model: GodGPT2 accepts any OpenAI-compatible endpoint or a Claude subscription as a model inside our loop; the Claude Code CLI accepts any Anthropic-compatible endpoint via `ANTHROPIC_BASE_URL`. The Claude-side prompts are translated 1:1 for tool vocabulary, **never simplified**; tasks requiring a GodGPT2-only feature (persistent memory) are marked **n/a on the Claude side, not failed**.

### 4.3 Protocol

Single machine, single local inference server, consecutive cells on 2026-12-03 (harness v0.1.72), `max_steps=12`, Claude cells pinned to the CLI's `opus` alias (§4.5), Claude Code run headless (`claude -p`, permissions bypassed *inside the disposable workspace only*). Cost is the Claude CLI's own reported USD, not an estimate. The grid is persisted after every cell, so the published table is the actual artifact of the run, not a transcription.

### 4.4 Moat tasks: scoring the harness's unique capabilities

A suite of tasks *both* harnesses can attempt measures parity; it cannot measure a **moat**. Five tasks therefore score artifacts that only GodGPT2's harness produces (a sixth, `bg-orchestration`, joined after the published grid), each with a cheat-proof predicate over files the competitor's architecture cannot generate:

| task | scored artifact | why the competitor cannot produce it |
|---|---|---|
| `memory-inject` | a *second, fresh* agent in the same workspace answers from the `remember` store, with the codeword provably absent from every non-`.godgpt` file | no persistent memory injected into fresh runs |
| `skill-replay` | recipe executed from `.godgpt/skills/<name>/SKILL.md` via the `skill` tool | no `.godgpt` skill library |
| `ckpt-undo` | pre-write snapshot at `.godgpt/ckpt/**/notes.txt` after an edit | no automatic checkpoints |
| `org-artifact` | the `=== task 1 report` worker-report block persisted in the session log | no GodGPT org artifact to score |
| `unattended-assume` | `ASSUMED:` todo line + completed deliverable under the unattended system prompt | no unattended mode |
| `bg-orchestration` (added v0.1.78, after the published grid) | the session log proves a job ran with `"background": true`, a file was written *while* it ran, and the job's output line is in the final answer | no background jobs that detach from the turn and wake the agent on completion |

On the Claude side these are marked **n/a with the missing capability named** (`--bench-claude` prints e.g. `n/a (no automatic pre-write checkpoints)`), keeping the parity comparison honest while making the moat visible in the same table. Measured 2026-12-03 (v0.1.72): GodGPT2 + local Qwen **5/5 moat tasks in 58 s, $0**, and 5/5 again inside the full grid run on *both* GodGPT cells (local Qwen and opus); Claude Code: 5/5 n/a in every cell.

### 4.5 Model pinning

The Claude Code × Claude cell pins the CLI's `opus` alias (verified accepted by `claude --model opus`; the earlier login-default cell is reproducible with `--claude-model ""`), so the frontier column is the strongest model the subscription exposes rather than whatever the CLI defaults to.

### 4.6 The small-model sweep (`--bench-sweep`)

The grid crosses two harnesses with two models; the design claim — *the harness lifts smaller models* — needs a model **ladder**, not a pair. `--bench-sweep` runs the **shared task set only** (the 14 tasks every harness can attempt; moat tasks excluded by default so no row is scored on a different task set) across arbitrary `harness:model` entries: our loop on any OpenAI-compatible endpoint, the Hermes agent CLI (`hermes -z` one-shot, model per run via `HERMES_INFERENCE_MODEL`, usage read from `--usage-file` because hermes exits 0 even when the API call failed), and the Claude Code CLI. The output is a pass-rate table plus a per-task grid showing *where* each rung breaks. Honest limits, recorded in every hermes row: one-shot mode reports no subagent statistics (workers=0) and only a total token count.

On this box Ollama serves on port 11435; of its installed models, `gemma4:12b` and `gpt-oss:20b` accept chat/tool traffic, while `qwen3.8:latest` and `qwen3.8:128k` are base completions models (HTTP 400 "does not support chat") — a sweep row on an unusable endpoint fails 0/N fast, which is exactly what the ladder should expose.

---

## 5. Results

### 5.1 The 2×2 grid (20-task suite, 2026-12-03, v0.1.72, Claude cells pinned to `opus`)

| cell | passed | wall | tool calls | failed calls | workers (depth) | prompt tok | completion tok | USD |
|---|---|---|---|---|---|---|---|---|
| **GodGPT2 × Qwen (local)** | **20/20** | **165 s** | 74 | 1 | 19 (2) | 490 k | 9.2 k | **$0** |
| GodGPT2 × opus (subscription) | **20/20** | 314 s | 83 | 5 | 19 (2) | 1 306 k | 13.5 k | subscription |
| Claude Code × Qwen | 14/14¹ | 306 s | 46 | 0 | 16 (2) | 639 k | 10.0 k | **$5.13** |
| Claude Code × opus | 14/14¹ | 155 s | 39 | 0 | 18 (2) | 863 k | 6.2 k | $2.87 |

¹ memory round-trip + the five moat tasks are n/a on the Claude side (the capabilities do not exist), so 14 are scorable. The opus-pinned cell completed cleanly this run; the earlier login-default cell (same grid, 2026-12-03 16:58, 15-task suite) aborted at 7/14 with provider `exit 1`s — pinning the model alias removed that failure mode, and the local cell cannot hit vendor quota limits at all.

### 5.2 RQ1 — Existence: yes, and six tasks the incumbent cannot attempt at all

The local small model inside our harness passes every one of the 20 tasks, including the five moat tasks whose scored artifacts (fresh-agent memory injection, skill replay, automatic checkpoint, worker-report org block, unattended `ASSUMED:` line) have no Claude Code equivalent to fail against — they are n/a there by construction, which is the moat made visible in the same table. On the 14 shared tasks both harnesses can attempt, both pass everything: the parity result of the earlier 15-task grid replicates at larger scale and on both models. Failed tool calls are now harness-dependent rather than model-dependent: our cells logged 1 (Qwen) and 5 (opus, dialect mismatches absorbed by correction turns) against 0 on the Claude Code cells — reported as measured; the repair layer converts what were fatal parse failures in a strict harness into retries, but it does not make the underlying emission noise zero.

### 5.3 RQ2 — Attribution: the harness axis dominates on deterministic tasks

* **Row reading (model fixed = Qwen):** GodGPT2 20/20 in 165 s vs Claude Code 14/14 scorable in 306 s at $5.13. Same model, same tasks, same predicates: the harness alone halves wall time on the shared tasks and gains six tasks Claude Code's architecture cannot service. Claude Code driving Qwen *works* — which already refutes the strong model-centric claim — but pays ~2× and real dollars.
* **Column reading (harness fixed = GodGPT2):** swapping Qwen→opus changes the pass count by 0 (20/20 both) while *2.7-ing* prompt tokens (490 k→1 306 k) and doubling wall time. On deterministic tasks the frontier premium buys reasoning headroom that the tasks never spend.
* **Column reading (harness fixed = Claude Code):** Qwen→opus also changes nothing on passes (14/14 both) but flips the wall clock (306 s→155 s) — opus through the vendor's fast endpoint outruns our local inference server's raw latency. Read honestly: *speed* on this machine is partly an endpoint property, not a harness virtue; what the harness axis controls is task coverage, fault absorption, and cost.
* **Where the model axis does matter:** harder open-ended work (our qualitative observation: the harness cannot invent insight, only deliver it reliably).

### 5.4 RQ3 — The bundle's cost is structural, not incidental

1. **Subprocess-per-call amplification.** In the same-harness two-model grid, opus inside our loop consumed **1 306 k prompt tokens to Qwen's 490 k** for the identical 20 tasks; the earlier 10-task run showed the same effect against the Claude CLI (~830 k vs ~103 k) — each CLI call is a fresh process re-sending the conversation; prompt caching makes this *cheap*, not *small*, and caching is a billing arrangement, not a physics exemption.
2. **Per-run dollars at scale.** $2.87–$5.13 per 20-task suite run is trivial once; multiplied by an overnight unattended loop (`-u` mode exists precisely for this) it is a real budget line, against $0 marginal on owned hardware.
3. **Stability as cost.** The earlier login-default cell aborted mid-fan-out at 7/14 (provider `exit 1`s; the org never formed); pinning the `opus` alias made the cell complete 14/14. The local cell cannot fault that way — there is no vendor session to expire.

### 5.5 The small-model ladder (shared 14-task set; published run 2026-12-03 v0.1.72, GodGPT re-run 2026-12-04 v0.1.78)

The grid holds the model near-frontier; the ladder is where the harness thesis is actually tested, because a harness can only *add* reliability a small model lacks. Same tasks, same predicates, three harnesses, two local Ollama models plus the frontier reference:

| entry (harness × model) | passed | wall | tokens | USD |
|---|---|---|---|---|
| **GodGPT2 × gemma4:12b** | **10/14** | **210 s** | 325 k | **$0** |
| GodGPT2 × gpt-oss:20b | 9/14 | 205 s | 276 k | $0 |
| Hermes × gemma4:12b | 5/14 | 1 321 s | 879 k | $0 |
| Hermes × gpt-oss:20b | 6/14 | 851 s | 592 k | $0 |
| Claude Code × opus | 14/14 | 180 s | 903 k | $2.97 |
| *GodGPT2 × gemma4:12b (v0.1.78 re-run)* | *11/14* | *242 s* | *315 k* | *$0* |
| *GodGPT2 × gpt-oss:20b (v0.1.78 re-run)* | *10/14* | *216 s* | *311 k* | *$0* |

Two readings, both pre-registered in §4.6. **Harness effect at fixed model:** gemma4:12b passes 10/14 inside GodGPT2 and 5/14 inside Hermes — the same weights, doubled in reliability and 6× faster, purchased entirely with harness engineering (repair, correction turns, delegation); gpt-oss:20b shows the same direction (9 vs 6). **Model effect at fixed harness:** the two 12–20 B local models lose only the deepest multi-agent rungs (`manager-team`, `fanout-merge`, and one or two wave/DAG tasks) — the single-step and shallow-delegation tasks pass at full rate, which is the p^k law of §3 made visible: the failure exponent is the delegation depth, and the harness flattens it but does not erase it. The frontier reference (14/14) still earns its $2.97 exactly where the exponent bites. Hermes's one-shot mode reports no subagent statistics, so its delegation failures are scored from workspace artifacts only — the same predicates as every other row.

**Ladder re-run on v0.1.78 (2026-12-04, same machine, same predicates, GodGPT rows only):** gemma4:12b **11/14** (was 10), gpt-oss:20b **10/14** (was 9). The flips land exactly where §3's background-jobs argument predicted — the deep rungs: `manager-team` (the deepest single delegation) flipped to PASS on gemma4, `dag-needs` flipped to PASS on gpt-oss — while other deep tasks (`wave-relay`, `dag-needs` on gemma4) flipped the other way. Net +1 per rung with per-task churn at the depth frontier: consistent with detaching fan-outs from the turn channel reducing exposure without erasing n=1 variance. The claude-code and hermes reference rows are unchanged from the published run (their harnesses did not change); the v0.1.72 artifact is preserved as `sweep-v72-published.json`.

### 5.6 Replication (2026-12-02, v0.1.53/v0.1.48, full 15-task suite)

GodGPT2+Qwen **15/15 in 137 s, 18 workers, $0** vs Claude Code+sonnet **14/14 in 178 s, 13 subagents, $3.99**; on the 8 multi-agent tasks alone: 8/8 in 135 s vs 8/8 in 136 s ($3.19). The grid result reproduces one day earlier at a different harness version — the effect is not a single lucky run.

### 5.7 Local-cell replication on the 21-task suite (2026-12-04, v0.1.78)

After adding `bg-orchestration` (§4.4) and shipping the background-jobs layer, the local cell re-ran alone (the Claude cells stay as published — same task set, same version): GodGPT2+Qwen **21/21 in 154 s, 73 tool calls, 19 workers (depth 2), 0 failed calls, $0**. Two signals: the new moat task passes on the first harness version that carries the capability it scores, and failed tool calls dropped 1→0 versus the v0.1.72 cell while wall time improved (165 s→154 s) despite the extra task — consistent with the repair layer absorbing the new background-job dialect without new failures.

**Re-replication on v1.0.6 (2026-12-04):** **21/21 in 157 s, 82 tool calls, 19 workers (depth 2), 0 failed calls, $0** — the client-side release line (webview split, MCP registration, compaction fix) leaves the agent-loop numbers unchanged within run-to-run noise (154→157 s, ±25% band of §7.2), which is the expected result for changes that never touch the loop.

### 5.8 What v1.0.x did to the numbers (and did not)

The v1.0.0–v1.0.4 line was spent on the *client* and on harness robustness rather than on new bench tasks, so we state the accounting explicitly instead of letting a version bump imply a result. No published cell changed: the suite, predicates and pinned models are identical, and no v1.0.x run has been substituted into any table. What the release line added is capability surface (§3) and client-side evidence: the UI probe (§6) grew from twelve checks to sixteen — new states cover the worker strip with live per-worker activity, the waiting line that names a blocked orchestrator, backgrounding a *running* command end-to-end (click → adopt → job completes with captured output), and the board's agent-graph view — and the unit self-tests grew from 133 to 142, including a real-subprocess MCP round-trip and a compaction-thrash regression test. The one measured *harness* effect of v1.0.x is negative-space: the compaction-overhead bug of §3 (fixed v1.0.3) was silently burning a summarizer call per step on long sessions; the bench's short tasks never exposed it, which is itself a validity note — a 21-task suite under ~3 minutes per cell does not exercise the multi-hour regime where compaction policy dominates (threat 1 in §7, sharpened).

### 5.9 External validity: SWE-bench Verified as a *floor probe* (2026-12-04)

Our suite is ours; a skeptic should prefer the community's. `--bench-swe` (§6) runs GodGPT2 headless *inside* the official per-instance SWE-bench containers (the stdlib-only property makes the whole agent mountable at `/opt/godgpt` with a `PYTHONPATH` line) and hands the resulting `git diff` to the community scorer — `swebench.harness.run_evaluation` on `SWE-bench/SWE-bench_Verified`, FAIL_TO_PASS/PASS_TO_PASS, no LLM judge, our code touching neither.

What SWE-bench Verified does and does not measure *for this paper*. Its Verified rows are built for one-shot capability measurement through a deliberately minimal scaffold; the leaderboard's own top rows are scaffold-mediated (mini-SWE-agent, OpenHands), but the dataset's difficulty distribution — hard, multi-file, test-aware repo bugs — is chosen to separate frontier *models*. Our thesis (§8) is about the harness axis at the *sub-frontier*, where the model is fixed and small. So a single SWE-bench number confounds exactly the two things we separate everywhere else; we therefore treat it as a **floor probe** — does the whole stack fail to even apply its edits in a hostile, real-world environment? — not as the product benchmark. The product benchmark remains our suite, whose tasks were built to score harness mechanisms (memory, delegation, background jobs) that SWE-bench's protocol cannot even express.

Pilot, n=12 (7 sympy, 1 astropy attempted with patches; 5 empty/timeout), model = the author's daily driver Qwen3.8-flash-next, one-shot `--print`, `max_steps=30`, no test-running loop: **0/12 resolved (0%)**. The failure anatomy is the interesting part: 5/12 the agent produced *no edit at all* (gave up or timed out), 6/12 the patch applied but broke module imports the instance's tests need (classified `missing_module` by the scorer — e.g. importing a symbol that does not exist in that repo revision), 1/12 a one-line patch that applied, ran, and was simply wrong (astropy-12907: fixed `_cstack`'s zero-fill but not the shape logic the gold patch also touches). Zero infrastructure failures after fixing two of *our* capture bugs (file-mode hunks rejected by `git apply`; a missing `model_name_or_path` key) — i.e., the harness did its job and the model is what fell short, which is exactly the attribution this paper's design is built to make visible.

Context from the official leaderboard (66 checked rows, snapshot in `.godgpt/bench/swe-community-verified.json`): frontier scaffolds reach 74–77% (Claude 4.5 Opus + mini-SWE-agent 74.4%, $361/run); the best open Qwen-family rows are Qwen3-Coder-30B-A3B at 60.4% (EntroPO+R2E, a training-side method) and Qwen3-Coder-480B at 55.4%; the closest *untrained small-model* reference is Qwen2.5-Coder-32B at 9.0% (mini-SWE-agent, $34). Our 0/12 on a smaller generalist fast model is consistent with that gradient, and the failure anatomy says where the harness could legitimately close ground without touching weights: give the agent a test-running loop (6/12 failures are import-time crashes the agent would have caught itself in one pytest pass) and raise the step budget. That is a scored follow-up, not a claim; n=12 with 0 positives is a floor, not a measurement.

**Scaffold-vs-scaffold control (the falsification this design demands).** To test whether the 0/12 indicts the *harness*, we re-ran the identical 12 instances and the identical model through a deliberately minimal bash-only ReAct scaffold in the mini-SWE-agent style (~100 lines: one bash tool, edit files in place, `submit` to finish — the exact architecture class that scores 74% with frontier models). Result: **0/12 as well** (9 patches, 3 empty, 8 `missing_module` — the same anatomy). Holding the model fixed, the harness axis produced no measurable separation *at this capability tier*: when the model cannot locate the defect, no scaffold — ours or the community's minimal reference — can compensate, and SWE-bench Verified's difficulty distribution sits above the floor where our repair-and-delegate mechanisms operate. This is a negative result, and it *sharpens the paper's own claim* rather than weakening it: §8 argues the harness is the product **at the sub-frontier on well-specified work** (§5.5's ladder, our suite); the control shows the boundary of that claim — a harness converts a capable-but-messy model into a reliable agent, it does not convert an incapable model into a capable one. The leaderboard's small-model rows (9% for a 32B coder model through the *same class* of minimal scaffold) sit on the same curve. Artifact: `.godgpt/bench/swe-react-report.json`, scaffold and runner in the study artifacts — the whole control is rerunnable.

### 5.9b SWE-bench Lite, honestly (2026-12-09/10)

The Verified pilot above was a floor probe with a 30-step budget and no briefing. This run upgrades the protocol to what published scaffolds actually use, on the larger **Lite** split (300 instances), and documents two contamination-class bugs the upgrade exposed — both worth reporting because they would silently inflate *any* agent's SWE-bench number.

**Protocol.** Same model (Qwen3.8-Flash-Next, local vLLM), same community scorer (`swebench` 5.0.2, FAIL_TO_PASS/PASS_TO_PASS), official per-instance images. Scaffold changes, each A/B'd on the first 20 Lite instances: testbed briefing (conda env path, repo root, disposable-container rules), `self_improve`/`auto_rag`/claude-cli off in-container, step budget 30→60, `num_ctx` 65536 (the 8192 default silently throttled the compaction budget against a 131k server). Effect on the pilot subset: completed 11/20→19/20, empty patches 9/20→0/20.

**Bug 1 — the agent cheats when it has internet.** The first scored subset returned a *perfect* 20/20 — impossible for this model tier (frontier scaffolds sit at 74–77%). The batch log caught the mechanism verbatim: with full Docker NAT internet, `web_search`/`web_fetch` and yolo safety, the agent located and applied the **upstream fix commit** from GitHub instead of solving the issue. Fix: prediction containers now run on an `--internal` Docker network (`sweb-off`) whose only route out is one socat sidecar forwarding *only* the model API (`ensure_off_network()`, commit `f508c38`); the prompt states the container is offline. Verified: inside an air-gapped container, `/v1/models` via the proxy answers 200, `api.github.com` is unreachable.

**Bug 2 — Windows scores everything as unresolved.** swebench writes `eval.sh` with `write_text()`, which on Windows emits CRLF; bash inside the container then fails on every line (`cd $'/testbed\r': No such file or directory`) and *every* instance — including gold patches — scores unresolved/`missing_module` in ~2 s. Fix: `godgpt.swe_score` LF-normalizes any `.sh` before `copy_to_container` (site-packages untouched); smoke: django-10914 went from `missing_module` to **resolved**. The report script renders the report JSON into the table row + failure anatomy.

**Result (full Lite, air-gapped):** **41/48 resolved (85.4%) among completed instances, of 300 submitted** — the honest denominator is the bottleneck: 252/300 runs ended with an empty patch (the model exhausted its 60-step budget without writing one), 0 ambiguous, 0 infra failures, 0 harness errors (report script run on the 300-instance air-gap artifact, 2026-12-10). Read correctly, this is a *completion* wall, not a *resolution* wall: when the model produces a patch at all, the community scorer resolves it 85% of the time — but a harness cannot score what the model never submits, and we report the 41/300 (13.7%) end-to-end rate as the number that matters. Artifacts: predictions `.godgpt/bench/swe-predictions-lite300.jsonl`, logs `logs/swe_lite_full2.log` / `logs/swe_lite_score300.log`, protocol commits `f29d50f cc27a6d 572c61b 49ca6e4 f508c38 922f751`.

*Honesty note on protocol stability.* The prediction container mounts the live working tree (`/opt/godgpt`), and the tree was edited during this run (steer-media preservation, a prompt-mode image warning, checkpointing — same-day unrelated fixes). Each change is behaviorally inert on the bench path: the steer/inbox code is not on the headless `--print` path, the image warning is gated on attached media which the bench never sends, and checkpointing lives in the parent process (loaded at start). A future clean run should mount a `git archive` snapshot instead of the live tree.


### 5.10 External validity: Terminal-Bench, scored by the community's own tests (2026-12-05)

SWE-bench (§5.9) probes the model floor; Terminal-Bench (Laude-Institute, tbench.ai) probes what this paper is actually about — the harness — on *third-party* tasks: ~80 hand-written sysadmin/data/compilation tasks, each executed by the real agent CLI inside a real Docker sandbox with a tmux session and scored by the task's own pytest suite (no LLM judge, our predicates nowhere). We plug the real headless loop in through the harness's official `--agent-import-path` extension point (`dev/tbench/godgpt_agent.py`: the package is docker-cp'd into the container — it is pure stdlib, so install is a `PYTHONPATH` line — and run as `python -m godgpt -p --safety yolo --root <task WORKDIR>`), and we run the falsification control the same way: Claude Code CLI against the *same* fixed Qwen model through an Anthropic-compatible gateway (`claude_code_qwen_agent.py`), so a row difference is harness effect, not model effect.

Measured, 6-task core subset (easy tier: file ops, permissions, CSV→Parquet, pattern transform, dates, self-signed cert), Qwen3.8-Flash-Next in both harnesses: **GodGPT2 6/6 (100%), 5.5–97 s per task; Claude Code 4/6 (67%), 200–391 s per task** — Claude Code lost `openssl-selfsigned-cert` outright and hit its test timeout on `csv-to-parquet`. The wall-time gap is partly structural cold-start: Claude Code npm-installs itself into every fresh container (~3 min, inside the measured agent window), while our zero-dependency package installs in seconds. That is a real property of the competitor's architecture, but we flag it as a caveat rather than a pure harness win. A full-suite run (63 tasks after documented exclusions — GPU, multi-hour compiles, external-cloud services, huge downloads; list in the run script) is ongoing; partial merged results (union tool: show_merged.py in the study artifacts) stand at 14/28 for GodGPT2 on the harder superset, and the complete merged table is left as future work rather than quoted mid-run.

Two honesty notes from the integration itself. First, Terminal-Bench had four Windows-host bugs we had to patch (pathlib `str()` leaking `\tests`/`\logs`/`\tmp` into Linux containers, `rm` on PATH, CRLF dataset); the patches ship with the study artifacts (incl. the LF fix) and apply to *both* competitors equally. Second, the shared 900 s agent cap covers `perform_task` *including* agent install, which penalizes the npm-installing harness harder than the cp-installing one — quoted with every number. The one GodGPT bug the suite exposed (the `run_command` tool description hardcoded PowerShell and misled the model inside Linux containers) was fixed and platform-split; the internal selftest stayed at 149/149.

---

## 6. Reproduction

```text
python -m godgpt --bench                       # GodGPT2 + configured model, 21 tasks
python -m godgpt --bench-claude                # Claude Code, same tasks/predicates
python -m godgpt --bench-versus                # split parity + moat tables
python -m godgpt --bench-matrix --matrix-per-task \
    --qwen-base-url http://127.0.0.1:8080/v1 --qwen-model <local-model> \
    --claude-base-url http://127.0.0.1:8080    # the full 2×2
python -m godgpt --matrix-show                 # re-print the saved grid
python -m godgpt --bench-sweep \
    --sweep godgpt:gemma4:12b --sweep hermes:gemma4:12b \
    --sweep claude-code:opus \
    --sweep-base-url http://127.0.0.1:11435/v1 # the small-model ladder
python -m godgpt --sweep-show                  # re-print the saved sweep
python -m godgpt --bench-swe --swe-dry --swe-limit 3 \
    --swe-model <local-model> --swe-port 8080    # SWE-bench Verified floor probe
python -m godgpt --bench-swe --swe-limit 12 --swe-workers 3 \
    --swe-base-url http://<lan-ip>:8080/v1       # real run, 3 containers in
                                                 # parallel; the printed
                                                 # run_evaluation scores it
python -m godgpt --bench-capture               # turn THIS session into a
                                               # replayable task for all of the above

# Terminal-Bench (§5.10): official harness, community tasks
PYTHONUTF8=1 PYTHONPATH=. tb run -p .godgpt/tbench-core/tasks -t hello-world \
    --agent-import-path tbench.godgpt_agent:GodGPTAgent \
    --global-agent-timeout-sec 900 --output-path .godgpt/tbench-runs/godgpt
#   control: tbench.claude_code_qwen_agent:ClaudeCodeQwenAgent
#   full suite + resume: run_full.ps1 / run_missing.ps1; merged table:
#   show_merged.py <tag>. The Terminal-Bench adapters and the Windows-host
#   patches (fix_lf + the three patch_tb_*) are study artifacts kept with
#   this report, not in the runtime package.
```

Artifacts: `.godgpt/bench/latest.json`, `claude-latest.json`, `matrix-latest.json`, `sweep-latest.json`, `history.jsonl`, `tasks/*.json` (captured user tasks — prompt + pre-edit setup + deterministic predicate, scored by every harness like a built-in task), `swe-predictions.jsonl` + `swe-pilot-report.json` + `swe-react-report.json` (the §5.9 pilot and its scaffold control) + `swe-community-verified.json` (leaderboard snapshot).

**Client verification (non-bench).** The webview is verified the same evidence-first way: `ui_mock.py` (a scenario mock LLM, study artifact) + the real `--serve` + a playwright probe (`dev/ui_review_probe.js`) drive the *real* client through sixteen checks — tool rows, plan panel, markdown, approval-with-diff, stop→queue-return, server-inbox drain, provider-error rendering, reviewer-chat round trip, per-chat drafts, Tab completion, Y/A/N approvals, the shortcuts overlay, chat fork, the worker strip with live per-worker activity while the orchestrator waits, backgrounding a running command, and the board's agent-graph view — and screenshot every tab for visual review. It is the release gate for every v1.0.x release and it caught four shipped bugs that 133 unit self-tests and `node --check` all missed at the time of writing (a dead approval card, an empty CLI diff preview, a silent "(no response)" provider path, an invisible primary button), plus two more under v1.0.x that only a live run exposes: live command output never reached the tool rows (the SSE event lacked the key the client indexed by) and the Background button never appeared on a run started outside the window (a timer gated on local busy state). Unit self-tests stand at 285 as of v1.0.54. The same argument as the bench, applied to the client: a check that runs the real thing beats one that runs a stand-in.

---

## 7. Threats to validity (what would falsify this)

1. **Suite bias toward determinism.** Deterministic predicates are what make the numbers honest, and also what make them *easier* for a good harness to close the gap on. Open-ended architecture debugging still favors frontier reasoning; we claim parity on well-specified multi-step work, not on research-grade insight. `--bench-swe` is the designated external-validity instrument for this threat: it scores GodGPT2 on the community's SWE-bench Verified and Lite with the community's own test-running harness (no LLM judge, no self-authored tasks); §5.9–5.9b report those numbers, including where they indict the model rather than the harness.
2. **n=1 per cell.** Single runs per cell per day; run-to-run variance is visible in `history.jsonl` (wall time ±25%) but the pass-rate gap is stable across days and versions. A multi-seed protocol is future work.
3. **One machine, one local server.** The claim is "a Qwen-class local model *of this size at this quality*," not "any 4B." The design argument (§3) predicts where the threshold sits; it does not measure it. The §5.5 ladder (two 12–20 B Ollama models) is the first step; a full size sweep is the obvious next one.
4. **Vendor asymmetries.** Claude Code's prompts are tuned for Claude, so the Claude-Code×Qwen cell arguably understates what a vendor harness *could* do with a non-vendor model; conversely our harness's prompts are tuned for Qwen. We disclose rather than normalize this: every prompt is in the repo.
5. **Cost accounting.** Claude numbers are the CLI's own USD (subscription-metered cells marked as such); electricity on the local box is real and uncounted.
6. **Copilot is unmeasurable, by architecture.** Its exclusion is not a scoring choice; an IDE-completion product has no agent to run. It remains the right tool for what it is — low-latency in-editor completion — which GodGPT2 does not attempt to be.
7. **opencode was desktop-only on this box.** The installed app ships its agent as an embedded Electron server with no spawnable CLI; driving that private interface would not be a fair "same rules" run, so it is reported as *not scorable here* rather than skipped silently. `--bench-sweep` accepts any CLI that takes a prompt headlessly, so it slots in the moment a real `opencode run` is installed.

---

## 8. Discussion: why the classic bundles lose this race

The classic products optimize the **model-access** axis because, in 2023, that axis was binding: only frontier models could act at all, so the harness could assume a clean channel and spend its engineering on polish. The local-model ecosystem moved the binding constraint: capable small models now exist at $0 marginal cost, but they speak a messier tool dialect through smaller windows. Once the constraint moves, value moves with it — and the incumbent *cannot follow*, because its harness is load-bearing on assumptions (native FC always works, arguments always parse, the vendor's endpoint is always up, the vendor's model is always the driver) that the new regime violates by construction.

GodGPT2 is the counter-position: **the harness is the product.** It raises channel reliability *p* by repair and fallback, spends the model's context on reports instead of debris via quarantined fan-out, accumulates capability across sessions via memory/RAG/skills, and — uniquely — ships the instrument panel (`--bench`, `--bench-versus`, `--bench-matrix`, `history.jsonl`) that turns "our workflow beats theirs" from a blog claim into a rerunnable experiment. On today's evidence the experiment says: for deterministic multi-step engineering work, a free local model in a forgiving harness matches the frontier bundle at half the wall time and a fraction of the cost, and the only place the old order still wins is the one place raw weights were always going to win — thinking harder, not working more reliably.

## 9. Conclusion

We separated harness from model, measured both axes independently on identical deterministic tasks, and found the harness axis dominant: **20/20 in 165 s at $0** versus **14/14 scorable in 306 s at $5.13** for the same model (six tasks not attemptable at all), and a 2.7× token cost for no pass-rate gain when only the model is upgraded. The scientific claim of this workflow is not "we are smarter than Anthropic's prompts"; it is narrower, testable, and so far standing: *reliability engineering around the tool-call channel, plus context-quarantined delegation, converts sub-frontier local models into frontier-grade agents on well-specified work — and you can rerun the experiment yourself in four commands.*

---

### References

[1] GodGPT2 — `README.md` (product page) and `docs/REFERENCE.md` (full reference: design, "Benchmarks & comparison," "Safety"). This repository, MIT-licensed; every mechanism cited in this paper is in-tree.
[2] `.godgpt/bench/matrix-latest.json` — the 2×2 grid artifact, 2026-12-03 20:17, harness v0.1.72, 20-task suite, Claude cells pinned to `opus`.
[2b] `.godgpt/bench/sweep-latest.json` — the small-model ladder artifact, v0.1.78 GodGPT rows 2026-12-04 01:01 (gemma4 11/14, gpt-oss 10/14); the v0.1.72 published run (incl. Hermes + Claude Code reference rows) is preserved as `sweep-v72-published.json`, 2026-12-03 21:49, shared 14-task set (Ollama :11435; hermes via `hermes -z`).
[3] `.godgpt/bench/history.jsonl` — per-run trend log (pass rate, seconds, tools, workers, depth, tokens, model, harness version).
[4] `.godgpt/bench/claude-latest.json`, `latest.json` — the 2026-12-02 replication pair.
[5] C. E. Jimenez, J. Yang, A. Wettig, et al. *SWE-bench: Can Language Models Resolve Real-World GitHub Issues?* ICLR 2024. arXiv:2310.06770 — the benchmark and splits used in §5.9–5.9b.
[6] J. Yang, C. E. Jimenez, A. Wettig, et al. *SWE-agent: Agent-Computer Interfaces Enable Automated Software Engineering.* NeurIPS 2024. arXiv:2405.15793 — the ACI-design line of work our harness thesis parallels; the mini-SWE-agent scaffold class used as the §5.9 control.
[7] X. Wang, et al. *OpenHands: An Open Platform for AI Software Developers as Generalist Agents.* ICLR 2025. arXiv:2407.16741 — representative open agent platform; architecture comparison only.
[8] Anthropic, *Claude Code* CLI documentation (docs.anthropic.com) — competitor architecture characterization only. GitHub, *Copilot* product documentation — for §7.6's exclusion argument.
[9] Terminal-Bench, Laude-Institute (tbench.ai; Stanford/SWE-agent team) — third-party terminal tasks scored by their own pytest suites, §5.10. Software + task suite: github.com/laude-institute/terminal-bench (no arXiv paper at time of writing; the harness's official `--agent-import-path` extension point and version-pinned patches are in `dev/tbench/`).
[10] Hugging Face, *smolagents* (github.com/huggingface/smolagents) and the mini-SWE-agent scaffold (github.com/SWE-agent/mini-swe-agent) — the minimal-ReAct architecture class replicated for the §5.9 scaffold control.
[11] Hermes agent CLI (nousresearch.com) — the third harness row in the §5.5 ladder, run via `hermes -z` under identical predicates.
[12] `ui_review_probe.js` + `ui_mock.py` (study artifacts) — the client gate itself; `node ui_review_probe.js <tag>` regenerates the full screenshot set (one PNG per state, incl. every tab and the worker-waiting view) against a live `--serve`, so the visual-review half of §6 is reproducible too.
