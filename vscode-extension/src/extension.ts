import * as vscode from 'vscode';
import { spawn, spawnSync, execFile, ChildProcess } from 'child_process';
import { promisify } from 'util';
import * as crypto from 'crypto';
import * as fs from 'fs';
import * as http from 'http';
import * as os from 'os';
import * as path from 'path';
import { checkForUpdates, onUpdateStatus, lastUpdateStatus, UpdateStatus } from './updater';
import { registerPairing } from './pairing';

/** Last-resort interpreter: the Microsoft Store build, if installed.
 *  Override with the godgpt2.pythonPath setting. */
const STORE_PYTHON = path.join(
  process.env.LOCALAPPDATA ?? '', 'Microsoft\\WindowsApps',
  'PythonSoftwareFoundation.Python.3.12_qbz5n2kfra8p0', 'python.exe');

interface Settings {
  port: number;
  pythonPath: string;
  repoPath: string;
  extraArgs: string;
  autoStart: boolean;
  liveWebview: boolean;
  phonePairing: boolean;
}

/** Exit code the server uses to ask for a respawn (godgpt/restart.py). */
const RESTART_EXIT = 75;

let panel: vscode.WebviewPanel | undefined;
let panelPort = 0;
let sidebarView: vscode.WebviewView | undefined;  // the activity-bar chat view, once resolved
let serverProc: ChildProcess | undefined;
let startedPort = 0;   // port our own serverProc was started on (0 = none)
let startedPython: { exe: string; pre: string[] } | undefined; // interpreter our serverProc uses
let chosenPort = 0;    // port this window's panels talk to (ours or a matching server's)
let stderrTail = '';
let extCtx: vscode.ExtensionContext | undefined;
let deactivated = false; // deactivate() ran: never spawn a server again (zombie guard)
const respawns: number[] = []; // timestamps of automatic respawns (crash-loop guard)

function settings(): Settings {
  const c = vscode.workspace.getConfiguration('godgpt2');
  return {
    port: c.get<number>('port', 8712),
    pythonPath: (c.get<string>('pythonPath', '') || '').trim(),
    repoPath: (c.get<string>('repoPath', '') || '').trim(),
    extraArgs: (c.get<string>('extraArgs', '') || '').trim(),
    autoStart: c.get<boolean>('autoStart', true),
    liveWebview: c.get<boolean>('liveWebview', true),
    phonePairing: c.get<boolean>('phonePairing', false)
  };
}

/** Where the chat UI files come from: the repo's vscode-extension/webview when
 *  live mode is on and it exists (so the agent's UI edits show up on a panel
 *  reload, no repackaging), else the installed extension's own copy. */
function webviewRoot(extUri: vscode.Uri): vscode.Uri {
  const s = settings();
  if (s.liveWebview) {
    const dir = path.join(resolveRepo(s), 'vscode-extension', 'webview');
    if (fs.existsSync(path.join(dir, 'core.js'))) {
      return vscode.Uri.file(dir);
    }
  }
  return vscode.Uri.joinPath(extUri, 'webview');
}

/** Every root a webview could ever load UI files from. localResourceRoots is
 *  frozen at panel creation while webviewRoot() re-evaluates on every reload
 *  (live mode / repoPath can change in between) — allowing BOTH candidate
 *  roots means a reload can never point at a blocked root and blank the panel. */
function allWebviewRoots(extUri: vscode.Uri): vscode.Uri[] {
  const s = settings();
  const repoDir = path.join(resolveRepo(s), 'vscode-extension', 'webview');
  const roots = [vscode.Uri.joinPath(extUri, 'webview'), vscode.Uri.file(repoDir)];
  const live = webviewRoot(extUri);
  if (!roots.some(r => r.fsPath === live.fsPath)) {
    roots.push(live);
  }
  return roots;
}

/** Machine default for where the godgpt package lives; set the
 *  GODGPT_REPO env var or the godgpt2.repoPath setting. The vsix
 *  carries its own bundled copy, so this is only a dev-tree hint. */
const REPO_HINT = process.env.GODGPT_REPO ?? '';

const hasPkg = (dir: string) =>
  !!dir && fs.existsSync(path.join(dir, 'godgpt', '__main__.py'));

/**
 * Where the `godgpt` package lives — what PYTHONPATH must point at.
 * Once packaged, the extension runs from ~/.vscode/extensions, so climbing
 * up from __dirname only helps in the dev tree. Order: godgpt2.repoPath →
 * a workspace folder containing the package → dev layout (extension.js at
 * {repo}/vscode-extension/out/src → up 3, or up 2 at the repo root) →
 * REPO_HINT; the last fallback is the first workspace folder.
 */
