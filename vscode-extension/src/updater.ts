import * as vscode from 'vscode';
import * as fs from 'fs';
import * as https from 'https';
import * as os from 'os';
import * as path from 'path';

/**
 * Self-update from GitHub Releases.
 *
 * The release workflow (.github/workflows/release-vsix.yml) attaches
 * godgpt2-<version>.vsix to every v* tag's release. Here we ask the GitHub API
 * for the latest release, and when its version is newer than the running
 * extension, offer to download the .vsix, install it and reload the window.
 *
 * The repo may be private: an anonymous request then answers 404, so we retry
 * with the GitHub account VS Code already knows (built-in 'github' auth
 * provider, 'repo' scope). Automatic checks never pop a sign-in dialog; the
 * "Check for Updates" command does.
 */

const LAST_CHECK_KEY = 'godgpt2.update.lastCheck';
const SKIPPED_KEY = 'godgpt2.update.skipped';
const CHECK_EVERY_MS = 6 * 60 * 60_000;
const UA = 'godgpt2-vscode-updater';

interface Asset {
  name: string;
  url: string;   // API url: with Accept: application/octet-stream it serves the bytes
  size: number;
}

interface Release {
  version: string;
  tag: string;
  notes: string;
  htmlUrl: string;
  vsix: Asset;
}

interface HttpResult {
  status: number;
  body: Buffer;
}

/** GET with manual redirects. The Authorization header is only sent to
 *  api.github.com: asset downloads redirect to a signed storage URL that must
 *  NOT receive the token (and rejects requests that carry one). */
function get(url: string, headers: Record<string, string>, token?: string,
             hops = 0): Promise<HttpResult> {
  return new Promise((resolve, reject) => {
    const u = new URL(url);
    const h: Record<string, string> = { 'User-Agent': UA, ...headers };
    if (token && u.hostname === 'api.github.com') {
      h.Authorization = `Bearer ${token}`;
    }
    const req = https.get(u, { headers: h, timeout: 30_000 }, res => {
      const code = res.statusCode || 0;
      if (code >= 300 && code < 400 && res.headers.location) {
        res.resume();
        if (hops >= 5) {
          reject(new Error('too many redirects'));
          return;
        }
        const next = new URL(res.headers.location, u).toString();
        get(next, headers, token, hops + 1).then(resolve, reject);
        return;
      }
      const chunks: Buffer[] = [];
      res.on('data', (d: Buffer) => chunks.push(d));
      res.on('end', () => resolve({ status: code, body: Buffer.concat(chunks) }));
      res.on('error', reject);
    });
    req.on('timeout', () => req.destroy(new Error('timed out')));
    req.on('error', reject);
  });
}

/** -1 / 0 / 1 for dotted numeric versions ("1.0.9" < "1.0.10"). */
export function compareVersions(a: string, b: string): number {
  const pa = a.replace(/^v/i, '').split(/[.+-]/).map(n => parseInt(n, 10) || 0);
  const pb = b.replace(/^v/i, '').split(/[.+-]/).map(n => parseInt(n, 10) || 0);
  for (let i = 0; i < Math.max(pa.length, pb.length, 3); i++) {
    const d = (pa[i] || 0) - (pb[i] || 0);
    if (d) {
      return d > 0 ? 1 : -1;
    }
  }
  return 0;
}

function updateRepo(): string {
  return (vscode.workspace.getConfiguration('godgpt2').get<string>('updateRepo', '') || '')
    .trim() || 'sergioparadiso/GodGPT-2.0';
}

async function githubToken(interactive: boolean): Promise<string | undefined> {
  try {
    const session = await vscode.authentication.getSession(
      'github', ['repo'], interactive ? { createIfNone: true } : { silent: true });
    return session?.accessToken;
  } catch {
    return undefined;   // user cancelled the sign-in, or no GitHub auth provider
  }
}

/** The latest published release, or undefined when there is none.
 *  Throws with a readable message on network / auth problems. */
