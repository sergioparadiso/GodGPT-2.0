# Changelog

Notable changes per release. Earlier releases are described in the GitHub
release notes and the git history.

## 1.0.76 (2026-12-29)

### Fixed

- **Each tool row finishes when its own call finishes.** When the agent made
  several calls in one step, every row kept loading until the slowest one
  returned, and then all of them finished together. Now a quick read is ticked
  off right away, also while a long command after it is still running. Works in
  the extension, the phone app and the phone page; the app needs no update.

## 1.0.75 (2026-12-26)

### Changed

- **Long chats with many workers load faster** after a reload in the extension.
- **Remote images in a worker's text are shown as links.** Nothing is loaded from
  the web until you click. The main chat is unchanged.

### Fixed

- **You can read what a worker writes between its tool calls.** The extension
  showed it only with Gears on, the phone app showed only one line of it, and
  the phone page did not show it as messages. Now it stands between the worker's
  tool rows, live and after a reload.
- **Worker reports are no longer cut at 2,000 characters.** They are shown in
  full. In very large chats, old reports are shortened after a reload and say how
  much is missing.
- **The text of a worker that is still writing** is kept when you reload.
- **Phone app:** a chat that is slow to load is no longer downloaded over and over.
- **Numbered lists right after a bullet list keep their numbers**, and code in
  narrow tables no longer breaks in the middle of a word.

## 1.0.74 (2026-12-25)

### Fixed

- **File search understands `{a,b}` patterns.** A pattern like `*.{ts,html}` used
  to match nothing, without saying so. It now works when listing files and when
  searching inside them.
- **Two quick edits to `CLAUDE.md` or `AGENTS.md` are both noticed.** Before, the
  second one could be missed when it came within a few milliseconds.

## 1.0.73 (2026-12-25)

### Changed

- **Scrolling no longer fights the reader.** A small scroll up stops following at
  once, and opening a worker, folding a panel or new output keeps the text you
  are reading where it is. Scroll back to the end to follow again.
- **Workers are easier to track.** An open worker keeps its header in view, with
  its state, tool count and time. Clicking a worker in the strip opens its card
  in the chat, and a transcript has a "back to chat" button that returns to where
  you were.
- **Phone app: a worker opens in its own sheet** instead of growing inside the
  chat. Failed workers can be read too, and "Show in chat" has a way back.
- **One look for the extension and the phone app.** Running, done, waiting and
  failed have the same colours everywhere, answers use the full width, tool rows
  are quieter and approvals stand out. The phone chat follows the system's light
  or dark setting.

### Fixed

- **Messages between tool calls are always shown.** Text the assistant wrote
  before a tool call was missing until a reload with Claude through your
  subscription and with other models that use text-mode tools, and short texts
  could disappear in the extension with any model. Reloading while a tool runs
  no longer loses or repeats them, and raw tool blocks are hidden after a reload.
- **Tool rows no longer go missing** in the extension when a chat has an unsent
  draft.
- **A finished `task` row stays above its workers** after a reload.

## 1.0.72 (2026-12-25)

### Added

- **Chats and workers know who else is working.** A chat is told at the start of
  its turn which other chats are busy, what they are doing, which workers they
  run and which files they edited lately, and hears about it when another chat
  starts or stops. A worker gets the same list when it starts, plus its
  teammates. Nothing is sent when nobody else is working.

### Changed

- **Claude through your subscription resends less history.** A chat continues its
  Claude session after a server restart, an overloaded server or a dropped
  connection, and sends only the messages Claude has not seen. Before, the whole
  conversation was sent again.
- **Claude sessions with the same instructions can share the cached copy.** This
  helps most with several workers of the same role. It needs a Claude Code CLI
  that supports `--system-prompt-file`; older ones work as before.

### Fixed

- **A server that refuses one thinking level gets the nearest one it supports.**
  Before, a single refusal switched the thinking level off for every chat on that
  server.