function resolveRepo(s: Settings): string {
  const ws = (vscode.workspace.workspaceFolders ?? []).map(f => f.uri.fsPath);
  const dev = [
    path.resolve(__dirname, '..', '..', '..'),
    path.resolve(__dirname, '..', '..')
  ];
  // The vsix ships its own copy of the godgpt package (scripts/bundle.js):
  // on a machine without a checkout this is what makes the server startable.
  const bundled = path.resolve(__dirname, '..', '..', 'bundled');
  for (const c of [s.repoPath, ...ws, ...dev, REPO_HINT, bundled]) {
    if (hasPkg(c)) {
      return c;
    }
  }
  return ws[0] || dev[0];
}

function health(port: number): Promise<boolean> {
  return new Promise(resolve => {
    const req = http.get(
      { host: '127.0.0.1', port, path: '/health', timeout: 400 },
      res => {
        const ok = res.statusCode === 200;
        res.resume();
        resolve(ok);
      }
    );
    req.on('timeout', () => {
      req.destroy();
      resolve(false);
    });
    req.on('error', () => resolve(false));
  });
}

const sleep = (ms: number) => new Promise<void>(r => setTimeout(r, ms));

/** Compare two paths as project roots (Windows is case-insensitive, slashes vary). */
function normRoot(p: string): string {
  let n = path.normalize(p || '');
  if (process.platform === 'win32') {
    n = n.toLowerCase();
  }
  return n.replace(/[\\/]+$/, '');
}

/** The project this window jails the agent to. */
function projectRoot(): string {
  return vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || '';
}

/** One port, one server, one jailed root: a window must only attach to a
 *  server whose root IS this project — attaching to another project's server
 *  (the old behavior) silently gated every tool call to the wrong folder.
 *  Returns the port of a healthy server for `root`, scanning base..base+7. */
async function findServer(s: Settings, root: string): Promise<number> {
  for (let port = s.port; port < s.port + 8; port++) {
    if (!(await health(port))) {
      continue;
    }
    const st = await requestJson(port, 'GET', '/api/state');
    if (st && typeof st.root === 'string' && normRoot(st.root) === normRoot(root)) {
      return port;
    }
  }
  return 0;
}

/** First port in the scan window that no server answers on. `skip` forces the
 *  scan past the first N candidates (a retry after losing a bind race). */
async function freePort(s: Settings, skip = 0): Promise<number> {
  for (let port = s.port + skip; port < s.port + 8; port++) {
    if (!(await health(port))) {
      return port;
    }
  }
  return 0;
}

/** Runs `exe [pre...] -c "import sys; ..."` and checks for a 3.10+ exit code 0. */
function pythonOk(exe: string, pre: string[]): boolean {
  try {
    const r = spawnSync(
      exe,
      [...pre, '-c', 'import sys;sys.exit(0 if sys.version_info>=(3,10) else 1)'],
      { timeout: 8000, windowsHide: true }
    );
    return r.status === 0;
  } catch {
    return false;
  }
}

function resolvePython(s: Settings): { exe: string; pre: string[] } | undefined {
  const candidates: Array<{ exe: string; pre: string[] }> = [];
  if (s.pythonPath) {
    candidates.push({ exe: s.pythonPath, pre: [] });
  }
  candidates.push(
    { exe: 'python', pre: [] },
    { exe: 'py', pre: ['-3'] },
    { exe: STORE_PYTHON, pre: [] }
  );
  for (const c of candidates) {
    if (pythonOk(c.exe, c.pre)) {
      return c;
    }
  }
  return undefined;
}

