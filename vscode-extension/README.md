# GodGPT2 — VS Code extension

A chat panel for the [GodGPT2](../README.md) local coding agent. It opens a webview
next to the editor, streams the agent's answer token by token, shows tool calls as
they run, pops approval cards when the agent wants to write a file or run a command,
and lets you attach images — all against your own Ollama / vLLM / LM Studio model.

The extension talks to GodGPT2's small HTTP + SSE API on `127.0.0.1` (default port
**8712**) and can start the server for you:

| Endpoint | Use |
|---|---|
| `GET /health` | server probe (the extension checks this first) |
| `GET /api/state` | root, safety, provider, base_url, model, tool_mode, vision, busy, tools |
| `POST /api/run` `{"text", "media":[{"name","mime","data"}]}` | start a run (`202` accepted; while busy or restart-pending a plain-text send parks in the **server-side inbox** → `{"inbox":n}`, drained between turns; media bodies still `409`) |
| `GET /api/events` | SSE stream: `delta`, `tool_start`, `tool_output`, `tool_end`, `plan`, `diff`, `agents`, `usage`, `board`, `reasoning`, `approval_req`, `info`, `error`, `restarting`, `done` |
| `POST /api/agent/say` `{"id", "text"}` | talk to one live agent (main or worker): the text enters its history before its next model call (`409` when that agent is finished) |
| `POST /api/approve` `{"id", "decision": "yes"\|"all"\|"no"}` | answer an approval card |
| `POST /api/stop` | interrupt the run: aborts the in-flight model call and kills a running command (`{"idle": true}` when nothing runs) |
| `GET /api/stats` | session counters + `ctx` / `num_ctx` (how full the main agent's context is) |
| `GET /api/history[?name=…]` | the live conversation as chat rows, or preview an archived one |
| `GET /api/sessions` | the live conversation + archived ones (title, messages, mtime), newest first |
| `POST /api/session/new` | archive the current conversation, start empty |
| `POST /api/session/open` `{"name"}` | archive the current conversation and resume an archived one (`409` when busy) |
| `POST /api/chat/fork` `{"from", "upto"}` | copy a chat's persisted conversation (optionally the first `upto` user turns) into a brand-new chat; the source keeps running |
| `POST /api/restart` `{"reason"}` | restart the server onto the code on disk (`200`, `409` when the new code fails to start) |
| `POST /api/queue` `{"text", "session"}` | mid-run inbox: park a message that lands between turns (visible to every window, survives restarts) |
| `POST /api/steer` `{"text", "media?"}` | interrupt the current run and start this message next |
| `POST /api/swarm` `{"session", "swarm"}` | persist the per-chat swarm (fan-out) toggle the moment the checkbox flips |
| `POST /api/transcribe` `{"audio", "name?", "mime?"}` | 🎙 dictation: base64 audio → text (local whisper by default) |
| `GET /api/agents[?session=all]` · `GET /api/agents/<id>?report=1` · `POST /api/agent/stop` | live agent tree (all chats at once) / a finished worker's full report / stop one agent |
| `POST /api/tool/bg` | hand a still-running `run_command` to the Jobs strip (background it mid-flight) |
| `GET /api/board[?all=1]` | the worker/board graph, one chat or all chats |
| `POST /api/chat/new {"role?"}` · `POST /api/chat/close {id}` · `GET /api/chats` · `POST /api/chat/cut {turn}` | parallel-chat lifecycle: open (optionally as a role persona), close, list, and cut a chat after a turn |
| `GET /api/rag` | knowledge-index status (chunks, db path) |
| `GET /api/memory` | project memory entries + the block injected into the system prompt |

CORS is `*`, so any local client can drive the agent the same way.

## Build

```
cd vscode-extension
npm install
npm run compile
```

(TypeScript 5, compiled to `out/`; there are no runtime dependencies.)

## Run it

- **Develop:** open the repo in VS Code, press `F5` (Extension Development Host),
  then run **GodGPT2: Open Chat** from the Command Palette.
- **Install for real:** package and install a VSIX:

  ```
  npm run package        # prepackage runs scripts/bundle.js first: copies the
                         # godgpt Python package into bundled/ so the vsix
                         # carries its own backend
  code --install-extension godgpt2-1.0.55.vsix
  ```

The extension needs the `godgpt` Python package importable. The packaged vsix
**bundles its own copy** (`bundled/godgpt`, refreshed by `scripts/bundle.js` on
every `npm run package`); when the extension lives at `{repoRoot}/vscode-extension`
(dev layout), it finds the repo root instead, sets `PYTHONPATH` for the child
process, and starts
`python -m godgpt --serve --host 127.0.0.1 --port 8712` itself. If you keep the Python
side elsewhere, start it yourself:

```
python -m godgpt --serve --port 8712
```

— the webview will just attach to the running server instead.

## Updates from GitHub

The extension updates itself from this repo's **GitHub Releases**. About 15 s
after activation (at most every 6 hours) it reads the latest release. If that
version is newer than the installed one, it offers **Update now**, which
downloads the attached `.vsix`, installs it and asks you to reload the window.
**GodGPT2: Check for Updates** runs the same check on demand.

This repo is public, so no sign-in is needed. If you point `godgpt2.updateRepo`
at a private fork, the check uses the GitHub account signed in to VS Code
(`repo` scope); background checks never open a sign-in prompt.

To publish a release, bump `version` in `package.json`, commit, then push a
matching tag. `.github/workflows/release-vsix.yml` builds the vsix (with the
bundled `godgpt` package) and attaches it to the release:

```
git tag v1.0.61
git push origin main v1.0.61
```

## Settings (`godgpt2.*`)

| Setting | Default | Meaning |
|---|---|---|
| `godgpt2.port` | `8712` | server port |
| `godgpt2.pythonPath` | `""` | interpreter used to start the server; empty = try `python`, then `py -3`, then the Microsoft Store build |
| `godgpt2.repoPath` | `""` | folder that contains the `godgpt` package (used as `PYTHONPATH`); empty = first workspace folder that has it, then the dev-tree layout, then the vsix's bundled copy |
| `godgpt2.extraArgs` | `""` | appended to `--serve` (space-separated), e.g. `--root C:\proj --safety auto` |
| `godgpt2.autoStart` | `true` | start the server when it's not already running |
| `godgpt2.liveWebview` | `true` | load the chat UI from the repo's `vscode-extension/webview` instead of the installed copy, so UI edits show after a restart or **Reload Chat UI** without repackaging |
| `godgpt2.checkForUpdates` | `true` | check GitHub Releases for a newer extension in the background and offer to install it |
| `godgpt2.updateRepo` | `sergioparadiso/GodGPT-2.0` | `owner/repo` whose releases carry the `.vsix` |

Commands: **GodGPT2: Open Chat** (panel; starts the server if needed; also on the
activity-bar GodGPT2 icon and `ctrl+alt+g`, which opens the chat as a side-bar view),
**GodGPT2: Open Chat in New Window**, **GodGPT2: Restart Server** (kills the child
process, respawns, reopens and reloads the panel), and **GodGPT2: Reload Chat UI**
(re-reads the webview files). Closing the tab does *not* kill the server — use
Restart, or the server dies when VS Code exits.

**Self-restart.** The extension starts the server with `GODGPT_SUPERVISED=1` and
respawns it whenever it exits with code `75`. The agent triggers that with its
`restart_server` tool (or `POST /api/restart {reason}`). The server first boots a
throwaway copy of the code on disk in a temp root and refuses the restart, with the
error, if that copy doesn't answer `/health`. Then it waits for the current turn to
end, so an unattended run pauses after its turn and saves the rest of its budget in
`.godgpt/resume.json`. After the respawn the extension reloads the panel, the
conversation comes back from `session.jsonl`, and the unattended run continues on the
new code. More than 5 restarts in 10 minutes stops the respawning. Changes to
`src/extension.ts` itself still need the vsix rebuilt and the window reloaded.

## How it behaves

- **Streaming:** assistant text appends live from `delta` events; a `done` with
  `streamed:false` fills the bubble with the final text instead.
- **Tool calls:** each `tool_start` becomes a one-line row (`⚙ name {args…}`); the
  matching `tool_end` flips it to ✔/✖ with the result in a collapsible `<details>`.
  While a `run_command` is going, its `tool_output` chunks stream live into the row
  (stdout plain, stderr red, tail-kept) and are replaced by the final result.
- **Diff cards:** every file edit streams a `diff` event rendered as a ✎ card with
  +/− stats; clicking the file name asks the host (`openDiff`) to open a native
  **git diff HEAD ⟷ working** in the editor (plain open for untracked files).
- **Per-agent chat:** each live agent in the **Agents** tab has a *say* box —
  `POST /api/agent/say` puts your message straight into that agent's history, so
  you can nudge a running worker without going through the orchestrator.
- **Approvals:** an `approval_req` event renders a card with the tool name and, for
  file edits, a **review-first unified diff** computed server-side from the
  pre-write checkpoint (`chat.js` renders it instead of raw JSON args). Diff cards
  also carry a **🔍 Review first** button that opens a read-only reviewer chat
  (`POST /api/chat/new {role}`) auditing exactly that change — verdict before you
  decide. **Allow** / **Always** / **Deny** post to `/api/approve`
  (`yes`/`all`/`no`); the card marks the choice and locks.
- **Images:** the *Image* button (or the paperclip row chips) attaches file(s) —
  read as base64 and sent in `media` with your message. The model actually sees them
  only when its config has `"vision": true`. *Clear* empties the view; the agent's
  conversation is unaffected.
- The busy dot and *Send* follow the run. A plain-text send while busy parks in the
  **server-side inbox** (`202 {"inbox":n}`) and lands between turns — visible to every
  window and surviving restarts; only media/unattended bodies get a hard `409`.
- **Composer checkboxes:** **unattended** (the agent answers its own questions and
  never waits for approvals) and **swarm** (persistent per-chat fan-out mode: the
  agent delegates to parallel workers by default). The swarm choice is saved on the
  server the moment the box flips (`POST /api/swarm`), so switching chats or
  reloading can't lose it. **🎙** dictates into the input via `POST /api/transcribe`.
- **Tabs:** Chat · Board (live worker graph, all-chats toggle) · Agents · Memory ·
  RAG · Console · Settings — seven tabs, arrow keys cycle them.
- **While a run is going** you have two choices. **Steer** (Ctrl+Enter) interrupts the
  run immediately and starts your message next (`POST /api/steer`); an unattended run
  stays unattended. **Queue** (Enter) holds the message until the run ends. Queued
  messages show in a bar above the input with **Send now** (steers when busy) and
  **Discard**. After **Stop** the queue is held, so Stop never starts a new run by itself.
- **Stop** (or Esc) lands immediately: the server aborts the model call even before
  its first token and kills a running shell command with its whole process tree. The
  button reads *Stopping…* until the run's `done`; if it has not ended after 15 s the
  chat says so and suggests **GodGPT2: Restart server**.
- **Context chip** in the header: `ctx 91k / 131k` is how much of the context window
  the conversation fills right now (the bar turns yellow at 70 %, red at 90 %, where
  compaction kicks in). The hover shows session totals — note that *prompt tokens
  processed* re-counts the whole history on every model call, so it grows into the
  millions on long jobs; that is throughput, not context size.
- **History** lists past conversations (each *New session* archives the current one
  under `.godgpt/session-*.jsonl`). Click one to reopen it: the current conversation
  is archived first, the transcript replays and the agent continues from there.

## Troubleshooting

- **Port in use / won't start** — just change `godgpt2.port`; the extension passes it
  to both `--serve --port` and the webview automatically. Or start the server yourself
  on a free port and point `godgpt2.port` at it.
- **"no Python 3.10+ found"** — set `godgpt2.pythonPath` to a real interpreter
  (the Windows `python.exe` alias that opens the Microsoft Store does not count).
- **Panel says "offline / cannot reach the server"** — the server isn't on the port
  the webview expects: align `godgpt2.port` with `--port`, and reopen the chat after
  changing it. CSP allows `http://127.0.0.1:<godgpt2.port>` and
  `http://localhost:<godgpt2.port>` only, so the webview can only reach the
  configured port.
- **Approvals never appear** — the session runs with `--safety auto`/`yolo`
  (nothing to approve), or the tool matches an `allowed_tools` rule.
- **Images ignored** — set `"vision": true` in `godgpt.json` and use a vision model;
  otherwise they arrive as stub notes (see the main README).
