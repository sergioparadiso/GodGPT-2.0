/**
 * Phone pairing (protocol v1.1, docs/PHONE_PAIRING.md), the VS Code side:
 *  - polls GET /api/pair/pending while godgpt2.phonePairing is on and asks the
 *    user (one modal per pair_id) before POST /api/pair/confirm;
 *  - 'GodGPT: Pair phone' (setup help) and 'GodGPT: Manage paired phones'
 *    (GET /api/devices, DELETE /api/devices/<id>, copy 'phone:<id>' profile);
 *  - a status bar item with the count of paired phones that are online.
 * All requests go to 127.0.0.1: pending/confirm/revoke are loopback-only.
 */
import * as vscode from 'vscode';
import * as http from 'http';
import * as os from 'os';
import { execFile } from 'child_process';

/** UDP port the phone app uses to discover this PC (server side). */
export const DISCOVERY_UDP_PORT = 8721;
/** TCP port of the server's separate TLS (HTTPS) LAN pairing listener
 *  (protocol v1.1; server config phone_pair_port, default 8723). The main
 *  server port is loopback-only and never reachable from the phone. */
export const PAIR_TCP_PORT = 8723;

const POLL_MS = 2000;
const MAX_BACKOFF_MS = 30_000;
const DEVICES_EVERY = 5; // refresh the status bar count every 5th tick (~10 s)
const MAX_QUEUED_MODALS = 3; // more new requests wait (still pending server-side)
const MAX_SEEN = 200;

export interface PairingHost {
  /** Port of the server this window talks to (0 = not known yet). */
  port(): number;
  /** The godgpt2.restart command's implementation. */
  restart(): Thenable<unknown> | Promise<unknown>;
  /** Interpreter the extension spawns the server with (undefined = none found). */
  python(): { exe: string; pre: string[] } | undefined;
}

interface Resp {
  status: number;
  body: any;
}

interface Pending {
  pair_id: string;
  device_id?: string;
  name?: string;
  ip?: string;
  code?: string;
  age?: number;
}

interface Device {
  device_id: string;
  name?: string;
  paired_at?: number | string;
  last_seen?: number | string;
  last_ip?: string;
  online?: boolean;
  llm?: { model?: string; ready?: boolean; port?: number } | null;
}

export function pairingEnabled(): boolean {
  return vscode.workspace.getConfiguration('godgpt2').get<boolean>('phonePairing', false);
}