async function latestRelease(interactive: boolean): Promise<{ rel?: Release; token?: string }> {
  const api = `https://api.github.com/repos/${updateRepo()}/releases/latest`;
  const hdr = { Accept: 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28' };
  let token: string | undefined;
  let r = await get(api, hdr);
  if (r.status === 404 || r.status === 401 || r.status === 403) {
    // private repo (404), or anonymous rate limit (403): use the GitHub account
    token = await githubToken(interactive);
    if (!token) {
      if (!interactive) {
        return {};   // quiet: no signed-in account, nothing to say on a background check
      }
      throw new Error(`cannot read ${updateRepo()} releases without a GitHub sign-in`);
    }
    r = await get(api, hdr, token);
  }
  if (r.status === 404) {
    return { token };   // repo reachable but no release published yet
  }
  if (r.status !== 200) {
    throw new Error(`GitHub answered HTTP ${r.status} for ${api}`);
  }
  const j = JSON.parse(r.body.toString('utf8'));
  const assets: any[] = Array.isArray(j.assets) ? j.assets : [];
  const a = assets.find(x => typeof x.name === 'string' && x.name.endsWith('.vsix'));
  const tag = String(j.tag_name || '');
  if (!a || !tag) {
    return { token };
  }
  return {
    token,
    rel: {
      version: tag.replace(/^v/i, ''),
      tag,
      notes: String(j.body || ''),
      htmlUrl: String(j.html_url || ''),
      vsix: { name: String(a.name), url: String(a.url), size: Number(a.size) || 0 }
    }
  };
}

async function downloadAndInstall(rel: Release, token?: string): Promise<boolean> {
  return vscode.window.withProgress(
    {
      location: vscode.ProgressLocation.Notification,
      title: `GodGPT2: downloading ${rel.vsix.name}…`,
      cancellable: false
    },
    async () => {
      const r = await get(rel.vsix.url, { Accept: 'application/octet-stream' }, token);
      if (r.status !== 200 || r.body.length < 1000) {
        throw new Error(`download failed (HTTP ${r.status}, ${r.body.length} bytes)`);
      }
      if (rel.vsix.size && r.body.length !== rel.vsix.size) {
        throw new Error(`download truncated (${r.body.length} of ${rel.vsix.size} bytes)`);
      }
      // a .vsix is a zip: refuse anything that isn't one before handing it to VS Code
      if (r.body[0] !== 0x50 || r.body[1] !== 0x4b) {
        throw new Error('downloaded file is not a .vsix (zip) archive');
      }
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'godgpt2-update-'));
      const file = path.join(dir, path.basename(rel.vsix.name));
      fs.writeFileSync(file, r.body);
      try {
        await vscode.commands.executeCommand(
          'workbench.extensions.installExtension', vscode.Uri.file(file));
      } finally {
        try {
          fs.rmSync(dir, { recursive: true, force: true });
        } catch {
          /* temp cleanup is best effort */
        }
      }
      return true;
    }
  );
}

/** What the last check found, for the webview's update button and the status
 *  bar. 'installed' = a newer version is installed and waits for a reload. */
export interface UpdateStatus {
  state: 'checking' | 'current' | 'available' | 'installed' | 'error' | 'none';
  current: string;
  latest?: string;
  message: string;
}

let lastStatus: UpdateStatus | undefined;
const listeners: Array<(s: UpdateStatus) => void> = [];
let statusItem: vscode.StatusBarItem | undefined;

/** Subscribe to status changes; the callback gets the last known status at once. */
export function onUpdateStatus(cb: (s: UpdateStatus) => void): vscode.Disposable {
  listeners.push(cb);
  if (lastStatus) {
    cb(lastStatus);
  }
  return { dispose: () => { const i = listeners.indexOf(cb); if (i >= 0) { listeners.splice(i, 1); } } };
}

export function lastUpdateStatus(): UpdateStatus | undefined {
  return lastStatus;
}

function report(s: UpdateStatus): void {
  lastStatus = s;
  // A newer version waiting (or installed, waiting for a reload) stays visible
  // in the status bar: the notification alone is easy to miss.
  if (s.state === 'available' || s.state === 'installed') {
    if (!statusItem) {
      statusItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
    }
    if (s.state === 'available') {
      statusItem.text = `$(cloud-download) GodGPT2 ${s.latest}`;
      statusItem.tooltip = `GodGPT2 ${s.latest} is available (you have ${s.current}). Click to update.`;
      statusItem.command = 'godgpt2.installUpdate';
    } else {
      statusItem.text = `$(refresh) GodGPT2 ${s.latest}: reload`;
      statusItem.tooltip = `GodGPT2 ${s.latest} is installed. Click to reload the window and start using it.`;
      statusItem.command = 'workbench.action.reloadWindow';
    }
    statusItem.show();
  } else if (statusItem && s.state !== 'checking') {
    statusItem.hide();
  }
  for (const cb of listeners.slice()) {
    try {
      cb(s);
    } catch {
      /* a closed webview: ignore */
    }
  }
}