function startServer(s: Settings, repo: string, py: { exe: string; pre: string[] },
                     port: number, root: string): void {
  stderrTail = '';
  const extra = s.extraArgs ? s.extraArgs.split(/\s+/) : [];
  const args = [
    ...py.pre,
    '-m', 'godgpt',
    '--serve',
    // The main listener is ALWAYS loopback-only. With phone pairing (opt-in,
    // protocol v1.1) the server itself opens a separate TLS LAN listener
    // (phone_pair_port, default 8723) - the main port is never LAN-reachable.
    '--host', '127.0.0.1',
    ...(s.phonePairing ? ['--pairing'] : []),
    '--port', String(port),
    // Jail to THIS window's project explicitly: cwd alone used to decide the
    // root, which silently pointed the agent at the wrong folder.
    ...(root ? ['--root', root] : []),
    ...extra
  ];
  // cwd = repo so ./godgpt.json (the config file) resolves no matter which
  // project opened the chat; --root above is what the tools are jailed to.
  const proc = spawn(py.exe, args, {
    cwd: repo,
    env: { ...process.env, PYTHONPATH: repo, GODGPT_SUPERVISED: '1' },
    windowsHide: true,
    shell: false
  });
  serverProc = proc;
  startedPort = port;
  startedPython = py;
  proc.stderr?.setEncoding('utf8');
  proc.stderr?.on('data', d => {
    stderrTail = (stderrTail + d).slice(-4000);
  });
  proc.stdout?.resume(); // drain: a full pipe buffer would stall the child
  proc.on('error', e => {
    stderrTail += `\nspawn failed: ${e.message}`;
  });
  proc.on('exit', (code, signal) => {
    if (serverProc !== proc) {
      return; // stopServer() already let go of it (Restart command, deactivate)
    }
    serverProc = undefined;
    if (code === RESTART_EXIT) {
      void respawn();
      return;
    }
    if (deactivated) {
      return; // window closing: nobody to tell
    }
    // Any other exit is a crash (stopServer() lets go of serverProc first, so
    // deliberate stops never get here): say so instead of leaving the webview
    // on 'reconnecting…' forever.
    const why = code !== null ? `exit code ${code}` : `signal ${signal || '?'}`;
    const detail = stderrTail.trim() ? `\n${stderrTail.trim().slice(-500)}` : '';
    void vscode.window.showErrorMessage(
      `GodGPT2: the server stopped unexpectedly (${why}).${detail}`, 'Restart Server'
    ).then(pick => {
      if (pick && extCtx) {
        void restartServer(extCtx);
      }
    });
  });
}

/** The server asked to be restarted onto the code on disk: start it again and
 *  reload the chat panel, so both the backend and the UI changes are live. */
async function respawn(): Promise<void> {
  const now = Date.now();
  while (respawns.length && now - respawns[0] > 10 * 60_000) {
    respawns.shift();
  }
  if (respawns.length >= 5) {
    vscode.window.showErrorMessage(
      'GodGPT2: the server asked to restart 5 times in 10 minutes — not respawning again. ' +
      'Run "GodGPT2: Restart Server" when ready.'
    );
    return;
  }
  respawns.push(now);
  const s = settings();
  const root = projectRoot();
  const py = resolvePython(s);
  if (!py) {
    vscode.window.showErrorMessage('GodGPT2: restart failed — no Python 3.10+ found.');
    return;
  }
  // Our server died; a different window's server for THIS project may already
  // be back — attach to it instead of starting a second one.
  const other = await findServer(s, root);
  if (deactivated) {
    return; // window closed mid-respawn: spawning now would orphan the python
  }
  if (other && other !== startedPort) {
    chosenPort = other;
    panelPort = other;
    reloadPanel();
    return;
  }
  for (let i = 0; i < 20 && (await health(startedPort || s.port)); i++) {
    if (deactivated) {
      return;
    }
    await sleep(250); // the old socket may linger a moment
  }
  if (deactivated) {
    return;
  }
  if (serverProc || (await health(startedPort || s.port))) {
    // something else (openChat, a second window) started a server already
    if (deactivated) {
      return;
    }
    panelPort = chosenPort || startedPort || s.port;
    reloadPanel();
    return;
  }
  const port = await freePort(s);
  if (deactivated) {
    return;
  }
  if (!port) {
    // same actionable message as openChat: falling back to the occupied
    // s.port would guarantee a bind failure and the vague error below
    vscode.window.showErrorMessage(
      `GodGPT2: ports ${s.port}-${s.port + 7} are all busy with servers for other ` +
      `projects. Change godgpt2.port for this project (workspace setting).`
    );
    return;
  }
  vscode.window.setStatusBarMessage('GodGPT2: restarting server on the new code…', 8000);
  startServer(s, resolveRepo(s), py, port, root);
  chosenPort = port;
  if (await waitHealthy(port)) {
    // The port setting may have changed since the panel was built; reloadPanel
    // must re-point the main panel at the port the server is actually on.
    panelPort = port;
    reloadPanel();
    return;
  }
  stopServer();
  const detail = stderrTail.trim() ? `\n${stderrTail.trim().slice(-500)}` : '';
  const pick = await vscode.window.showErrorMessage(
    `GodGPT2: the restarted server did not come up.${detail}`, 'Restart Server'
  );
  if (pick && extCtx) {
    await restartServer(extCtx);
  }
}