/** Loopback JSON request that also reports the HTTP status (404 = pairing off). */
function request(port: number, method: string, p: string, body?: object): Promise<Resp | undefined> {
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
        res.setEncoding('utf8');
        res.on('data', d => (b += d));
        res.on('end', () => {
          let parsed: any;
          try {
            parsed = b ? JSON.parse(b) : undefined;
          } catch {
            parsed = undefined;
          }
          resolve({ status: res.statusCode || 0, body: parsed });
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

/** Non-internal IPv4 addresses of this PC (Node 18 reports family as 4). */
function lanIPv4s(): string[] {
  const out: string[] = [];
  for (const list of Object.values(os.networkInterfaces())) {
    for (const a of list || []) {
      const fam = a.family as unknown;
      if ((fam === 'IPv4' || fam === 4) && !a.internal && !a.address.startsWith('169.254.')) {
        out.push(a.address);
      }
    }
  }
  return out;
}

/** Absolute path of the interpreter binary that actually runs the server
 *  (resolves 'python' / 'py -3' / venv redirectors); falls back to exe. */
function pythonBinary(py: { exe: string; pre: string[] } | undefined): Promise<string> {
  return new Promise(resolve => {
    if (!py) {
      resolve('python.exe');
      return;
    }
    execFile(
      py.exe,
      [...py.pre, '-c', "import sys; print(getattr(sys, '_base_executable', '') or sys.executable)"],
      { timeout: 5000, windowsHide: true },
      (err, stdout) => {
        const out = String(stdout || '').trim();
        resolve(!err && out ? out : py.exe);
      }
    );
  });
}

/** Two New-NetFirewallRule lines (admin PowerShell) for the pairing ports. */
function firewallCommands(program: string): string {
  const prog = `'${program.replace(/'/g, "''")}'`;
  return [
    `New-NetFirewallRule -DisplayName 'GodGPT phone pairing (TCP ${PAIR_TCP_PORT})' -Direction Inbound ` +
      `-Action Allow -Protocol TCP -LocalPort ${PAIR_TCP_PORT} -Profile Private,Public -Program ${prog}`,
    `New-NetFirewallRule -DisplayName 'GodGPT phone discovery (UDP ${DISCOVERY_UDP_PORT})' -Direction Inbound ` +
      `-Action Allow -Protocol UDP -LocalPort ${DISCOVERY_UDP_PORT} -Profile Private,Public -Program ${prog}`
  ].join('\r\n');
}

function fmtTime(t: number | string | undefined): string {
  if (t === undefined || t === null || t === '') {
    return '?';
  }
  if (typeof t === 'number') {
    const d = new Date(t > 1e12 ? t : t * 1000); // epoch ms or s
    return isNaN(d.getTime()) ? String(t) : d.toLocaleString();
  }
  return String(t);
}

class PairingController implements vscode.Disposable {
  private timer: NodeJS.Timeout | undefined;
  private disposed = false;
  private failures = 0;
  private ticks = 0;
  private offPort = 0;            // port whose server answered 404 (pairing off)
  private lastPort = 0;
  private readonly seen = new Set<string>(); // pair_ids queued/asked (bounded)
  private modalChain: Promise<void> = Promise.resolve();
  private queued = 0;             // modals queued or showing
  private suppressPromptUntil = 0;
  private lastOff = '';           // why the server's LAN listener is not up ('' = up)
  private readonly status: vscode.StatusBarItem;

  constructor(private readonly host: PairingHost) {
    this.status = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 99);
    this.status.command = 'godgpt2.managePhones';
    this.status.text = '$(device-mobile) 0';
    this.status.tooltip = 'GodGPT: paired phones online - click to manage';
    this.applyVisibility();
    this.schedule(500);
  }

  dispose(): void {
    this.disposed = true;
    if (this.timer) {
      clearTimeout(this.timer);
      this.timer = undefined;
    }
    this.status.dispose();
  }

  private applyVisibility(): void {
    if (pairingEnabled()) {
      this.status.show();
    } else {
      this.status.hide();
    }
  }

  private schedule(ms: number): void {
    if (this.disposed) {
      return;
    }
    if (this.timer) {
      clearTimeout(this.timer);
    }
    this.timer = setTimeout(() => void this.tick(), ms);
  }

  private async tick(): Promise<void> {
    this.timer = undefined;
    if (this.disposed) {
      return;
    }
    const port = this.host.port();
    if (!pairingEnabled() || !port) {
      this.schedule(POLL_MS); // cheap: no network while off / no server yet
      return;
    }
    if (port !== this.lastPort) {
      this.lastPort = port;
      this.lastOff = '';
      this.offPort = 0;
      this.failures = 0;
    }
    if (this.ticks++ % DEVICES_EVERY === 0) {
      void this.refreshCount(port);
    }
    if (this.offPort === port) {
      // Server said 404: pairing is off there. Stop polling pending; a restart
      // (server down, then up) or a setting change re-arms it.
      const h = await request(port, 'GET', '/health');
      if (!h) {
        this.offPort = 0;
      }
      this.schedule(POLL_MS * 5);
      return;
    }
    const r = await request(port, 'GET', '/api/pair/pending');
    if (this.disposed) {
      return;
    }
    if (!r) {
      this.failures++;
      this.schedule(Math.min(POLL_MS * 2 ** this.failures, MAX_BACKOFF_MS));
      return;
    }
    this.failures = 0;
    if (r.status === 404) {
      this.offPort = port;
      this.schedule(POLL_MS);
      return;
    }
    if (r.status === 200) {
      this.reportOff(String(r.body?.off || ''), !!r.body?.installing);
    }
    const pending: Pending[] = Array.isArray(r.body?.pending) ? r.body.pending : [];
    // Bound the seen set: keep only ids still pending server-side (max MAX_SEEN).
    const live = new Set(pending.filter(p => p && typeof p.pair_id === 'string').map(p => p.pair_id));
    for (const id of this.seen) {
      if (!live.has(id)) {
        this.seen.delete(id);
      }
    }
    for (const p of pending) {
      if (!p || typeof p.pair_id !== 'string' || this.seen.has(p.pair_id)) {
        continue;
      }
      if (this.queued >= MAX_QUEUED_MODALS) {
        // Queue full: drop the rest for now. They stay pending server-side
        // and are re-seen by a later tick once the queue drains.
        break;
      }
      this.seen.add(p.pair_id);
      this.queued++;
      // One modal at a time; each pair_id is asked at most once while pending.
      this.modalChain = this.modalChain
        .then(() => this.ask(port, p))
        .catch(() => undefined)
        .then(() => {
          this.queued--;
        });
    }
    while (this.seen.size > MAX_SEEN) {
      const oldest = this.seen.values().next().value as string; // insertion order
      this.seen.delete(oldest);
    }
    this.schedule(POLL_MS);
  }

  /** Says once why phones cannot find this PC, and when that is over. */
  private reportOff(off: string, installing: boolean): void {
    if (off === this.lastOff) {
      return;
    }
    this.lastOff = off;
    if (!off) {
      void vscode.window.showInformationMessage('GodGPT: phone pairing is ready.');
    } else if (installing) {
      void vscode.window.showInformationMessage(`GodGPT phone pairing: ${off}...`);
    } else {
      void vscode.window.showWarningMessage(`GodGPT phone pairing is off: ${off}`);
    }
  }

  private async ask(port: number, p: Pending): Promise<void> {
    if (this.disposed) {
      return;
    }
    // Re-check just before prompting: the request may have expired, been
    // answered in another window, or been cancelled while it sat in the queue.
    const cur = await request(port, 'GET', '/api/pair/pending');
    if (this.disposed) {
      return;
    }
    const still =
      !!cur && cur.status === 200 && Array.isArray(cur.body?.pending) &&
      cur.body.pending.some((x: Pending) => x && x.pair_id === p.pair_id);
    if (!still) {
      // Gone (or server unreachable): no prompt. Forget it so that, if it is
      // in fact still pending, a later tick asks again.
      this.seen.delete(p.pair_id);
      return;
    }
    const name = p.name || p.device_id || 'unknown';
    const pick = await vscode.window.showWarningMessage(
      `Allow phone '${name}' (${p.ip || '?'}) to pair with GodGPT? Code ${p.code || '?'}, check it matches the phone. ` +
        'Only allow if the phone shows the same code.',
      { modal: true },
      'Allow',
      'Deny'
    );
    const allow = pick === 'Allow'; // Deny or dismiss (Esc/close) = deny
    const r = await request(port, 'POST', '/api/pair/confirm', { pair_id: p.pair_id, allow });
    if (!r || r.status !== 200 || !r.body?.ok) {
      const why = r?.body?.error || (r ? `HTTP ${r.status}` : 'server not reachable');
      void vscode.window.showErrorMessage(`GodGPT: could not ${allow ? 'confirm' : 'deny'} the pairing (${why}).`);
      return;
    }
    if (allow) {
      void vscode.window.showInformationMessage(`GodGPT: phone '${name}' paired.`);
      void this.refreshCount(port);
    }
  }

  async refreshCount(port = this.host.port()): Promise<void> {
    this.applyVisibility();
    if (!pairingEnabled() || !port) {
      return;
    }
    const r = await request(port, 'GET', '/api/devices');
    if (this.disposed) {
      return;
    }
    if (!r || r.status !== 200 || !Array.isArray(r.body?.devices)) {
      this.status.text = '$(device-mobile) 0';
      this.status.tooltip = r ? 'GodGPT: phone list unavailable' : 'GodGPT: server not reachable';
      return;
    }
    const devs: Device[] = r.body.devices;
    const online = devs.filter(d => d && d.online).length;
    this.status.text = `$(device-mobile) ${online}`;
    this.status.tooltip = `GodGPT: ${online} of ${devs.length} paired phone(s) online - click to manage`;
  }

  /** godgpt2.phonePairing changed: re-arm polling and offer a restart. */
  async onSettingChanged(): Promise<void> {
    this.offPort = 0;
    this.failures = 0;
    this.applyVisibility();
    this.schedule(POLL_MS);
    if (Date.now() < this.suppressPromptUntil) {
      return;
    }
    const on = pairingEnabled();
    const pick = await vscode.window.showInformationMessage(
      `GodGPT: phone pairing turned ${on ? `on (the server opens a TLS pairing listener on your LAN, TCP ${PAIR_TCP_PORT})` : 'off'}. ` +
        'Restart GodGPT server now?',
      'Restart',
      'Later'
    );
    if (pick === 'Restart') {
      await vscode.commands.executeCommand('godgpt2.restart');
    }
  }

  async pairPhone(): Promise<void> {
    if (!pairingEnabled()) {
      const pick = await vscode.window.showInformationMessage(
        'GodGPT: phone pairing is off. Enable it? The GodGPT server will then open a separate encrypted ' +
          `(TLS) pairing listener on your LAN (TCP ${PAIR_TCP_PORT}) so paired phones can connect; its main ` +
          'port stays reachable from this PC only. The server restarts.',
        { modal: true },
        'Enable and restart'
      );
      if (pick !== 'Enable and restart') {
        return;
      }
      // We restart ourselves below: skip the listener's prompt (the change
      // event may fire before or after update() resolves, hence a time window).
      this.suppressPromptUntil = Date.now() + 5000;
      const cfg = vscode.workspace.getConfiguration('godgpt2');
      const ins = cfg.inspect<boolean>('phonePairing');
      const target = ins?.workspaceFolderValue !== undefined
        ? vscode.ConfigurationTarget.WorkspaceFolder
        : ins?.workspaceValue !== undefined
          ? vscode.ConfigurationTarget.Workspace
          : vscode.ConfigurationTarget.Global;
      await cfg.update('phonePairing', true, target);
      await this.host.restart();
    }
    const port = this.host.port() || vscode.workspace.getConfiguration('godgpt2').get<number>('port', 8712);
    // The phone never reaches the main (loopback) port: it uses the TLS pairing
    // listener on PAIR_TCP_PORT. `port` is only used for the loopback probe.
    const ips = lanIPv4s();
    const addrs = ips.length
      ? ips.map(ip => `${ip}:${PAIR_TCP_PORT}`).join('\n')
      : '(no LAN IPv4 address found)';
    let warn = '';
    const probe = await request(port, 'GET', '/api/pair/pending');
    if (!probe) {
      warn = '\n\nThe GodGPT server is not reachable right now - open the chat to start it.';
    } else if (probe.status === 404) {
      warn =
        '\n\nThe running server has pairing OFF (it was started without --pairing, ' +
        'maybe by another window). Run "GodGPT2: Restart Server".';
    }
    const pick = await vscode.window.showInformationMessage(
      'Open the GodGPT app on your phone (same Wi-Fi). It will find this PC automatically.',
      {
        modal: true,
        detail:
          `If it does not, use 'Add by address' on the phone with:\n${addrs}\n\n` +
          `The phone connects to TCP ${PAIR_TCP_PORT} (HTTPS pairing listener; change it with ` +
          `phone_pair_port in the server config) and UDP ${DISCOVERY_UDP_PORT} (discovery). ` +
          'The Windows firewall must allow both inbound for python - "Copy firewall commands" ' +
          'copies the rules (run them in an admin PowerShell).' +
          '\n\nWhen the phone asks to pair, VS Code shows its code here: allow it only if it matches.' +
          warn
      },
      'Copy address',
      'Copy firewall commands',
      'Manage paired phones'
    );
    if (pick === 'Copy address' && ips.length) {
      await vscode.env.clipboard.writeText(`${ips[0]}:${PAIR_TCP_PORT}`);
      void vscode.window.showInformationMessage(`GodGPT: copied ${ips[0]}:${PAIR_TCP_PORT}.`);
    } else if (pick === 'Copy firewall commands') {
      const program = await pythonBinary(this.host.python());
      await vscode.env.clipboard.writeText(firewallCommands(program));
      void vscode.window.showInformationMessage(
        `GodGPT: copied 2 New-NetFirewallRule commands (TCP ${PAIR_TCP_PORT}, UDP ${DISCOVERY_UDP_PORT}, ` +
          `program ${program}). Paste them into an ADMIN PowerShell - they were not run.`
      );
    } else if (pick === 'Manage paired phones') {
      await this.managePhones();
    }
  }

  async managePhones(): Promise<void> {
    const port = this.host.port() || vscode.workspace.getConfiguration('godgpt2').get<number>('port', 8712);
    const r = await request(port, 'GET', '/api/devices');
    if (!r) {
      void vscode.window.showErrorMessage('GodGPT: the server is not running - open the chat first.');
      return;
    }
    if (r.status !== 200 || !Array.isArray(r.body?.devices)) {
      void vscode.window.showErrorMessage(
        `GodGPT: could not list paired phones (HTTP ${r.status}). Is phone pairing enabled on the server?`
      );
      return;
    }
    const devs: Device[] = r.body.devices.filter((d: Device) => d && typeof d.device_id === 'string');
    if (!devs.length) {
      const pick = await vscode.window.showInformationMessage(
        'GodGPT: no paired phones yet.',
        'Pair phone'
      );
      if (pick) {
        await this.pairPhone();
      }
      return;
    }
    type DevItem = vscode.QuickPickItem & { dev: Device };
    const items: DevItem[] = devs.map(d => {
      const parts = [`last IP ${d.last_ip || '?'}`, `last seen ${fmtTime(d.last_seen)}`];
      if (d.llm && d.llm.model) {
        parts.push(`shares model ${d.llm.model}${d.llm.ready === false ? ' (not ready)' : ''}`);
      }
      return {
        label: `$(device-mobile) ${d.name || d.device_id}`,
        description: d.online ? 'online' : 'offline',
        detail: parts.join('  ·  '),
        dev: d
      };
    });
    const chosen = await vscode.window.showQuickPick(items, {
      title: 'GodGPT: Paired phones',
      placeHolder: 'Pick a phone',
      matchOnDetail: true
    });
    if (!chosen) {
      return;
    }
    const d = chosen.dev;
    const name = d.name || d.device_id;
    const profile = `phone:${d.device_id}`;
    const action = await vscode.window.showQuickPick(
      [
        {
          label: '$(copy) Use phone model',
          description: d.llm?.model ? `copy profile '${profile}' (${d.llm.model})` : `copy profile '${profile}'`,
          id: 'use'
        },
        { label: '$(trash) Revoke', description: `unpair '${name}'`, id: 'revoke' }
      ],
      { title: `GodGPT: ${name}` }
    );
    if (!action) {
      return;
    }
    if (action.id === 'use') {
      await vscode.env.clipboard.writeText(profile);
      void vscode.window.showInformationMessage(
        `GodGPT: copied model profile '${profile}' - pick it as the model in the chat.` +
          (d.llm?.model ? '' : ' (This phone does not share a model right now.)')
      );
      return;
    }
    const ok = await vscode.window.showWarningMessage(
      `Revoke phone '${name}'? It will have to pair again to connect.`,
      { modal: true },
      'Revoke'
    );
    if (ok !== 'Revoke') {
      return;
    }
    const del = await request(port, 'DELETE', `/api/devices/${encodeURIComponent(d.device_id)}`);
    if (del && del.status >= 200 && del.status < 300 && del.body?.ok !== false) {
      void vscode.window.showInformationMessage(`GodGPT: phone '${name}' revoked.`);
    } else {
      const why = del?.body?.error || (del ? `HTTP ${del.status}` : 'server not reachable');
      void vscode.window.showErrorMessage(`GodGPT: could not revoke '${name}' (${why}).`);
    }
    void this.refreshCount(port);
  }
}

/** Registers the pairing commands, poller, status bar and setting listener. */
export function registerPairing(context: vscode.ExtensionContext, host: PairingHost): void {
  const ctl = new PairingController(host);
  context.subscriptions.push(
    ctl,
    vscode.commands.registerCommand('godgpt2.pairPhone', () => ctl.pairPhone()),
    vscode.commands.registerCommand('godgpt2.managePhones', () => ctl.managePhones()),
    vscode.workspace.onDidChangeConfiguration(e => {
      if (e.affectsConfiguration('godgpt2.phonePairing')) {
        void ctl.onSettingChanged();
      }
    })
  );
}
