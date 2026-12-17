# GodGPT2 Roadmap — Harness-First, Evidence-First

v1.0.54 · 2026-12-17 · supersedes v1.0.6 (2026-12-04); this is the plan of record.

The thesis (docs/PAPER.md): *the harness is the product.* Every item below is
therefore scored the same way the paper scores everything else: it must move a
number we can already measure (bench pass rate, wall time, tokens, failed tool
calls) or remove a UX friction we can point at in the code (path:line below).
No item is on this list because another agent product has it.

---

## 1. UX pain points, evidenced from the code

| # | Pain | Evidence | Severity |
|---|------|----------|----------|
| P1 | **Approvals are blind.** The approval card shows raw JSON args (`main.js:1424-1433`); for `edit_file` the human must mentally diff `old_text`/`new_text` against a file they aren't looking at — so they click Allow on faith, which defeats the gate. (resolved v0.1.74 review-first diff cards; `main.js` itself split into webview modules in v1.0.6) | `vscode-extension/webview/chat.js:962`, `godgpt/serve.py:867` | high |
| P2 | **Cost is invisible mid-run.** Tokens are only summed at the end (`/api/usage`); there is no per-turn or per-chat dollar/token readout in the webview, so a runaway compaction loop is discovered after it happened. (resolved v0.1.75 live usage chip) | `godgpt/serve.py:668` | medium |
| P3 | **The pending queue is client-local.** While a run is busy or a restart is pending, `/api/run` 409s and the webview re-queues *in that browser only* (`main.js:18-19`, `restoreQueue` `:2969`); a second window or phone can't see or drain it. (resolved v0.1.76 server-side inbox; 409-vs-park logic now `godgpt/serve.py:2585`) | `godgpt/serve.py:2585` | medium |
| P4 | **Plan panel is stale between `todo` calls.** The plan only repaints when the agent invokes `todo`; a long tool sequence can drift far from the displayed plan. | webview plan render, driven solely by `todo` events | low |
| P5 | **Deep fan-outs still fail on small models.** The ladder (PAPER §5.5): 12–20 B models lose exactly `manager-team` / `fanout-merge` / wave-DAG rungs — the harness flattens p^k but one giant `task` call is still one giant channel. | `.godgpt/bench/sweep-latest.json` | high (research) |
| P6 | **Checkpoint is undo-only.** `checkpoint.get_book` supports last-write undo; there is no "rewind the workspace to turn N" or "fork a chat from turn N" even though the snapshots exist. (resolved v0.1.78 rewind / v1.0.1 fork) | `godgpt/checkpoint.py` | medium |
| P7 | **Restart window drops messages.** During a pending restart `/api/run` refuses (409) and relies on the client retrying; a message typed in that window has no server-side durable landing spot. (resolved v0.1.76 with P3 — the inbox drains after the respawn) | `godgpt/serve.py:2585` | low |

## 2. Roadmap

### Now (v0.1.x — quick wins, each < ~150 lines, each ships with a selftest)

1. **Review-first approval cards.** *(fixes P1 — ✅ shipped v0.1.74)* Server attaches a compact
   unified diff to `approval_req` for `edit_file`/`write_file` (computed from
   the pre-write checkpoint it already takes); webview renders it with the
   existing `diff` styling instead of raw JSON. Deny stays one click.
   *Metric: none numeric — this restores the meaning of the gate.*
2. **Live cost chip.** *(fixes P2 — ✅ shipped v0.1.75)* Every provider reply
   pushes hub totals to a new `ui.usage()` → SSE `usage` → the ctx chip
   repaints mid-run (in/out/reqs/tools/fails + context fill).
3. **Server-side pending inbox for 409s.** *(fixes P3/P7 — ✅ shipped v0.1.76)*
   `/api/run` while busy or restart-pending now parks plain text in the
   *server* inbox (`_park_or_start`, 202 + `{inbox:n}`) instead of 409:
   drained between turns or as a follow-up run, persisted across restarts,
   visible to every window on the Board. Media/unattended/slash bodies still
   409 (they need the full run path). Verified live against a real
   `--serve` + mock LLM (park → follow-up run confirmed in history + board).
4. **`jobs` parity in CLI.** *(✅ shipped v0.1.75)* `/jobs` lists the registry,
   `/job <id> [read|kill|wait [s]]` matches the webview strip from the REPL.

### Next (v0.2.x — breakthroughs that only this harness can ship)