## 1.0.71 (2026-12-24)

### Fixed

- **The thinking level now reaches the model.** Each model family gets the
  switch it understands:
  - **Claude (Opus and the other models through the Claude Code CLI):** the level
    is passed as `--effort`, which current CLIs follow. Before, only a token
    budget was set, and the CLI's own effort setting overrode it. *Off* uses the
    lowest effort with no thinking budget.
  - **Qwen, QwQ and GLM:** thinking is switched on or off through the chat
    template (`enable_thinking`). These models have no strength setting, so
    every level from low to max means "thinking on".
  - **DeepSeek hybrid models:** switched with the chat template's `thinking`
    flag. DeepSeek reasoner/R1 models always think.
  - **Other models:** unchanged (`reasoning_effort`).
- **Free models now follow the chat's thinking level too.** Before, they never
  received one. *Auto* still sends nothing.
- **A server that rejects one thinking setting keeps the others.** For example,
  a server that refuses the chat-template switch still gets `reasoning_effort`
  for its other models.

## 1.0.70 (2026-12-24)

### Fixed

- **Android app: sending several screenshots no longer fails with "Connection
  reset by peer".** On a slow or routed link (mobile data, Tailscale) a
  multi-picture message could stall for 15 seconds mid-upload, and the PC then
  dropped the connection. The PC now keeps an upload alive as long as data keeps
  arriving, and the app no longer reuses a connection the PC already closed.
  Update both the VS Code extension and the app.
- **Android app: a worker's card stays where the worker started.** A
  self-review card no longer sticks to the bottom while a new message streams.
- **Phone web page: tapping outside the message box closes the keyboard**, and
  copying text no longer pops the keyboard up.
- **Models that refuse a reasoning setting are retried without thinking**, also
  when their error message is worded slightly differently.

### Changed

- **Android app: readable send errors.** A dropped connection or a slow PC now
  says what happened instead of showing a raw socket error, and attachments too
  big for the PC (64 MB per message) are refused before the upload starts.

## 1.0.69 (2026-12-22)

### Fixed