/** Re-render the panel: fresh main.js/style.css (cache-busted) + history replay. */
function reloadPanel(): void {
  const port = chosenPort || panelPort || settings().port;
  if (panel && extCtx) {
    panelPort = port;
    panel.webview.html = webviewHtml(panel.webview, extCtx.extensionUri, port);
  }
  if (sidebarView && extCtx) {
    // same re-render for the activity-bar view (its port comes from chosenPort)
    sidebarView.webview.html = webviewHtml(sidebarView.webview, extCtx.extensionUri, port);
  }
  if (extCtx) {
    for (const [cid, wp] of chatPanels) {
      wp.webview.html = webviewHtml(wp.webview, extCtx.extensionUri, port, cid);
    }
  }
}

const chatPanels = new Map<string, vscode.WebviewPanel>();

function requestJson(port: number, method: string, p: string, body?: object): Promise<any> {
  return new Promise(resolve => {
    const data = body ? JSON.stringify(body) : undefined;
    const req = http.request(
      {
        host: '127.0.0.1',
        port,
        path: p,
        method,
        timeout: 5000,
        headers: data
          ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(data) }
          : {}
      },
      res => {
        let b = '';
        res.on('data', d => (b += d));
        res.on('end', () => {
          try {
            resolve(JSON.parse(b));
          } catch {
            resolve(undefined);
          }
        });
      }
    );
    req.on('error', () => resolve(undefined));
    req.on('timeout', () => {
      req.destroy();
      resolve(undefined);
    });
    if (data) {
      req.write(data);
    }
    req.end();
  });
}

/** One chat in its own editor tab, moved to a floating window when VS Code can. */
async function openChatWindow(context: vscode.ExtensionContext): Promise<void> {
  const s = settings();
  const port0 = chosenPort || (await findServer(s, projectRoot())) || s.port;
  chosenPort = port0;
  if (!(await health(port0))) {
    await openChat(context);   // may start a server on another port
  }
  const port = chosenPort || port0;
  const r = await requestJson(port, 'GET', '/api/chats');
  const rows: any[] = (r && r.chats) || [];
  const items: { label: string; description: string; id: string }[] = rows.map(c => ({
    label: String(c.title || c.id),
    description: `${c.id}${c.busy ? ' - busy' : ''} - ${c.messages} msgs`,
    id: String(c.id)
  }));
  items.push({ label: '$(add) New chat in a new window', description: '', id: '__new__' });
  const pick = await vscode.window.showQuickPick(items, {
    placeHolder: 'Open which chat in its own window?'
  });
  if (!pick) {
    return;
  }
  let id = pick.id;
  let title = pick.label;
  if (id === '__new__') {
    const made = await requestJson(port, 'POST', '/api/chat/new', {});
    if (!made || !made.ok || !made.id) {
      vscode.window.showErrorMessage(
        'GodGPT2: could not create a chat' +
          (made && made.error ? ': ' + made.error : ' (is the server up to date?)')
      );
      return;
    }
    id = String(made.id);
    title = 'new chat';
  }
  await openChatPanel(context, id, title);
}

/** Create (or reveal) a chat panel for one chat and float it into its own
 *  window. Also reachable from the webview's ⧉ chip button, so the quick-pick
 *  and the button share one path. */
async function openChatPanel(
  context: vscode.ExtensionContext,
  id: string,
  title: string
): Promise<void> {
  if (!/^[a-z0-9][a-z0-9-]{0,31}$/.test(id)) {
    return;
  }
  const already = chatPanels.get(id);
  if (already) {
    already.reveal();
    return;
  }
  const s = settings();
  const wp = vscode.window.createWebviewPanel(
    'godgpt2.chatwin',
    'GodGPT2 - ' + title.slice(0, 24),
    vscode.ViewColumn.Active,
    {
      enableScripts: true,
      retainContextWhenHidden: true,
      localResourceRoots: allWebviewRoots(context.extensionUri)
    }
  );
  chatPanels.set(id, wp);
  wp.webview.html = webviewHtml(wp.webview, context.extensionUri, chosenPort || s.port, id);
  const msgSub = wp.webview.onDidReceiveMessage(msg => {
    void handleWebviewMessage(msg);
  });
  wp.onDidDispose(() => {
    msgSub.dispose(); // per-panel subscription dies with the panel, not the extension
    if (chatPanels.get(id) === wp) {
      chatPanels.delete(id);
    }
  });
  try {
    await wp.reveal(undefined, false); // make THIS panel the active tab before moving it
  } catch {
    /* older VS Code: reveal is best-effort */
  }
  try {
    await vscode.commands.executeCommand('workbench.action.moveEditorToNewWindow');
  } catch {
    /* older VS Code: it simply stays an editor tab */
  }
}