5. **Session → bench task.** *(the moat multiplier — ✅ shipped v0.1.77)*
   `--bench-capture [id]` reads the session log + checkpoint book and writes
   `.godgpt/bench/tasks/<id>.json`: prompt = the user's real ask (RAG preface
   stripped), setup = the pre-edit bytes the harness already snapshotted,
   check = deterministic predicate (created files exist non-empty + edited
   files still contain the anchor the session's edit introduced). Captured
   tasks join `--bench`, `--bench-versus` and the `--bench-sweep` shared set
   for every harness (claude-code/hermes included — prompt+setup+predicate is
   harness-agnostic). No LLM judge; the JSON is a plain editable file.
   *Metric: your own work becomes a rung on your model ladder.*
6. **Checkpoint timeline: rewind & fork.** *(fixes P6 — rewind ✅ shipped
   v0.1.78, fork ✅ shipped v1.0.1)* `/rewind` lists the kept turns, `/rewind <n>`
   restores the workspace to the START of turn n (snapshots applied newest-first,
   created files deleted, older turns kept; works in CLI, REPL slash and webview
   composer). Fork ships as the ⑂ button on every chat chip: `POST /api/chat/fork`
   copies the chat's persisted conversation into a brand-new chat that replays it
   (`upto=N` keeps only the first N user turns); the source keeps running
   untouched. *Deferred:* the per-turn History-view control; the moat bench task
   waits until rewind is reachable from a tool, not only a slash command.
7. **Background-first orchestration.** *(✅ mechanism + moat task + ladder
   re-run shipped v0.1.73–78)* Jobs + wake-on-completion shipped; the
   `bg-orchestration` moat task scores a supervised background job (1/1 on
   the first version that carries the capability); the ladder re-run on
   v0.1.78 gained +1 pass per rung, flips concentrated at the depth frontier
   (PAPER §5.5). *Deferred:* auto-suggesting `task(background:true)` at
   ≥3 workers (needs prompt A/B on the matrix to prove it doesn't regress
   shallow tasks).
8. **Cross-chat review.** *(✅ shipped v0.1.83)* `/api/chat/new {role}` builds
   a chat whose agent carries that job title's persona with a read-only tool
   kit (`ensure_agent` honors `ctx.chat_role`); every diff card has a
   **Review** button that opens a reviewer chat auditing exactly that diff —
   two independent contexts, one verdict line (SHIP / FIX FIRST). Probe
   state 6 proves the whole flow end-to-end (button → new tab → verdict).
9. **Live UI probe as a release gate.** *(✅ harness shipped v0.1.80 —
   `ui_mock.py` + `ui_review_probe.js` (study artifacts))* A scripted mock LLM + real
   `serve.py` + playwright drives the real webview through the states that
   unit tests can't reach (tool rows, plan, markdown, approval-with-diff,
   header chips) and screenshots them for visual review. Its first full run
   caught **three shipped bugs** that `node --check` and 131 selftests all
   missed: approval cards throwing `ReferenceError: diffBody` (v0.1.74's
   headline feature was dead on arrival), `preview_diff` grabbing
   `Path.root` (the drive letter) so every CLI approval preview was empty,
   and the OpenAI provider silently returning "(no response)" for any server
   that ignores `stream:true`. *Rule: before any v0.2/v1.0 release, run the
   probe and look at the screenshots.* Remaining: capture the error/stop,
   queue-inbox and worker-strip states too.

### Toward v1.0.0 (UI polish pass, evidence = probe screenshots)

- ✅ Run the probe, judge every screenshot (states 1–7 incl. the full tab
  tour), fix, re-run — done through v0.1.86; every tab now renders content
  and every core state has a green check.