- **Phone pairing works on a PC that uses Tailscale subnet routes.** When the
  PC reached its own LAN through a Tailscale subnet router ("Use Tailscale
  subnets" / `--accept-routes`), its discovery reply went out through the
  router, so the phone saw the router's address: pairing was refused, and a PC
  paired by its Tailscale IP showed "PC unreachable" in the app. The reply now
  leaves from the PC's own address on the phone's network. No phone update
  needed.

## 1.0.68 (2026-12-22)

### Added

- **Android app download.** The release now ships the Android app as
  `godgpt-phone.apk`; the README has an *Android app* section with the link and
  the install steps.
- **Windows dictation in VS Code.** The mic button can use Windows' own speech
  recognition, which stays on this PC. If the server's transcription backend
  drops out mid-take, dictation hands over and keeps going.
- **Secrets are masked.** API keys from your GodGPT config are hidden before
  tool output, reloaded sessions and chat archives reach the model or the disk.
- **Thinking level per chat.** Pick auto, off, low, medium, high or max from the
  chat (VS Code, the phone web page and the Android app). The project default
  is in Settings.

### Changed

- **Android app: the plan strip sits above the worker strip.**
- **No microphone permission on Android.** Dictate with the keyboard's own mic;
  the phone web page drops its mic button for the same reason.
- **Video attachments stop after 120 seconds of processing** and keep the frames
  and transcript they already have.
- **Windows dictation survives a background tab.** The server now waits 30
  seconds (was 10) for the next poll, so throttled tabs no longer end the take.

### Fixed

- The last words of a stopped dictation take no longer land in the next take.
- A dictation reply that arrived after its poll timed out is no longer lost.
- Windows dictation follows the language detected earlier in the take.
- Stopping Windows dictation stops the mic right away on a second click.
- A Windows dictation process that would not close is retried instead of
  left holding the mic.
- Interim speech text no longer overwrites what you type meanwhile.
- Closing the panel releases the mic; a mic prompt that never answers frees the
  button after 15 seconds.
- A broken config file no longer lets secrets through unmasked.
- One network blip no longer hides the thinking-level picker on Android.

## 1.0.67 (2026-12-21)

### Added

- **Android app: native chat.** The app no longer shows the web page. It has its
  own chat with steering, images, dictation, jobs, worker cards, settings, a
  model picker per chat and past conversations.
- **Android app: switch folders.** The drawer lists the folders open on the PC
  and recent ones. A folder that is not open gets its own GodGPT server; the
  VS Code chat stays where it is.
- **Phone pairing installs what it needs.** When pairing is on and the
  `cryptography` package is missing, the server installs it in the background
  under `~/.godgpt/pydeps`, without touching the system Python.

### Fixed

- **VS Code says why phone pairing is off** instead of showing nothing.
- **Pairing survives closing a window.** One window serves the phones for all
  folders; when it closes, another one with pairing on takes over within about
  15 seconds.

## 1.0.65 (2026-12-20)

### Fixed

- **The plan strip stays put while the agent works.** It folded at every run
  boundary, re-opened when the next queued message started, and vanished for a
  moment on every Send, jumping the whole chat each time. It now folds only once
  the chat has been idle for a moment, re-opens only when the agent posts a
  changed plan, and stays pinned when you send.
- **Phone: folders that are not open no longer look open.** The drawer splits
  **Open folders** (this server's folder and folders a GodGPT server runs in
  now) from **Recent folders** (history, marked "not open").
- **Folder servers the phone started stop themselves.** A server the phone hub
  started for a folder ran forever after the phone moved on; it now stops after
  30 minutes with no request, open page or running turn, and after 2 minutes
  once the server that started it is gone.

## 1.0.64 (2026-12-20)

### Added

- **A visible update button.** The chat's Settings tab shows the installed
  extension version with **Check for updates**; when a newer release exists it
  turns into **Update to x.y.z** (installs at once, no second prompt), then
  **Reload to use x.y.z**. The GodGPT2 side bar has an update icon in its title
  bar, and an available update stays in the status bar (click to install) until
  you take it. New command **GodGPT2: Install Update**.
- **Release notes come from CHANGELOG.md.** The release workflow titles each
  GitHub release with the commit summary and uses the matching CHANGELOG
  sections (every version since the previous tag) plus install steps as its
  notes, instead of a bare "Full Changelog" link.

## 1.0.63 (2026-12-20)

### Added

- **The browser tool uses your sign-ins.** By default `browser` now drives your
  installed Chrome or Edge in a visible window on its own GodGPT profile
  (`~/.godgpt/browser-profile`), attached over a loopback DevTools port. Sign in to
  a site there once and the agent is signed in too, across chats and restarts; each
  chat gets its own tab. New command **GodGPT2: Open Browser for Sign-in**
  (`POST /api/browser/show`), new `show` action (the agent brings its tab forward and
  asks you to sign in). The agent never fills password fields. `browser.mode`:
  `profile` (default) | `attach` | `fresh` (the old headless behaviour, also the
  fallback without Chrome/Edge). Only `pip install playwright` is needed in profile
  mode.

## 1.0.62 (2026-12-20)

### Fixed

- **Webview: the full arguments of a tool call are one click away.** The
  friendly line and the raw `name {args}` line of a tool row were cut (120
  chars), and "full text" only appeared once the call finished. Clicking either
  line now unfolds the complete arguments under the row, with a copy button,
  while the call is still running too; hovering shows them as a tooltip.
  Replayed rows fetch the uncut arguments from `GET /api/toolcall`.

### Changed

- **The extension updater reads the public mirror by default**
  (`godgpt2.updateRepo` = `sergioparadiso/GodGPT-2.0`), so no GitHub sign-in is
  needed.

## 1.0.61 (2026-12-20)

### Added

- **The VS Code extension updates itself from GitHub Releases.** About 15 s
  after activation (at most every 6 hours) it checks the latest release and,
  when it is newer, offers to download the attached `.vsix`, install it and
  reload the window. **GodGPT2: Check for Updates** runs the check on demand.
  The private repo is read with the GitHub account signed in to VS Code
  (`repo` scope); background checks never prompt for sign-in. New settings
  `godgpt2.checkForUpdates` and `godgpt2.updateRepo`.
- **Release workflow.** Pushing a `v*` tag that matches `package.json` builds the
  vsix (with the bundled `godgpt` package) in GitHub Actions and attaches it to
  the release (`.github/workflows/release-vsix.yml`).

## 1.0.60 (2026-12-20)

### Added

- **Tool calls are visible while the model writes them.** Native tool-call
  arguments stream as SSE `tool_draft` (OpenAI-compatible providers, throttled):
  the webview and `/m` show "writing edit_file… 1.2k chars" with the last lines
  typed, replaced by the real tool row at `tool_start`.
- **Background terminals in `/m`.** A Jobs strip with live output, full output
  and cancel; running `run_command`/`task` rows get a Background button. The
  webview Jobs panel gains full output and cancel. New `GET /api/jobs/output`
  and `POST /api/jobs/kill`.
- **Full text of a tool call.** Tool rows (live and replayed) have a "full text"
  button that loads every argument and the whole result from the new
  `GET /api/toolcall` (the previews cut results at 400 / 160 chars). History
  tool rows carry `id`, `mi` and `len`; `tool_end` carries `len`.

### Fixed

- **Webview: one thinking block per step.** A step that only thought before
  calling a tool left its bubble open, so every later step's reasoning piled
  into it above all the tool rows.
- **Webview: prompt processing is shown.** `prompt_progress` drives a % and bar
  on the waiting line, on every step; `/m` now shows it after the first tool too.
- **`/m`: a message sent during a chat switch no longer vanishes.** The history
  reload wiped its bubble and its `user_msg` echo was skipped as already shown.

## 1.0.59 (2026-12-18)

### Fixed

- **Phone worker strip matches its list.** The `/m` strip header no longer
  shows "N running" twice (the worker-card count and the batch payload were
  joined in one line). It now reads e.g. `3 running · 17 workers in 3 batches ·
  ⚡ B2 1/4, B3 0/4 · 2 queued`. Hub ids restart at #1 in every task batch, so
  rows from different batches carry a batch tag (`B2 #1 builder`), and queued
  workers of later waves are counted in the header. A failing `/api/agents`
  poll is logged instead of silently swallowed.

## 1.0.58 (2026-12-18)

### Added

- **Swarm progress you can watch.** Both clients show live batch progress and
  a scoreboard line. Each worker now has a wall-clock timeout
  (`worker_timeout`, default 1800 s; managers are exempt), and a continuation
  never escalates again. Adds the `/swarm` command and the config keys
  `swarm`, `worker_timeout`, `swarm_max_total_workers` and `mcp_timeout`.
- **MCP status panel.** Both clients get a status panel with a Restart
  button, backed by `/api/mcp` and the `/mcp` command. Errors carry the
  server's stderr tail with env secrets redacted. Image, resource and
  structured content are supported. Saving the config refreshes the registry
  live, and server instances are cached by a hash of their settings.
- **UI.** MCP tool rows are friendlier and carry a server badge. The phone
  page gets a Gears toggle, a Swarm pill, and tool output routed by tool name
  and agent.

### Fixed

- **Cut worker reports keep their conclusions.** A report over the room was
  cut to its first N chars, so a summary written last was lost and the
  orchestrator re-read the code to recover it. `_cut_report` now keeps the
  head plus the last summary section, in both the batch result and the next
  wave's prompt. Workers are told to open their report with `SUMMARY:`. The
  full text is still saved under `.godgpt/reports/`.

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