function stopServer(): void {
  const p = serverProc;
  serverProc = undefined;
  if (p) {
    // p.kill() only hits the DIRECT child: when the launcher was 'py -3',
    // the real python.exe grandchild keeps serving the port forever after
    // the window closes. Kill the whole tree (the server does the same for
    // its own children via _kill_tree) FIRST, while the root PID is still
    // alive for taskkill /T to walk from, and synchronously, so deactivate()
    // finishes it before the extension host exits. p.kill() is the fallback.
    if (process.platform === 'win32' && p.pid !== undefined) {
      try {
        spawnSync('taskkill', ['/T', '/F', '/PID', String(p.pid)],
          { windowsHide: true, timeout: 5000 });
      } catch {
        /* best effort */
      }
    }
    try {
      p.kill();
    } catch {
      /* already gone */
    }
    if (process.platform !== 'win32') {
      try {
        if (p.pid !== undefined) {
          process.kill(-p.pid, 'SIGTERM');   // process group, if startServer made one
        }
      } catch {
        /* not a group leader */
      }
    }
  }
}

async function waitHealthy(port: number, tries = 40, everyMs = 500): Promise<boolean> {
  for (let i = 0; i < tries; i++) {
    if (await health(port)) {
      return true;
    }
    await sleep(everyMs);
  }
  return false;
}

function webviewHtml(webview: vscode.Webview, extUri: vscode.Uri, port: number, chat = 'main'): string {
  const csp = webview.cspSource;
  const root = webviewRoot(extUri);
  // ?v= busts the webview resource cache so a reload really picks up edits
  const v = `?v=${Date.now()}`;
  const res = (f: string) =>
    webview.asWebviewUri(vscode.Uri.joinPath(root, f)).toString() + v;
  const mdUri = res('md.js');
  // Load order matters: core.js first, boot.js last (feature files only attach
  // listeners / define functions; boot.js calls them). See webview/*.js.
  const scripts = ['core.js', 'settings.js', 'media.js', 'chat.js', 'agents.js',
    'strip.js', 'board.js', 'ragtab.js', 'memorytab.js', 'plan.js', 'diff.js',
    'history.js', 'send.js', 'voice.js', 'shortcuts.js', 'boot.js'].map(res);
  const styleUri = res('style.css');
  // The port reaches the script via a body attribute: CSP forbids inline scripts.
  return `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data: https: http://127.0.0.1:${port} http://localhost:${port}; style-src 'unsafe-inline' ${csp}; script-src ${csp}; connect-src http://127.0.0.1:${port} http://localhost:${port}; font-src ${csp};">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<link rel="stylesheet" href="${styleUri}">
<title>GodGPT2</title>
</head>
<body data-port="${port}" data-chat="${chat}" data-extver="${String(extCtx?.extension.packageJSON.version || '')}">
<div id="app"></div>
<script src="${mdUri}"></script>
${scripts.map((s) => `<script src="${s}"></script>`).join('\n')}
</body>
</html>`;
}

/** Root the webview's repo-relative paths resolve against — the same directory
 *  the server runs in (startServer's cwd): first workspace folder, else repo. */
function workRoot(): string {
  return vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || resolveRepo(settings());
}

/** Messages from the chat webview (plain JS posts {type:'openDiff', path}
 *  or {type:'openChatWindow', chat}). */
/** Every open chat webview: the update button in each Settings tab shows the
 *  updater's status (checking / up to date / available / installed). */
function postUpdateStatus(st: UpdateStatus | undefined): void {
  if (!st) {
    return;
  }
  const m = { type: 'updateStatus', ...st };
  void panel?.webview.postMessage(m);
  void sidebarView?.webview.postMessage(m);
  for (const wp of chatPanels.values()) {
    void wp.webview.postMessage(m);
  }
}