- ✅ Approval card: Allow is the visually primary button (`.apbtn.primary`
  existed as a class with no rule — Deny's red was the only strong color);
  diffs >40 lines fold so the buttons stay on screen (v0.1.84).
- ✅ Empty states: Board was a blank void — now a quiet hint like the chat
  one (v0.1.85); Memory/RAG/Agents already greeted correctly.
- ✅ Header icons: all six carry descriptive tooltips (verified against the
  code — no change needed).
- ✅ Composer: half-typed messages survive a chat switch (per-chat drafts,
  v0.1.86).
- ✅ Provider errors read like a person, not a JSON dump (v0.1.82).
- ✅ Fork a chat: the ⑂ button on every chat chip replays a chat's persisted
  conversation into a brand-new chat, source untouched (v1.0.1).
- Then: version bump ritual → README feature list refresh → PAPER numbers
  refresh → tag v1.0.0.

### v1.0.5–1.0.6 — live board + external validity (2026-12-04)

- ✅ Board shows parallel chats live: all-chats view polls every 4 s while the
  tab is open; chat→chat `chat`-tool hand-offs land on BOTH chats' boards
  (v1.0.5) — the audit trail now covers inter-chat interaction.
- ✅ SWE-bench Verified adapter (`--bench-swe`): GodGPT2 mounts read-only into
  the official per-instance images (stdlib-only pays off), community harness
  scores the patches. Pilot n=12 = 0/12 with full failure anatomy (PAPER §5.9);
  next scored step = a test-running loop inside the container.
- ✅ webview split (v1.0.6): main.js's 4031 lines → 15 feature modules with no
  build step (load order traced, probe v45 PASS 0 errors) — "all in one file"
  is now only true of nothing.
- *Deferred:* auto-suggest `task(background:true)` at ≥3 workers (needs a
  prompt A/B on the matrix). (The per-turn History-view fork control shipped
  in v1.0.23 — see below.)

### v1.0.7–1.0.54 — delegation as a default + free compute (2026-12-05→17)

- ✅ Waves + dependency DAG in the task tool *(the P5 rungs, shipped earlier
  but never checked off here: waves v0.1.26, `needs:[n]` DAG v0.1.47)* — a
  builder starts when ITS researcher returns, not at a wave barrier; cycle
  break + per-dep report blocks (`godgpt/tools/task.py:345-358`, selftest
  "needs=[n] is finer than waves"). The `dag-needs` / `fanout-merge` bench
  rungs score it.
- ✅ Company roles and managers to depth 3: `max_delegate_depth`
  (`godgpt/config.py:87`, cap enforced in `godgpt/tools/task.py:31-47`),
  named role profiles with their own model/tool kit (`cfg.roles`,
  file-based `.godgpt/agents/*.md` since v0.1.40, "a role written as opus
  runs on Claude" v1.0.21), and the `manager-team` moat task. The depth-3
  swarm demo video (2026-12-16) exercises it end to end.
- ✅ Per-task model routing: the orchestrator picks a model per task from a
  generated menu (`prompt.task_models_hint`, `agent.py:1216` per-task pick,
  `task.model free[:id]`), with per-role models + `fallback_models` priority
  and a per-chat model picker (v1.0.41); local workers can sit under a
  Claude main (v1.0.42).
- ✅ Free-provider auto-switch router (v1.0.33–1.0.34): provider `free`
  (`godgpt/free_router.py`) fails over across free hosted presets with
  shared cooldowns and never switches mid-stream; per-preset model priority
  (`free_models`), Free pool panel in Settings and on the phone page.
- ✅ Phone UI `/m` (v1.0.31–1.0.32, closes roadmap 12): the same agent over
  `GET /m?t=…` on the `--serve` server (`godgpt/mobile.py`) — chats, steer,
  queue, approvals, worker strip, folders, https over Tailscale (`--phone`);
  no PWA, no app store.
- ✅ Dictation (v1.0.43+): 🎙 in the composer and on /m → `POST
  /api/transcribe` (`godgpt/stt.py`); local whisper is the default backend,
  Groq leg opt-in; live slicing survives pauses (v1.0.50–1.0.51) and
  silence hallucinations are scrubbed (v1.0.53).
- ✅ Swarm mode (v1.0.53–1.0.54): a persistent per-chat fan-out toggle —
  webview checkbox, /m pill, `--swarm` CLI — that makes delegation the
  default and reconciles worker reports. The v1.0.54 fix persists the
  choice the moment the box flips (`POST /api/swarm`,
  `godgpt/serve.py:2940`, webview `core.js:727-735`; selftest round-trips
  it) instead of letting it ride only on the next `/api/run`.
- ✅ Fork/cut at any turn (v1.0.23, closes the last deferred half of
  roadmap 6): per-turn **Fork from here** / **Cut after here** in the
  History view (`webview/history.js:233-316`, `POST /api/chat/cut`).
- ✅ Open-source prep (2026-12-17): MIT LICENSE + CONTRIBUTING, claude-cli
  ToS warning, and a README restructured around the two pillars (forgiving
  harness, swarming as default) with deep docs moved to docs/REFERENCE.md.

### v1.0.2–1.0.4 — client UX pass (evidence = probe states 8–10 + screenshots)
- ✅ Waiting line under the delegation row while workers run — silence read
  as a hang (v1.0.2); probe state 9 drives a real `task` fan-out against a
  slow mock worker and asserts the line + live per-worker `doing`.
- ✅ Compaction thrash fixed at the root (v1.0.3): the estimate now subtracts
  the system-prompt overhead it can never shrink, plus an ineffective-compact
  guard; manual `/compact` always works.
- ✅ Background a RUNNING command (v1.0.3): ⤓ on any run_command row past 8 s
  hands the live process to the Jobs strip (`/api/tool/bg`); probe state 10
  proves the whole click→adopt→job-done chain.
- ✅ Board = spatial map (v1.0.3): tidy-tree layout, bezier edges, pulsing
  active node, all-chats toggle (`/api/board?all=1`); graph is the default.
- ✅ Scroll stickiness everywhere (v1.0.3) + jump button as an activity badge
  ("↓ N new" / "↑ N needs you" + tab-title alert) — exploring the log while
  it prints no longer costs you the plot.
- ✅ MCP client (v1.0.4): dependency-free JSON-RPC over stdio; external
  servers' tools appear as `mcp_<server>__<tool>` under the same approval
  gates; Settings > MCP servers JSON editor; selftest round-trips a real
  subprocess fake server.
- ✅ Browser tool (v1.0.3): playwright-driven open/snapshot/click/type/
  screenshot for computer-operating tasks; graceful hint when not installed.
- ✅ claude-cli is opt-in (v1.0.4): `claude_enabled` defaults OFF so nothing
  ever spawns the CLI or spends subscription quota by surprise.
- ✅ Activity-bar icon + `ctrl+alt+g` (v1.0.4): one click opens the chat in
  the side bar (WebviewViewProvider reusing the panel machinery); the header
  wordmark is now a terminal glyph, not a sparkle.
- ✅ Fork a chat from turn N (v1.0.1).
- *Deferred:* auto-suggest `task(background:true)` at ≥3 workers (needs a
  prompt A/B on the matrix). (The per-turn History-view fork/cut control
  shipped in v1.0.23 — see the v1.0.7–1.0.54 section above.)

### Later (v0.3+ — bigger bets, gated on evidence)

9b. **Multi-seed bench protocol.** *(PAPER §7.2)* n=1 per cell is the loudest
   reviewer objection. `--bench-matrix --seeds 3` with median reporting;
   publish variance. Pure methodology, high credibility payoff.
10. **Model-size threshold curve.** *(PAPER §7.3)* Sweep 4B→20B on one model
    family through `--bench-sweep` and find where the harness stops being
    able to compensate — the paper *predicts* the shape of this curve;
    measuring it is the flagship result.
11. **Distributed workers.** Worker slots currently mean "another endpoint on
    this box". A worker on a peer machine (same protocol, `--serve` already
    speaks HTTP) turns the home lab into an org chart.
12. **Voice/mobile-first companion.** *(✅ shipped v1.0.31–1.0.32 — see the
    v1.0.7–1.0.54 section: the `GET /m` phone UI (`godgpt/mobile.py`) covers
    chats, steer, queue, approvals and the worker strip over https via
    Tailscale, and 🎙 dictation (`POST /api/transcribe`, `godgpt/stt.py`)
    landed v1.0.43+. Deliberately *not* a PWA — plain server-rendered HTML
    keeps the no-build-step rule.)*

## 3. What this roadmap deliberately does *not* do

- **No IDE completion** — Copilot's niche, argued in PAPER §2; latency
  physics says it stays there.
- **No content filtering / policy engine** — safety stays approval-gate +
  path jail (README §Safety).
- **No LLM judge anywhere in scoring** — deterministic predicates are the
  whole reason the numbers mean anything.
- **No cloud account, telemetry, or hosted anything** — standard-library-only
  and local-first are load-bearing for the thesis.

## 4. Cadence

Each *Now* item: branch → selftest check added in the same commit → ship in a
patch release. Each *Next* item: lands with a **new bench task** proving it —
if it can't be scored, it doesn't ship. After each *Next* milestone, re-run
`--bench-matrix` and `--bench-sweep`, refresh PAPER §5, and let the numbers
decide whether the feature earned its prompt tokens.