/**
 * Check GitHub for a newer release. `manual` = run from the command palette,
 * the sidebar button, the status bar or the chat's Settings tab: may prompt a
 * GitHub sign-in, ignores the throttle and "skip this version", and reports
 * "up to date" / errors. Background checks stay silent unless an update is
 * actually available. `install` = the user already chose to update (the
 * webview's "Update to x" button, the status bar): skip the prompt.
 */
export async function checkForUpdates(ctx: vscode.ExtensionContext, manual: boolean,
                                      install = false): Promise<void> {
  const cfg = vscode.workspace.getConfiguration('godgpt2');
  const current = String(ctx.extension.packageJSON.version || '0.0.0');
  if (lastStatus && lastStatus.state === 'installed') {
    // already updated: only a reload is left to do
    if (manual) {
      const r = await vscode.window.showInformationMessage(
        `GodGPT2 ${lastStatus.latest} is installed. Reload the window to start using it.`, 'Reload Window');
      if (r === 'Reload Window') {
        await vscode.commands.executeCommand('workbench.action.reloadWindow');
      }
    }
    return;
  }
  if (!manual) {
    if (!cfg.get<boolean>('checkForUpdates', true)) {
      return;
    }
    // Running from the dev tree (F5 / extensionDevelopmentPath): updating
    // would install over a different copy than the one being developed.
    if (ctx.extensionMode === vscode.ExtensionMode.Development) {
      return;
    }
    const last = ctx.globalState.get<number>(LAST_CHECK_KEY, 0);
    if (Date.now() - last < CHECK_EVERY_MS) {
      return;
    }
  }
  report({ state: 'checking', current, message: 'checking GitHub…' });
  let rel: Release | undefined;
  let token: string | undefined;
  try {
    ({ rel, token } = await latestRelease(manual));
    await ctx.globalState.update(LAST_CHECK_KEY, Date.now());
  } catch (e: any) {
    const msg = String(e?.message ?? e);
    report({ state: 'error', current, message: `update check failed: ${msg}` });
    if (manual) {
      vscode.window.showErrorMessage(`GodGPT2: update check failed — ${msg}`);
    }
    return;
  }
  if (!rel || compareVersions(rel.version, current) <= 0) {
    const msg = rel ? `${current} is up to date` : `no release with a .vsix on ${updateRepo()}`;
    report({ state: rel ? 'current' : 'none', current, latest: rel?.version, message: msg });
    if (manual) {
      vscode.window.showInformationMessage(`GodGPT2 ${current}: ${rel ? 'up to date.' : msg + '.'}`);
    }
    return;
  }
  report({ state: 'available', current, latest: rel.version,
           message: `${rel.version} is available (you have ${current})` });
  if (!manual && ctx.globalState.get<string>(SKIPPED_KEY) === rel.version) {
    return;   // skipped: no popup, but the status bar still shows it
  }
  const pick = install ? 'Update now' : await vscode.window.showInformationMessage(
    `GodGPT2 ${rel.version} is available (you have ${current}).`,
    'Update now', 'Release notes', 'Skip this version'
  );
  if (pick === 'Release notes' && rel.htmlUrl) {
    await vscode.env.openExternal(vscode.Uri.parse(rel.htmlUrl));
    return;
  }
  if (pick === 'Skip this version') {
    await ctx.globalState.update(SKIPPED_KEY, rel.version);
    return;
  }
  if (pick !== 'Update now') {
    return;
  }
  try {
    await downloadAndInstall(rel, token);
  } catch (e: any) {
    const msg = String(e?.message ?? e);
    report({ state: 'error', current, latest: rel.version, message: `update failed: ${msg}` });
    vscode.window.showErrorMessage(`GodGPT2: update failed — ${msg}`);
    return;
  }
  report({ state: 'installed', current, latest: rel.version,
           message: `${rel.version} installed: reload the window to use it` });
  const again = await vscode.window.showInformationMessage(
    `GodGPT2 ${rel.version} installed. Reload the window to start using it.`, 'Reload Window');
  if (again === 'Reload Window') {
    await vscode.commands.executeCommand('workbench.action.reloadWindow');
  }
}