async function handleWebviewMessage(msg: any): Promise<void> {
  if (msg && msg.type === 'checkForUpdates') {
    if (extCtx) {
      await checkForUpdates(extCtx, true, msg.install === true);
    }
    return;
  }
  if (msg && msg.type === 'reloadWindow') {
    await vscode.commands.executeCommand('workbench.action.reloadWindow');
    return;
  }
  if (msg && msg.type === 'updateHello') {
    postUpdateStatus(lastUpdateStatus());   // a (re)loaded webview asks for the current state
    return;
  }
  if (msg && msg.type === 'openChatWindow' && typeof msg.chat === 'string') {
    if (extCtx) {
      await openChatPanel(extCtx, msg.chat, msg.chat);
    }
    return;
  }
  if (!msg || msg.type !== 'openDiff' || typeof msg.path !== 'string') {
    return; // unknown or malformed: ignore silently
  }
  const root = workRoot();
  const abs = path.resolve(root, msg.path);
  let normRoot = path.normalize(root);
  let normAbs = path.normalize(abs);
  if (process.platform === 'win32') {
    normRoot = normRoot.toLowerCase();
    normAbs = normAbs.toLowerCase();
  }
  if (normAbs !== normRoot && !normAbs.startsWith(normRoot + path.sep)) {
    return; // traversal attempt: outside the workspace
  }
  const rel = path.relative(path.normalize(root), path.normalize(abs));
  const relPosix = rel.split(path.sep).join('/');
  const base = path.basename(abs);
  let head: string | undefined;
  try {
    // async execFile: a hanging git (credential prompt, network share) must
    // not freeze the extension host, and big blobs need a bigger buffer than
    // the 1MB default (spawnSync returned status=null and degraded silently).
    const execFileP = promisify(execFile);
    const r = await execFileP(
      'git',
      ['show', `HEAD:${relPosix}`],
      { cwd: root, encoding: 'utf8', timeout: 5000, maxBuffer: 32 * 1024 * 1024 }
    );
    head = r.stdout;
  } catch {
    head = undefined; // no git on PATH, timeout, or not in HEAD: fall back below
  }
  if (head === undefined) {
    await vscode.window.showTextDocument(vscode.Uri.file(abs));
    return;
  }
  // unique per FULL path: two same-named files in different folders must not
  // clobber each other's HEAD snapshot (basename-only names collided)
  const tmp = path.join(os.tmpdir(),
    `godgpt2-${crypto.createHash('md5').update(abs).digest('hex').slice(0, 10)}-${base}.HEAD`);
  try {
    fs.writeFileSync(tmp, head);
  } catch (e: any) {
    vscode.window.showErrorMessage(`GodGPT2: cannot write ${tmp}: ${e?.message ?? e}`);
    return;
  }
  await vscode.commands.executeCommand(
    'vscode.diff',
    vscode.Uri.file(tmp),
    vscode.Uri.file(abs),
    `${base} (HEAD ⟷ working)`
  );
}

function ensurePanel(context: vscode.ExtensionContext, port: number): vscode.WebviewPanel {
  if (panel && panelPort === port) {
    panel.reveal();
    return panel;
  }
  panel?.dispose();
  panel = vscode.window.createWebviewPanel(
    'godgpt2.chat',
    'GodGPT2',
    vscode.ViewColumn.Beside,
    {
      enableScripts: true,
      retainContextWhenHidden: true,
      localResourceRoots: allWebviewRoots(context.extensionUri)
    }
  );
  panelPort = port;
  panel.webview.html = webviewHtml(panel.webview, context.extensionUri, port);
  const msgSub = panel.webview.onDidReceiveMessage(msg => {
    void handleWebviewMessage(msg);
  });
  // Closing the tab must NOT kill the server; godgpt2.restart and deactivate do.
  const self = panel;
  panel.onDidDispose(() => {
    msgSub.dispose(); // per-panel subscription dies with the panel, not the extension
    if (panel === self) {
      panel = undefined;
    }
  });
  return panel;
}

/** Resolve the port this window should talk to: attach to a healthy server
 *  jailed to THIS project, or (auto-)start one. Used by BOTH openChat and the
 *  sidebar ChatViewProvider so the port logic lives in exactly one place.
 *  onPort fires as soon as a port is decided (before the server is fully
 *  healthy) so callers can show their UI while the server boots — this is
 *  where openChat used to call ensurePanel. Returns the final port, or 0 if
 *  resolution aborted (the actionable error was already shown to the user). */
async function resolvePort(
  context: vscode.ExtensionContext,
  onPort?: (port: number) => void
): Promise<number> {
  const s = settings();
  const root = projectRoot();

  // One port, one server, one jailed root: only attach to a server that is
  // THIS project's. Attaching to another project's server used to open a chat
  // that looked fine but gated every tool call to the other folder.
  const match = await findServer(s, root);
  if (match) {
    chosenPort = match;
    onPort?.(match);
    return match;
  }
  // Something answers on the port but belongs to another project — say so
  // once, then this window starts its own server on a free port.
  if (await health(s.port)) {
    const st = await requestJson(s.port, 'GET', '/api/state');
    vscode.window.setStatusBarMessage(
      'GodGPT2: port ' + s.port + ' serves another project (' +
      String((st && st.root) || '?') + ') — this window uses its own server', 8000);
  }

  if (!s.autoStart) {
    const pick = await vscode.window.showWarningMessage(
      `GodGPT2: no server for this project yet and auto-start is off. ` +
      `Start it manually: python -m godgpt --serve --root "${root}"`,
      'Start anyway'
    );
    if (pick !== 'Start anyway') {
      return 0;
    }
  }

  let resolved = 0;
  await vscode.window.withProgress(
    {
      location: vscode.ProgressLocation.Notification,
      title: 'GodGPT2: starting local server…',
      cancellable: false
    },
    async () => {
      const py = resolvePython(s);
      if (!py) {
        vscode.window.showErrorMessage(
          'GodGPT2: no Python 3.10+ found (tried "python", "py -3" and the Store build). ' +
          'Set the godgpt2.pythonPath setting.'
        );
        return;
      }
      const repo = resolveRepo(s);
      if (!hasPkg(repo)) {
        // On a machine without the repo this used to spawn a server that died
        // with an opaque import error; now it says exactly what to set.
        vscode.window.showErrorMessage(
          'GodGPT2: the godgpt package was not found (looked in godgpt2.repoPath, the ' +
          'workspace and the dev layout). On another PC, install the extension AND set ' +
          'godgpt2.repoPath to the folder that contains the godgpt package.'
        );
        return;
      }
      const port = await freePort(s);
      if (!port) {
        vscode.window.showErrorMessage(
          `GodGPT2: ports ${s.port}-${s.port + 7} are all busy with servers for other ` +
          `projects. Change godgpt2.port for this project (workspace setting).`
        );
        return;
      }
      stopServer();
      startServer(s, repo, py, port, root);
      chosenPort = port;
      resolved = port;
      onPort?.(port);
      if (!(await waitHealthy(port))) {
        // bind race: two windows picked the same port within a couple of
        // seconds; the loser never becomes healthy (or exits outright)
      } else {
        // Healthy — but is it OURS? Windows lets two processes bind the same
        // port (SO_REUSEADDR semantics), so another window's still-booting
        // server may be answering here. Wrong root = we lost the race.
        const st = await requestJson(port, 'GET', '/api/state');
        if (st && typeof st.root === 'string' && normRoot(st.root) === normRoot(root)) {
          return;   // ours: done
        }
      }
      const died = serverProc === undefined;
      // Lost a bind race? If a server for THIS project exists somewhere in
      // the window (the other window was still booting when we scanned),
      // attach to it; otherwise retry once on the next free port.
      const won = await findServer(s, root);
      if (won) {
        stopServer();
        chosenPort = won;
        resolved = won;
        onPort?.(won);
        return;
      }
      const port2 = await freePort(s, 1);
      if (port2 && port2 !== port) {
        stopServer();
        startServer(s, repo, py, port2, root);
        chosenPort = port2;
        resolved = port2;
        onPort?.(port2);
        if (await waitHealthy(port2)) {
          return;
        }
      }
      const detail = stderrTail.trim() ? `\n${stderrTail.trim().slice(-500)}` : '';
      vscode.window.showErrorMessage(
        `GodGPT2: server did not come up on port ${port}${died ? ' (it exited)' : ''}.` +
        ` Try another godgpt2.port, or run "python -m godgpt --serve" from ${repo} ` +
        `with --root "${root}" to see the error.${detail}`
      );
    }
  );
  return resolved;
}

async function openChat(context: vscode.ExtensionContext): Promise<void> {
  // ensurePanel at the exact moment a port is decided — same sequence as
  // before the resolvePort extraction; all logic lives in resolvePort now.
  await resolvePort(context, p => ensurePanel(context, p));
}

async function restartServer(context: vscode.ExtensionContext): Promise<void> {
  stopServer();
  const wait = startedPort || chosenPort || settings().port;
  for (let i = 0; i < 20 && (await health(wait)); i++) {
    await sleep(250); // give the old socket a moment to close
  }
  startedPort = 0;
  chosenPort = 0;   // re-decide: match another window's server or start a fresh one
  await openChat(context);
  reloadPanel(); // pick up UI edits too, not just the backend
}

/** The activity-bar view: one click opens the chat in the side bar. Port
 *  resolution is shared with openChat via resolvePort; the webview reuses the
 *  exact same HTML (main.js reads data-port/data-chat) and message handler. */
class ChatViewProvider implements vscode.WebviewViewProvider {
  private resolving = false;

  resolveWebviewView(webviewView: vscode.WebviewView): void {
    sidebarView = webviewView;
    webviewView.webview.options = {
      enableScripts: true,
      localResourceRoots: allWebviewRoots(extCtx!.extensionUri)
    };
    const msgSub = webviewView.webview.onDidReceiveMessage(msg => {
      void handleWebviewMessage(msg);
    });
    webviewView.onDidDispose(() => {
      msgSub.dispose(); // per-view subscription dies with the view, not the extension
      if (sidebarView === webviewView) {
        sidebarView = undefined;
      }
    });
    const s = settings();
    const known = chosenPort || panelPort;
    if (known) {
      // a server was already resolved for this window — render immediately
      webviewView.webview.html = webviewHtml(webviewView.webview, extCtx!.extensionUri, known);
      return;
    }
    if (this.resolving) {
      return; // VS Code may re-resolve while the first attempt is still running
    }
    this.resolving = true;
    // Fast path first: if a server for this project is already up, skip the
    // progress UI entirely (a sidebar click should feel instant).
    void findServer(s, projectRoot()).then(port => {
      if (port) {
        chosenPort = port;
        if (sidebarView === webviewView) {
          webviewView.webview.html = webviewHtml(webviewView.webview, extCtx!.extensionUri, port);
        }
        this.resolving = false;
        return;
      }
      return resolvePort(extCtx!, p => {
        if (sidebarView === webviewView) {
          webviewView.webview.html = webviewHtml(webviewView.webview, extCtx!.extensionUri, p);
        }
      }).then(() => {
        this.resolving = false;
      });
    }).catch(() => {
      this.resolving = false;
    });
  }
}

/** GodGPT2: Open Browser for Sign-in — the visible Chrome/Edge window on the
 *  GodGPT profile. Sites signed in to there are signed in for the agent's
 *  browser tool (a webview cannot do this: login pages refuse to be framed). */
async function openBrowserForSignIn(): Promise<void> {
  const url = await vscode.window.showInputBox({
    title: 'GodGPT2: Open Browser for Sign-in',
    prompt:
      'Site to sign in to (empty = new tab). The agent\'s browser tool uses the sign-ins you make in this window.',
    placeHolder: 'https://github.com/login',
    ignoreFocusOut: true
  });
  if (url === undefined) {
    return;
  }
  const port = chosenPort || panelPort || settings().port;
  const r = await requestJson(port, 'POST', '/api/browser/show', { url: url.trim() });
  if (!r) {
    void vscode.window.showErrorMessage('GodGPT2: the server is not running - open the chat first.');
  } else if (r.ok) {
    void vscode.window.showInformationMessage(`GodGPT2: ${r.note}`);
  } else {
    void vscode.window.showErrorMessage(`GodGPT2: ${r.error || 'could not open the browser'}`);
  }
}

export function activate(context: vscode.ExtensionContext): void {
  extCtx = context;
  const chatViewProvider = new ChatViewProvider();
  context.subscriptions.push(
    vscode.commands.registerCommand('godgpt2.open', () => openChat(context)),
    vscode.commands.registerCommand('godgpt2.restart', () => restartServer(context)),
    vscode.commands.registerCommand('godgpt2.openChatWindow', () => openChatWindow(context)),
    vscode.commands.registerCommand('godgpt2.reloadUi', () => {
      if (panel || sidebarView) {
        reloadPanel();
      } else {
        void openChat(context);
      }
    }),
    vscode.commands.registerCommand('godgpt2.checkForUpdates', () => checkForUpdates(context, true)),
    vscode.commands.registerCommand('godgpt2.installUpdate', () => checkForUpdates(context, true, true)),
    vscode.commands.registerCommand('godgpt2.openBrowser', () => openBrowserForSignIn()),
    vscode.window.registerWebviewViewProvider('godgpt2.chatView', chatViewProvider, {
      webviewOptions: { retainContextWhenHidden: true }
    })
  );
  // Phone pairing: godgpt2.pairPhone / managePhones, pending-pair poller,
  // status bar count, restart prompt when godgpt2.phonePairing changes.
  registerPairing(context, {
    port: () => chosenPort || panelPort || startedPort,
    restart: () => restartServer(context),
    python: () => startedPython || resolvePython(settings())
  });
  // Background update check (throttled, silent unless a newer release exists).
  // Delayed so it never competes with the server start on activation.
  context.subscriptions.push(onUpdateStatus(postUpdateStatus));
  const t = setTimeout(() => void checkForUpdates(context, false), 15_000);
  context.subscriptions.push({ dispose: () => clearTimeout(t) });
}

export function deactivate(): void {
  deactivated = true; // stop any in-flight respawn() from spawning a zombie
  stopServer();
}
