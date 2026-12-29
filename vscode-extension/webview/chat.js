/* GodGPT2 chat webview — chat.js. gears toggle, thinking stream, tool rows, run recap pill.
 * Plain classic script (no build step): top-level vars/functions are globals
 * shared with the other webview/*.js files, loaded in order after md.js. */
'use strict';

  // ---------- gears: calm by default, every internal visible on demand ----------
  // state.gears toggles a class on #app; CSS switches .thuman (friendly line)
  // vs .traw (raw tool name + args) and reveals .gearline rows. Nothing is
  // ever deleted — in focus mode every summary still expands.
  var FRIENDLY = {
    read_file: ['👁', 'read'], search_text: ['🔎', 'searched'], glob_files: ['🔎', 'found files'],
    grep_code: ['🔎', 'searched'], grep_files: ['🔎', 'found files'],
    list_dir: ['📁', 'listed'], run_command: ['▶', 'ran'], write_file: ['✏️', 'wrote'],
    edit_file: ['✏️', 'edited'], todo: ['🗒', 'updated the plan'], task: ['🤖', 'delegated'],
    remember: ['🧧', 'remembered'], recall: ['🧠', 'checked memory'],
    rag_search: ['📚', 'searched the knowledge base'], read_image: ['🖼', 'looked at'],
    media: ['🖼', 'generated media'],
    git_status: ['🌿', 'checked git status'], git_diff: ['🌿', 'diffed'],
    git_log: ['🌿', 'read git history'], git_commit: ['🌿', 'committed'],
    git_push: ['🌿', 'pushed'], web_fetch: ['🌐', 'fetched']
  };
  // the verb until the call has ended well: a command that still waits for an
  // approval, or was denied, must not read as 'ran …'
  var FRIENDLY_NOW = {
    read_file: 'read', search_text: 'search', glob_files: 'find files', grep_code: 'search',
    grep_files: 'find files', list_dir: 'list', run_command: 'run', write_file: 'write',
    edit_file: 'edit', task: 'delegate', remember: 'remember', recall: 'check memory',
    rag_search: 'search the knowledge base', read_image: 'look at', media: 'generate media',
    git_status: 'check git status', git_diff: 'diff', git_log: 'read git history',
    git_commit: 'commit', git_push: 'push', web_fetch: 'fetch'
  };
  // todo rows: one line 'plan 2/4 → current step' instead of the raw dump.
  // items: args.items (the full plan unless merge) or the parsed result
  // ('1. [x] step' lines; serve.py cuts results at 400 chars, so a merge on a
  // long plan may count only the visible part)
  function todoItems(args, text) {
    args = args || {};
    var items = args.items;
    if (typeof items === 'string') {   // an older server's replay: cut JSON text
      try { items = JSON.parse(items); } catch (e) { items = null; }
    }
    if (!args.merge && Array.isArray(items) && items.length) { return items; }
    var out = [];
    String(text || '').split('\n').forEach(function (ln) {
      var m = /^\s*\d+\.\s*\[(x|>| )\]\s*(.*)$/.exec(ln);
      if (m) { out.push({ content: m[2], status: m[1] === 'x' ? 'done' : m[1] === '>' ? 'doing' : 'pending' }); }
    });
    return out.length ? out : (Array.isArray(items) ? items : []);
  }
  function todoLine(items) {
    if (!Array.isArray(items)) { items = items ? [items] : []; }
    var list = [];
    items.forEach(function (it) {
      if (typeof it === 'string') { it = { content: it }; }
      if (!it || typeof it !== 'object') { return; }
      var c = String(it.content || '').replace(/\s+/g, ' ').trim();
      if (!c) { return; }
      var s = String(it.status || '').toLowerCase().replace(/[\s-]/g, '_');
      list.push({ c: c, s: /^(done|completed|complete|finished)$/.test(s) ? 'done'
        : /^(doing|in_progress|active|wip)$/.test(s) ? 'doing' : 'pending' });
    });
    if (!list.length) { return 'updated the plan'; }
    var at = -1, i;
    for (i = 0; i < list.length; i++) { if (list[i].s === 'doing') { at = i; } }   // the tool keeps the LAST doing
    if (at < 0) { for (i = 0; i < list.length; i++) { if (list[i].s === 'pending') { at = i; break; } } }
    if (at < 0) { return 'plan ' + list.length + '/' + list.length + ' ✔ all done'; }
    var step = list[at].c;
    if (step.length > 70) { step = step.slice(0, 70) + '…'; }
    return 'plan ' + (at + 1) + '/' + list.length + ' → ' + step;
  }
  // ---------- MCP tool calls: mcp_<server>__<tool> (serve.py mcp registry) ----------
  // Focus mode reads an external call as '🔌 [filesystem] read file src/a.js':
  // a plug, the server as a badge, the tool name humanized, the best argument.
  // Gears mode keeps showing the raw name + args (.traw), like every other tool.
  var MCP_RE = /^mcp_(.+?)__(.+)$/;
  function mcpParts(name) {
    var m = MCP_RE.exec(String(name || ''));
    return m ? { server: m[1], tool: m[2] } : null;
  }
  function humanTool(t) {
    return String(t || '').replace(/[_\-]+/g, ' ').replace(/\s+/g, ' ').trim();
  }
  // no pick-list arg: the first short string argument is the next best thing to
  // show (a blob-like value — a prompt, a file body — is skipped, not truncated)
  function firstStrArg(args) {
    var keys = Object.keys(args);
    for (var i = 0; i < keys.length; i++) {
      var v = args[keys[i]];
      if (typeof v === 'string' && v.trim() && v.length <= 120) { return v.split('\n')[0]; }
    }
    return '';
  }
  // the object of a row: the pick-list arg, else the first short string arg
  function friendlyWhat(args) {
    args = args || {};
    var what = args.path || args.pattern || args.query || args.glob || args.url ||
               (args.message ? '"' + String(args.message).split('\n')[0] + '"' : '') ||
               (args.command ? String(args.command).split(/\s+/).slice(0, 3).join(' ') : '') ||
               (Array.isArray(args.tasks) ? args.tasks.length + ' task(s)' :
                (args.tasks ? 'tasks' : '')) || '';
    if (!what) { what = firstStrArg(args); }   // MCP + unknown tools
    what = String(what).replace(/\s+/g, ' ');
    if (what.length > 60) { what = what.slice(0, 60) + '…'; }
    return what;
  }
  // open = the call has not ended (or failed): 'run x' instead of 'ran x'
  function friendlyLine(name, args, open) {
    args = args || {};
    if (String(name) === 'todo') { return '🗒 ' + todoLine(todoItems(args, '')); }
    var mp = mcpParts(name);
    if (mp) {
      var mw = friendlyWhat(args);
      return '🔌 ' + mp.server + ' ' + humanTool(mp.tool) + (mw ? ' ' + mw : '');
    }
    var f = FRIENDLY[name] || ['⚙', name];
    var what = friendlyWhat(args);
    return f[0] + ' ' + ((open && FRIENDLY_NOW[name]) || f[1]) + (what ? ' ' + what : '');
  }
  // the focus line as DOM: an MCP row's server rides in a span.mcpbadge chip,
  // everything else is the plain text of friendlyLine(). Live rows and the
  // history replay both come through here, so a reload says the same thing.
  function paintHuman(node, name, args, open) {
    if (!node) { return node; }
    clear(node);
    var mp = mcpParts(name);
    if (!mp) { node.textContent = friendlyLine(name, args, open); return node; }
    node.appendChild(document.createTextNode('🔌 '));
    var b = el('span', 'mcpbadge', String(mp.server));
    b.title = 'MCP server "' + mp.server + '" — external tool server; Gears shows the raw call';
    node.appendChild(b);
    var mw = friendlyWhat(args);
    node.appendChild(document.createTextNode(' ' + humanTool(mp.tool) + (mw ? ' ' + mw : '')));
    return node;
  }
  var INTERNAL_RE = /^(run:|task:|self-review|stop requested|session restored|new session started|serving on|chat replayed|connected to|diff: )/;
  function setGears(on) {
    state.gears = !!on;
    try { localStorage.setItem('godgpt.gears', state.gears ? '1' : '0'); } catch (e) { /* webview storage off */ }
    app.classList.toggle('gears', state.gears);
    gearsBtn.classList.toggle('on', state.gears);
    gearsBtn.setAttribute('aria-pressed', state.gears ? 'true' : 'false');
    gearsBtn.textContent = '⚙';
    gearsBtn.title = (state.gears ? 'Gears ON — the machine is visible' :
      'Gears OFF — calm transcript') + ': every tool call, diff, argument and internal line. Click to toggle.';
    Array.prototype.forEach.call(document.querySelectorAll('.readgroup'), function (g) {
      g.classList.toggle('open', state.gears);
    });
    setAgGroupsOpen(state.gears);   // worker groups: head line in focus, full trail in gears
    Array.prototype.forEach.call(document.querySelectorAll('.diffdet'), function (d) {
      d.open = state.gears;
    });
  }

  // ---------- thinking: the model's reasoning stream, collapsible ----------
  function setThinking(on) {
    state.showThinking = !!on;
    try { localStorage.setItem('godgpt.thinking', state.showThinking ? '1' : '0'); } catch (e) { /* storage off */ }
    thinkBtn.classList.toggle('on', state.showThinking);
    thinkBtn.setAttribute('aria-pressed', state.showThinking ? 'true' : 'false');
    thinkBtn.textContent = '💭';
    thinkBtn.title = (state.showThinking ? 'Thinking ON' : 'Thinking OFF') +
      ': the model\u2019s reasoning stream in a collapsible block above each answer. Click to toggle.';
    // reveal/hide every existing block without losing its text
    Array.prototype.forEach.call(document.querySelectorAll('.think'), function (t) {
      t.style.display = state.showThinking ? '' : 'none';
    });
  }

  // ---------- tool rows ----------
  var READ_TOOLS = { read_file: 1, search_text: 1, glob_files: 1, grep_code: 1, grep_files: 1, list_dir: 1,
                     recall: 1, rag_search: 1, read_image: 1,
                     git_status: 1, git_diff: 1, git_log: 1, web_fetch: 1 };

  function compactArgs(args) {
    var s;
    try { s = JSON.stringify(args === undefined ? {} : args); } catch (e) { s = String(args); }
    s = String(s).replace(/\s+/g, ' ');
    return s.length > 120 ? s.slice(0, 120) + '…' : s;
  }

  function closeReadGroup() { state.readGroup = null; }

  // owner = a worker's group record (ensureAgentGroup): its reads collect in
  // its own box. state.readGroup stays the main agent's alone.
  function ensureReadGroup(owner) {
    var cur = owner ? owner.readGroup : state.readGroup;
    if (cur) { return cur; }
    var wrap = el('div', 'readgroup' + (state.gears ? ' open' : ''));
    var head = el('button', 'readghead');
    var label = el('span', 'readglabel', '👁 exploring…');
    head.appendChild(label);
    head.appendChild(el('span', 'readghint', '(ctrl+o)'));
    var body = el('div', 'readgbody');
    wrap.appendChild(head);
    wrap.appendChild(body);
    var g = { wrap: wrap, body: body, label: label, n: 0, fails: 0, files: {} };
    head.addEventListener('click', function () {
      keepAnchor(head, function () { wrap.classList.toggle('open'); });
    });
    if (owner) { owner.body.appendChild(wrap); owner.readGroup = g; }
    else { push(wrap); state.readGroup = g; }
    return g;
  }

  function makeToolRow(name, args) {
    // .running: the gear mark spins until tool_end swaps in ✔/✖ (style.css)
    var rowEl = el('div', 'toolrow running' + (String(name) === 'todo' ? ' todorow' : ''));
    var mark = el('span', 'tmark', '⚙');
    rowEl.appendChild(mark);
    var human = paintHuman(el('span', 'thuman'), name, args, true);   // past tense: toolOutcome
    rowEl.appendChild(human);
    var raw = el('span', 'traw');
    raw.appendChild(el('span', 'tname', String(name || '?')));
    raw.appendChild(el('span', 'targs', compactArgs(args)));
    rowEl.appendChild(raw);
    // both lines are cut (friendly summary, 120-char args): hover shows the
    // whole argument text, a click unfolds it under the row — while the call
    // is still running too, unlike the result's "full text" button
    rowEl._args = args;
    var tip = argsText(args === undefined ? {} : args);
    tip = (tip.length > 4000 ? tip.slice(0, 4000) + '\u2026' : tip) + '\n\n(click: show the full arguments)';
    [human, raw].forEach(function (n) {
      n.classList.add('targsclick');
      n.title = tip;
      n.addEventListener('click', function (ev) {
        if (window.getSelection && String(window.getSelection())) { return; }   // selecting text, not toggling
        ev.stopPropagation();
        keepAnchor(rowEl, function () { toggleArgs(rowEl); });
      });
    });
    // elapsed timer: a long tool (task fan-out, big build) must visibly tick,
    // otherwise the UI reads as frozen while everything is actually working
    rowEl.appendChild(el('span', 'tstamp', fmtTs(Date.now() / 1000)));
    rowEl.appendChild(el('span', 'telapsed', '0s'));
    rowEl._t0 = Date.now();
    startElapsed();
    return rowEl;
  }

  var elapsedTimer = 0;
  function startElapsed() {
    if (elapsedTimer) { return; }
    elapsedTimer = setInterval(function () {
      // run over (or stopped mid-tool): no point ticking dead rows forever.
      // Do NOT gate on state.busy here: a run begun outside this window (API,
      // another tab) has busy=false for seconds after the row appears, and
      // killing the timer then left long commands without the elapsed tick
      // AND without the Background offer. Dead rows expire by age instead.
      var rows = document.querySelectorAll('.toolrow:not(.ok):not(.bad)');
      if (!rows.length) { clearInterval(elapsedTimer); elapsedTimer = 0; return; }
      Array.prototype.forEach.call(rows, function (r) {
        var s = Math.max(0, Math.round((Date.now() - (r._t0 || Date.now())) / 1000));
        if (!state.busy && s > 20) {   // orphaned row (stop without tool_end)
          var dead = r.querySelector('.telapsed');
          if (dead) { dead.remove(); }
          if (r._bgBtn) { r._bgBtn.remove(); r._bgBtn = null; }
          return;
        }
        var txt = s < 60 ? s + 's' : Math.floor(s / 60) + 'm' + ('0' + (s % 60)).slice(-2);
        var sp = r.querySelector('.telapsed');
        if (sp) { sp.textContent = txt; }
        if (r._callId && !r._bgBtn && s >= 8) { keepCard(r, function () { addBgButton(r); }); }
      });
      busyStatus();   // header keeps pace with the ticking rows
    }, 1000);
  }

  // '⤓ Background': a long foreground command keeps running as a job and the
  // agent moves on; the Jobs strip takes the live output from there
  function addBgButton(r) {
    var b = el('button', 'revbtn tbgbtn', '\u2913 Background');
    b.title = 'keep this running as a background job and free the agent \u2014 the Jobs strip takes over';
    r._bgBtn = b;
    b.addEventListener('click', function (ev) {
      ev.stopPropagation();
      b.disabled = true;
      post('/api/tool/bg', { id: r._callId, session: state.chat })
        .then(function (x) { return x.json().catch(function () { return { ok: x.ok }; }); })
        .then(function (j) {
          if (j && j.ok) {
            b.textContent = '\u2913 backgrounded';
            toast('backgrounded \u2014 the Jobs strip takes over', 'good');
          } else {
            b.disabled = false;
            toast('could not background: ' + String((j && j.error) || 'refused'), 'info');
          }
        })
        .catch(function () { b.disabled = false; toast('server unreachable', 'bad'); });
    });
    var tel = r.querySelector('.telapsed');
    if (tel && tel.nextSibling) { r.insertBefore(b, tel.nextSibling); } else { r.appendChild(b); }
  }

  // fn changes the height of a tool row: an open worker card below it that is
  // on screen stays where the reader has it (following the end: nothing to keep)
  function keepCard(rowEl, fn) {
    // rebuilding workers' history: the log scrolls to its end after it, and a
    // layout per replayed call was most of the replay's time
    if (agReplaySlot) { fn(); return; }
    var at = null, box = log.getBoundingClientRect();
    for (var n = refreshStick() ? null : rowEl.nextElementSibling; n && n.__g; n = n.nextElementSibling) {
      var r = n.getBoundingClientRect();
      if (n.classList.contains('open') && r.bottom > box.top && r.top < box.bottom) { at = agReadRow(n.__g) || n.__g.head; break; }
    }
    if (at) { keepPlace(at, fn); } else { fn(); }
  }

  // the main agent stopped talking/thinking and is calling a tool
  function sealForTools() {
    var a = state.assistant;
    // text still waiting for its frame with no bubble yet: sealed here too, or
    // that frame would open the bubble BELOW the tool row. Blank text opens none.
    if (!a && !pendingDelta.trim()) { pendingDelta = ''; return; }
    if (pendingDelta || a.got || a.thinkChars) { closeAssistant(); }
  }

  // ---------- tool calls being written (SSE 'tool_draft') ----------
  // A native tool call streams its arguments before tool_start; an edit_file
  // with a big body takes minutes and the log looked frozen. One row per call
  // index shows the tool's name, size so far and the last lines typed; the
  // real tool row replaces it at tool_start (dropDrafts).
  // (core.js owns the global `drafts`: the composer texts per chat)
  var toolDrafts = {};
  function draftTail(s) {
    // JSON-escaped argument text: unescape the common sequences so code reads as code
    var t = String(s || '').replace(/\\n/g, '\n').replace(/\\t/g, '  ').replace(/\\"/g, '"');
    return t.split('\n').slice(-4).join('\n');
  }
  function toolDraft(d, ag) {
    d = d || {};
    var label = 'writing ' + String(d.name || 'a tool call') + '\u2026 ' + fmtTok(d.chars || 0) + ' chars';
    if (ag) {   // a worker: its group's activity line, never main's log
      agActivity(ensureAgentGroup(ag), '\u270d ' + label);
      return;
    }
    sealForTools();
    var k = String(d.index || 0);
    var r = toolDrafts[k];
    if (!r || !r.el.parentNode) {
      closeReadGroup();
      var row = el('div', 'toolrow running tooldraft');
      row.appendChild(el('span', 'tmark', '\u270d'));
      var lab = el('span', 'thuman', '');
      row.appendChild(lab);
      row.appendChild(el('span', 'telapsed', '0s'));
      var pre = el('pre', 'tdraft', '');
      row.appendChild(pre);
      row._t0 = Date.now();
      push(row);
      startElapsed();
      r = toolDrafts[k] = { el: row, lab: lab, pre: pre };
    }
    r.lab.textContent = label;
    r.pre.textContent = draftTail(d.tail);
    scrollToBottom();
  }
  function dropDrafts() {
    Object.keys(toolDrafts).forEach(function (k) {
      var n = toolDrafts[k].el;
      if (n.parentNode) { n.parentNode.removeChild(n); }
    });
    toolDrafts = {};
  }

  // ag = agentOf(payload) (core.js): null for the main agent / old servers.
  function toolStart(name, args, callId, ag) {
    // The model stopped talking and started acting: seal the streaming bubble so
    // the text of this loop stays visible above the tool cards. The next delta
    // opens a fresh bubble. (pendingDelta covers a delta still waiting on its
    // animation frame — closeAssistant flushes it into this bubble.)
    // A WORKER's call never seals main's bubble: it would cut main mid-sentence.
    // A step that only THOUGHT is sealed too: left open, every later step's
    // reasoning piled into this one block above all the tool rows.
    if (!ag) { sealForTools(); dropDrafts(); }
    var isRead = !!READ_TOOLS[String(name)];
    var rowEl = makeToolRow(name, args);
    // main's calls: the uncut args/result can be fetched later (fullTextBtn)
    if (!ag && callId !== undefined && callId !== null && callId !== '') { rowEl.__cid = String(callId); }
    // a foreground run_command or task can be handed to the jobs registry mid-flight
    // (POST /api/tool/bg needs the tool-call id); the ticker offers it at 8s
    // main's calls only: /api/tool/bg cannot reach a worker's call, so a
    // worker row must not offer a Background button that can never work
    if ((String(name) === 'run_command' || String(name) === 'task') && callId && !ag) { rowEl._callId = String(callId); }
    var arr = state.openTools[String(name)] || (state.openTools[String(name)] = []);
    // ak: whose call this is — tool_end/tool_output match on it, so two agents
    // running the same tool never close each other's rows. id: the call id,
    // which tool_end echoes so the exact row closes
    var entry = { el: rowEl, done: false, group: null, args: args || {}, ak: ag ? ag.key : null, ag: null,
                  id: (callId !== undefined && callId !== null && callId !== '') ? String(callId) : null };
    arr.push(entry);
    // tally for the run recap pill; lazily start when the webview never saw
    // setBusy(true) (a run begun in another tab or by a direct API call)
    if (!state.runTools) { state.runTools = []; state.runStart = Date.now(); }
    state.runTools.push({ name: String(name), ok: null });
    var owner = null;
    if (ag) {
      owner = ensureAgentGroup(ag);
      entry.ag = owner;
      owner.n++;
      agActivity(owner, friendlyLine(name, args, true));
      agPaintHead(owner);
    }
    if (isRead) {
      var g = ensureReadGroup(owner);
      g.body.appendChild(rowEl);
      g.n++;
      var f = (args && args.path) || (args && args.pattern) || '';
      if (f) { g.files[String(f)] = 1; }
      var nf = Object.keys(g.files).length;
      g.label.textContent = '👁 exploring — ' + nf + ' file' + (nf === 1 ? '' : 's') +
        ' · ' + g.n + ' look' + (g.n > 1 ? 's' : '');
      entry.group = g;
      noteUnseen(false);
      scrollToBottom();
    } else if (owner) {
      owner.readGroup = null;
      owner.body.appendChild(rowEl);
      noteUnseen(false);
      scrollToBottom();
    } else {
      closeReadGroup();
      push(rowEl);
    }
    busyStatus();
    return entry;   // toolEnd() adopts this row when a result arrives without a start
  }

  // the newest still-open row of tool `name` owned by agent key ak (null = main)
  function findOpenTool(name, ak) {
    var arr = state.openTools[String(name)] || [];
    for (var i = arr.length - 1; i >= 0; i--) {
      if (!arr[i].done && (arr[i].ak || null) === (ak || null)) { return arr[i]; }
    }
    return null;
  }

  // a replayed result without the server's ok flag (older server)
  function resultOk(ok, text) {
    return typeof ok === 'boolean' ? ok : !/^\s*(PERMISSION DENIED|ERROR:)/.test(String(text || ''));
  }
  // the worker groups under a task row already show every report: the raw
  // '=== task N report ===' text stays one click away instead of in view
  function taskSummary(rowEl) {
    var sum = rowEl.querySelector('details.tres > summary');
    var ng = 0, sib = rowEl.nextElementSibling;
    while (sib && sib.classList && sib.classList.contains('aggroup')) { ng++; sib = sib.nextElementSibling; }
    if (sum && ng) {
      sum.textContent = (ng === 1 ? 'full report: in the worker card below' : 'full reports: in the ' + ng + ' worker cards below') +
        ' (here: raw text, may be shortened)';
    }
  }
  // how a finished call looks: mark, friendly line, folded result. Shared by
  // the live tool_end and the history replay (history.js), so a reload never
  // changes what a row says. mark: instead of ✔/✖ (a stopped call).
  function toolOutcome(rowEl, name, args, ok, text, mark) {
    name = String(name);
    rowEl.classList.remove('running');
    rowEl.classList.add(ok ? 'ok' : 'bad');
    rowEl.querySelector('.tmark').textContent = mark || (ok ? '✔' : '✖');
    var th = rowEl.querySelector('.thuman');
    var todo = ok && name === 'todo';
    if (ok && th) {
      // todo: the plan line once, here; the '1. [x] …' list is in the expander
      if (todo) { th.textContent = '🗒 ' + todoLine(todoItems(args, text)); }
      else { paintHuman(th, name, args, false); }   // MCP rows keep their badge
    }
    var det = el('details', 'tres');
    det.appendChild(el('summary', undefined, todo ? 'full list' :
      text.replace(/\s+/g, ' ').slice(0, 140) || (ok ? 'ok' : 'failed')));
    det.appendChild(el('pre', undefined, text));
    if (rowEl.__cid) { det.appendChild(fullTextBtn(rowEl, det)); }
    rowEl.appendChild(det);
    if (name === 'task') { taskSummary(rowEl); }
  }

  // The row shows a preview (the live tool_end carries 400 chars, a replayed
  // row 160, the args line 120): this button loads the whole call — every
  // argument and the full result — from GET /api/toolcall into the expander.
  // full arguments for reading: a string argument (a file body, a command) is
  // shown as the text it is, not as one JSON line full of \n escapes
  function argsText(a) {
    if (!a || typeof a !== 'object' || Array.isArray(a)) {
      try { return JSON.stringify(a, null, 2); } catch (e) { return String(a); }
    }
    return Object.keys(a).map(function (k) {
      var v = a[k];
      if (typeof v === 'string') { return v.indexOf('\n') >= 0 ? k + ':\n' + v.replace(/\n$/, '') + '\n' : k + ': ' + v; }
      var s; try { s = JSON.stringify(v, null, 2); } catch (e) { s = String(v); }
      return k + ': ' + s;
    }).join('\n');
  }
  // unfold/fold the complete arguments under a tool row. The row's own args
  // show at once; main's calls (__cid) are then refreshed from GET
  // /api/toolcall, since replayed rows only carry a shortened copy.
  function toggleArgs(rowEl) {
    var box = rowEl._argsBox;
    if (box && box.parentNode) { box.remove(); rowEl._argsBox = null; return; }
    box = el('div', 'targsfull');
    var pre = el('pre', 'tfull', argsText(rowEl._args === undefined ? {} : rowEl._args));
    box.appendChild(pre);
    var copy = el('button', 'tfullbtn', 'copy');
    copy.type = 'button';
    copy.addEventListener('click', function (ev) {
      ev.stopPropagation();
      var t = pre.textContent;
      var done = function () { copy.textContent = 'copied'; setTimeout(function () { copy.textContent = 'copy'; }, 1200); };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(t).then(done, function () { toast('copy failed', 'info'); });
      }
    });
    box.appendChild(copy);
    // right after the raw line, before stamps/buttons/result
    var raw = rowEl.querySelector('.traw');
    rowEl.insertBefore(box, raw ? raw.nextSibling : null);
    rowEl._argsBox = box;
    if (rowEl.__cid) {
      var u = API + '/api/toolcall?session=' + encodeURIComponent(state.chat) +
        '&id=' + encodeURIComponent(rowEl.__cid) +
        (rowEl.__mi !== undefined && rowEl.__mi !== null ? '&mi=' + encodeURIComponent(rowEl.__mi) : '');
      fetch(u).then(function (r) { return r.json(); }).then(function (j) {
        if (j && j.ok && j.args !== undefined) { pre.textContent = argsText(j.args); }
      }).catch(function () { /* the local copy stays */ });
    }
  }

  function fullTextBtn(rowEl, det) {
    var b = el('button', 'tfullbtn', '\u2922 full text');
    b.type = 'button';
    b.title = 'load the complete arguments and result of this call';
    b.addEventListener('click', function (ev) {
      ev.stopPropagation();
      if (b.disabled) { return; }
      b.disabled = true;
      b.textContent = 'loading\u2026';
      var u = API + '/api/toolcall?session=' + encodeURIComponent(state.chat) +
        '&id=' + encodeURIComponent(rowEl.__cid) +
        (rowEl.__mi !== undefined && rowEl.__mi !== null ? '&mi=' + encodeURIComponent(rowEl.__mi) : '');
      fetch(u).then(function (r) { return r.json(); }).then(function (j) {
        if (!j || !j.ok) { throw new Error((j && j.error) || 'not found'); }
        var a = argsText(j.args);
        var args = el('div', 'tfullsec');
        args.appendChild(el('div', 'tfulllab', 'arguments'));
        args.appendChild(el('pre', 'tfull', a));
        var res = el('div', 'tfullsec');
        res.appendChild(el('div', 'tfulllab', 'result \u00b7 ' + fmtTok(j.len || 0) + ' chars' +
          (j.done === false ? ' (still running)' : '')));
        res.appendChild(el('pre', 'tfull', String(j.result || '')));
        keepAnchor(det, function () {
          Array.prototype.forEach.call(det.querySelectorAll('pre'), function (p) { p.remove(); });
          det.insertBefore(args, b);
          det.insertBefore(res, b);
          det.open = true;
          b.remove();
        });
      }).catch(function (e) {
        b.disabled = false;
        b.textContent = '\u2922 full text';
        toast('full text unavailable: ' + (e && e.message ? e.message : e), 'info');
      });
    });
    return b;
  }

  function toolEnd(name, ok, result, extra, ag) {
    var arr = state.openTools[String(name)] || [];
    var ak = ag ? ag.key : null;
    var entry = null;
    // the call id (tool_end carries tool_start's id) pins the exact row: two
    // parallel calls of one tool no longer close in LIFO order
    var eid = (extra && extra.id !== undefined && extra.id !== null && extra.id !== '') ? String(extra.id) : null;
    if (eid) {
      // same id AND same agent first: two parallel workers may both emit
      // 'call_0'; id alone only when this end carries no agent stamp (the
      // task tool's own end arrives unstamped while its start was stamped)
      for (var j = arr.length - 1; j >= 0; j--) {
        if (!arr[j].done && arr[j].id === eid && (arr[j].ak || null) === ak) { entry = arr.splice(j, 1)[0]; break; }
      }
      for (var j2 = arr.length - 1; !entry && !ak && j2 >= 0; j2--) {
        if (!arr[j2].done && arr[j2].id === eid) { entry = arr.splice(j2, 1)[0]; break; }
      }
    }
    // no id (old server, replayed row) or no match: newest open row of this agent
    for (var i = arr.length - 1; !entry && i >= 0; i--) {
      if (!arr[i].done && (arr[i].ak || null) === ak) { entry = arr.splice(i, 1)[0]; break; }
    }
    if (!entry) {
      // result without a start event (the start was missed, e.g. a reconnect):
      // synthesize the row AND apply the outcome to it — returning here left
      // the row ticking in state.openTools, so the next real tool_end of this
      // name closed the synthetic row and the real one went stale
      entry = toolStart(name, { note: 'reconnected' }, eid || undefined, ag);
      if (!entry) { return; }
      // it is this call's row: take it out of the open list like a matched one
      // (toolStart may have created the array, so re-read it)
      var carr = state.openTools[String(name)] || [];
      var si = carr.indexOf(entry);
      if (si >= 0) { carr.splice(si, 1); }
      if (!ag && String(name) === 'task') { agAdopt(entry.el); }
    }
    entry.done = true;
    if (state.runTools) {
      for (var ti = state.runTools.length - 1; ti >= 0; ti--) {
        if (state.runTools[ti].name === String(name) && state.runTools[ti].ok === null) {
          state.runTools[ti].ok = !!ok; break;
        }
      }
    }
    keepCard(entry.el, function () {
      var tel = entry.el.querySelector('.telapsed');
      if (tel) { tel.remove(); }   // finished: the result duration speaks for itself
      var bgb = entry.el.querySelector('.tbgbtn');
      if (bgb) { bgb.remove(); }   // nothing left to background
      // live streamed output was a preview only: the full result renders below
      Array.prototype.forEach.call(entry.el.querySelectorAll('pre.tlive'), function (p) {
        p.parentNode.removeChild(p);
      });
      toolOutcome(entry.el, name, entry.args, !!ok, String(result || ''));
    });
    // read_image: the bytes ride to the MODEL via ctx.pending_attachments, not
    // through the tool_end event (serve.py sends name/ok/result only), so today
    // there is nothing to thumbnail beyond the path in the row. If the server
    // ever adds data_url/images to the tool_end payload, the image shows here.
    if (ok && String(name) === 'read_image') {
      var shots = [];
      if (extra && isRealDataUrl(extra.data_url)) {
        shots.push({ src: extra.data_url, name: (entry.args && entry.args.path) || 'image' });
      }
      Array.prototype.forEach.call((extra && extra.images) || [], function (p) {
        var du = dataUrlOf(p);
        if (isRealDataUrl(du)) { shots.push({ src: du, name: (p && p.name) || 'image' }); }
      });
      if (shots.length) { entry.el.appendChild(imageBlock(shots, null)); }
    }
    if (entry.group && !ok) {
      entry.group.fails++;
      entry.group.wrap.classList.add('hasfail');
    }
    if (entry.group) {
      var g2 = entry.group, nf = Object.keys(g2.files).length;
      g2.label.textContent = '👁 explored ' + nf + ' file' + (nf === 1 ? '' : 's') +
        ' · ' + g2.n + ' look' + (g2.n > 1 ? 's' : '') +
        (g2.fails ? ' · ' + g2.fails + ' failed' : '');
    }
    if (entry.ag) {
      if (!ok) { entry.ag.fails++; }
      agPaintHead(entry.ag);
    }
    busyStatus();
    scrollToBottom();
  }

  // ---------- agent attribution: who did what ----------
  // Every worker event carries agent {id, role, label, parent} (core.js
  // agentOf). A worker gets a coloured badge and ONE .aggroup per delegation
  // under the task row that spawned it: its tool rows, reads, info lines,
  // diffs and words go in there; main's bubble is never touched.
  // Focus mode shows only the group's head line; Gears expands it.
  // Hue: non-semantic theme colours only — red/green/yellow/orange already
  // mean bad/ok/warning. Ordered so neighbours differ most: the first workers
  // of a chat take slots 0,1,2,3… in order of first appearance (remembered in
  // sessionStorage, so a reload keeps every worker's colour); no storage ->
  // stable hash. The strip, the chat groups and the badges all read agColor.
  var AG_HUES = [['charts-blue', '#3794ff'], ['terminal-ansiMagenta', '#bc3fbc'],
    ['terminal-ansiCyan', '#11a8cd'], ['charts-purple', '#b180d7'],
    ['terminal-ansiBrightBlue', '#6c9ef8'], ['terminal-ansiBrightMagenta', '#d670d6'],
    ['terminal-ansiBrightCyan', '#29b8db']];
  var AG_CSTORE = 'godgpt.agcolors.v1';
  var agCMap = null;   // {chat: {key: slot}} — null until first use; false = no storage
  function agColorSlot(key) {
    var s = String(key || '');
    if (agCMap === null) {
      try { agCMap = JSON.parse(sessionStorage.getItem(AG_CSTORE) || '{}') || {}; } catch (e) { agCMap = false; }
      if (agCMap !== false && typeof agCMap !== 'object') { agCMap = {}; }
    }
    if (agCMap) {
      var cut = s.lastIndexOf('/');
      var chat = cut > 0 ? s.slice(0, cut) : '';
      var m = agCMap[chat] || (agCMap[chat] = {});
      if (typeof m[s] !== 'number') {
        m[s] = Object.keys(m).length % AG_HUES.length;   // next slot in appearance order
        try { sessionStorage.setItem(AG_CSTORE, JSON.stringify(agCMap)); } catch (e) { /* in-memory only */ }
      }
      return m[s] % AG_HUES.length;
    }
    var h = 0;
    for (var i = 0; i < s.length; i++) { h = (h * 31 + s.charCodeAt(i)) | 0; }
    return Math.abs(h) % AG_HUES.length;
  }
  function agColor(key) {
    var c = AG_HUES[agColorSlot(key)];
    return 'var(--vscode-' + c[0] + ', ' + c[1] + ')';
  }
  function agRec(ag) { return (ag && state.agents && state.agents[ag.key]) || {}; }
  function agRole(ag) { var r = agRec(ag); return String(ag.role || r.role || r.job || 'worker'); }
  // console prefix for a worker's line; '' for main
  function agTag(ag) { return ag ? '#' + ag.id + ' ' + agRole(ag) + ' ' : ''; }
  // glyph vocabulary shared with the Agents tab and the Board (board.js BD_STATUS)
  function agIcon(status) {
    return typeof bdStatus === 'function' ? bdStatus(status || 'running').icon : '\u25CF';
  }

  function agentBadge(ag) {
    var b = el('button', 'agbadge');
    b.type = 'button';
    b.setAttribute('data-agent', ag.key);
    b.style.setProperty('--ag', agColor(ag.key));
    var who = '#' + ag.id + ' ' + agRole(ag);
    b.appendChild(el('span', 'agbicon', agIcon(agRec(ag).status)));
    b.appendChild(el('span', 'agbname', who));
    b.setAttribute('aria-label', 'open worker ' + who + ' transcript');
    b.title = 'worker ' + who + (ag.label ? ' — ' + ag.label : '') + ' · click for its transcript';
    b.addEventListener('click', function (ev) {
      ev.stopPropagation();
      showTab('agents');
      openTranscript(String(ag.id), ag.chat);
    });
    return b;
  }

  // upsertAgent/fetchAgents (agents.js) call this: badge glyphs follow status
  // in place. key omitted = repaint every badge.
  function paintAgentBadges(key) {
    Array.prototype.forEach.call(document.querySelectorAll('.agbadge'), function (b) {
      var k = b.getAttribute('data-agent');
      if (key && k !== key) { return; }
      var r = (state.agents && state.agents[k]) || {};
      var ic = b.querySelector('.agbicon');
      var t = agIcon(r.status);
      if (ic && ic.textContent !== t) { ic.textContent = t; }
    });
    paintAgentStates(key);
  }

  // ---- a card's state: class st-<state> on .aggroup, word and time on its head
  var AG_STATES = ['running', 'done', 'failed', 'stopped', 'timeout', 'waiting'];
  // hub status -> one of them ('idle' = alive, waiting for work)
  function agStateOf(status) {
    if (status === 'idle') { return 'waiting'; }
    if (status === 'limit') { return 'timeout'; }   // out of steps: same warning colour, its own word
    return AG_STATES.indexOf(status) >= 0 ? status : 'failed';   // error, stuck
  }
  function agStateWord(status) {
    return agStateOf(status) === 'failed' ? 'failed' : (STATUS_WORD[status] || String(status));
  }
  // the hub record, if it is about THIS delegation: ids are reused after a
  // server restart, and an old card must not take a new worker's state
  function agOwnRec(g) {
    var r = agRec(g.ag);
    if (!r.status || (r.uid && g.ag.uid && String(r.uid) !== g.ag.uid)) { return null; }
    var s = agNum(r.started), e = agNum(r.ended);
    if (s !== null && s * 1000 > g.t0 + 3000) { return null; }
    if (e !== null && e * 1000 < g.t0 - 3000) { return null; }
    return r;
  }
  function agAsks(key) {   // an undecided approval / question card of this worker
    return Array.prototype.some.call(document.querySelectorAll('.approval:not(.resolved)'), function (c) {
      return c.__agKey === key;
    });
  }
  function agStateNow(g, r) {   // {st, word}
    var hs = r ? String(r.status) : '';
    if (g.done) {
      if (g.ok) { return { st: 'done', word: STATUS_WORD.done }; }
      if (g.ok === null || hs === 'stopped' || /^\s*\[(worker )?stopped/i.test(g.fin)) {
        return { st: 'stopped', word: STATUS_WORD.stopped };
      }
      if (hs === 'timeout' || /^\s*(\[|ERROR\b)[^\]\n]{0,80}(timed out|timeout)/i.test(g.fin)) {
        return { st: 'timeout', word: STATUS_WORD.timeout };
      }
      if (hs === 'limit') { return { st: agStateOf(hs), word: STATUS_WORD.limit }; }
      return { st: 'failed', word: 'failed' };
    }
    if (agAsks(g.ag.key)) { return { st: 'waiting', word: 'needs you' }; }
    if (hs) { return { st: agStateOf(hs), word: agStateWord(hs) }; }
    // no record: alive only while its events arrive in a live run (a replayed
    // card of a worker the server no longer knows is over)
    var st = g.live && state.busy ? 'running' : 'stopped';
    return { st: st, word: STATUS_WORD[st] };
  }
  function agPaintState(g) {
    var r = agOwnRec(g), now = agStateNow(g, r);
    if (g.st !== now.st) {
      if (g.st) { g.wrap.classList.remove('st-' + g.st); }
      g.st = now.st;
      g.wrap.classList.add('st-' + now.st);
    }
    if (g.word.textContent !== now.word) { g.word.textContent = now.word; }
    // elapsed: ticks on the shared agTick clock (agents.js) while it is alive
    var s = r ? agNum(r.started) : null, e = r ? agNum(r.ended) : null;
    var t0 = s !== null ? s * 1000 : g.t0;
    var t1 = e !== null ? e * 1000 : g.t1, txt = '';
    if (!g.done && (now.st === 'running' || now.st === 'waiting')) {
      g.time.setAttribute('data-elt0', String(t0));
      agTickStart();
      txt = fmtDur(Date.now() - t0);
    } else {
      g.time.removeAttribute('data-elt0');
      if (t1 && t1 >= t0) { txt = fmtDur(t1 - t0); }
    }
    if (g.time.textContent !== txt) { g.time.textContent = txt; }
  }
  // key omitted = every card
  function paintAgentStates(key) {
    Array.prototype.forEach.call(document.querySelectorAll('.aggroup'), function (w) {
      if (w.__g && (!key || w.getAttribute('data-agent') === key)) { agPaintState(w.__g); }
    });
  }

  function agGroups() { return state.agGroups || (state.agGroups = {}); }
  function setAgGroupOpen(w, open) {   // w = the .aggroup node
    // replayed texts not rendered yet (agTextShow): now, while still hidden
    if (open && w.__g) {
      Array.prototype.forEach.call(w.__g.body.querySelectorAll('.agtext, .aggrestext'), function (b) {
        if (b.__todo) { agTextPaint(b); }
      });
    }
    w.classList.toggle('open', !!open);
    var t = w.querySelector('.aggtoggle'), c = w.querySelector('.aggchev');
    if (t) { t.setAttribute('aria-expanded', open ? 'true' : 'false'); }
    if (c) { c.textContent = open ? '▾' : '▸'; }
  }
  function setAgGroupsOpen(open) {
    Array.prototype.forEach.call(document.querySelectorAll('.aggroup'), function (w) { setAgGroupOpen(w, open); });
  }

  // bring a worker's newest card to the top of the view, open. false = this
  // chat's log has none (the caller then opens the transcript instead).
  function jumpToWorker(key) {
    function mine(n) {
      return !!n.classList && n.classList.contains('aggroup') && n.getAttribute('data-agent') === key;
    }
    function find() {
      var all = Array.prototype.filter.call(log.querySelectorAll('.aggroup'), mine);
      return all.length ? all[all.length - 1] : null;
    }
    var w = find();
    if (!w && !logStash.some(mine)) { return false; }
    if (state.tab !== 'chat') { showTab('chat'); }
    while (!w && logStash.length) { showEarlierRows(); w = find(); }
    if (!w) { return false; }
    releaseStick();
    setAgGroupOpen(w, true);
    moveLog(w.getBoundingClientRect().top - log.getBoundingClientRect().top);
    var t = w.querySelector('.aggtoggle');
    if (t) { t.focus({ preventScroll: true }); }
    w.classList.remove('agflash');
    void w.offsetWidth;   // restart the animation on a second jump
    w.classList.add('agflash');
    clearTimeout(w.__flash);
    w.__flash = setTimeout(function () { w.classList.remove('agflash'); }, 1600);
    return true;
  }

  // where a new group goes: right after the open `task` row that spawned it
  // (the parent's own task row for nested workers), after any sibling groups
  function agAnchor(ag) {
    var arr = state.openTools.task || [];
    var par = ag.parent;
    var pk = (par === null || par === undefined || par === '' || String(par) === 'main') ? null : agKey(ag.chat, par);
    var any = null;
    for (var i = arr.length - 1; i >= 0; i--) {
      if (arr[i].done || !arr[i].el.isConnected) { continue; }
      if ((arr[i].ak || null) === pk) { return arr[i].el; }
      if (!any) { any = arr[i].el; }
    }
    return any;
  }

  function agActivity(g, t) {
    if (g.done) { return; }
    t = String(t || '').replace(/\s+/g, ' ').trim();
    if (t.length > 90) { t = t.slice(0, 90) + '…'; }
    if (g.act.textContent !== t) { g.act.textContent = t; }
  }
  function agPaintHead(g) {
    // only the failed part is red: a worker that finished well may have a
    // failed call or two
    var sig = g.n + '/' + g.fails;
    if (g.cntSig !== sig) {
      g.cntSig = sig;
      clear(g.cnt);
      if (g.n) { g.cnt.appendChild(el('span', 'aggn', g.n + ' tool' + (g.n === 1 ? '' : 's') + (g.fails ? ' · ' : ''))); }
      if (g.fails) { g.cnt.appendChild(el('span', 'aggfail', g.fails + ' failed')); }
    }
    g.wrap.classList.toggle('hasfail', g.fails > 0);
    // the badge says the role already: 'researcher: audit …' shows as 'audit …'
    var lab = String(agRec(g.ag).label || g.ag.label || ''), role = agRole(g.ag), show = lab;
    if (lab.toLowerCase().indexOf(role.toLowerCase() + ':') === 0) { show = lab.slice(role.length + 1).trim() || lab; }
    if (lab && g.job.textContent !== show) { g.job.textContent = show; }
    if (lab && g.job.title !== lab) { g.job.title = lab; }
    agPaintState(g);
  }

  // set only while history.js replays /api/history `workers`:
  // {before: node|null, ts: epoch seconds of the replayed event, 0 = unknown}
  var agReplaySlot = null;
  // live and replay both keep one delegation's groups in worker-id order
  // (first-event order differs: parallel threads, and deltas aren't logged)
  function agIdAfter(node, ag) {
    if (!node || !node.classList || !node.classList.contains('aggroup')) { return false; }
    var a = Number(node.getAttribute('data-agid')), b = Number(ag.id);
    return isFinite(a) && isFinite(b) && a > b;
  }
  // Which worker a group belongs to. Hub ids restart at 1 with the server, so
  // chat/id alone can name two workers in one log; uid is unique per worker
  // (role + label covers events logged before the server sent one).
  function agFp(ag) { return ag.uid || (String(ag.role || '') + '|' + String(ag.label || '')); }

  // close the group of a worker that never sent agent_final (killed by a
  // server restart, or logged by a server that skipped it on stop/error)
  function agAbandon(g) {
    if (!g || g.done) { return; }
    g.done = true;
    g.ok = null;   // neither ok nor failed: it never said
    g.wrap.classList.add('final', 'agbad');
    g.act.textContent = '■ ended without a report';
    g.tog.title = 'this worker never reported — stopped, crashed, or the server restarted';
    agPaintState(g);
  }

  // one group per worker per delegation: reused until its agent_final, and
  // rebuilt when the log was cleared (chat switch / new session)
  function ensureAgentGroup(ag) {
    var all = agGroups();
    var g = all[ag.key];
    if (g && g.wrap.isConnected && g.fp === agFp(ag)) {
      if (!g.live && !agReplaySlot) { g.live = true; agPaintState(g); }   // replayed, and still talking
      return g;
    }
    // same id, different worker: without this the new worker's events land in
    // the old card, far up the log, and its own task row shows one card fewer
    if (g && g.wrap.isConnected) { agAbandon(g); }
    delete all[ag.key];
    var wrap = el('div', 'aggroup' + (state.gears ? ' open' : ''));
    wrap.setAttribute('data-agent', ag.key);
    wrap.setAttribute('data-agid', String(ag.id));
    wrap.style.setProperty('--ag', agColor(ag.key));
    // chevron | badge | toggle (job, activity, count) | state word | elapsed
    var head = el('div', 'aggh');
    var chev = el('span', 'aggchev', state.gears ? '▾' : '▸');
    chev.setAttribute('aria-hidden', 'true');
    head.appendChild(chev);
    head.appendChild(agentBadge(ag));
    var tog = el('button', 'aggtoggle');
    tog.type = 'button';
    tog.title = 'show / hide this worker\u2019s steps (Gears shows them all)';
    var job = el('span', 'aggjob', '');
    var act = el('span', 'aggact', '');
    var cnt = el('span', 'aggcount', '');
    tog.appendChild(job);
    tog.appendChild(act);
    tog.appendChild(cnt);
    head.appendChild(tog);
    var word = el('span', 'aggstate', '');
    var time = el('span', 'aggtime', '');
    time.title = 'elapsed time';
    head.appendChild(word);
    head.appendChild(time);
    var body = el('div', 'aggbody');
    wrap.appendChild(head);
    wrap.appendChild(body);
    g = { ag: ag, wrap: wrap, head: head, body: body, tog: tog, job: job, act: act, cnt: cnt,
          fp: agFp(ag), word: word, time: time, st: '',
          // live: seen on the stream, not only in replayed history. ok / fin /
          // t1: outcome, text and time of its agent_final
          live: !agReplaySlot, ok: null, fin: '',
          t0: (agReplaySlot && agReplaySlot.ts * 1000) || Date.now(), t1: 0,
          n: 0, fails: 0, readGroup: null, blank: '', done: false };
    wrap.__g = g;
    tog.setAttribute('aria-expanded', state.gears ? 'true' : 'false');
    // the whole head line is the toggle (the badge keeps its own click). The
    // button inside carries focus, Enter/Space and aria-expanded; its click
    // bubbles up to here.
    head.addEventListener('click', function (ev) {
      if (ev.detail && window.getSelection && String(window.getSelection())) { return; }   // selecting text
      keepAnchor(head, function () { setAgGroupOpen(wrap, !wrap.classList.contains('open')); });
    });
    agActivity(g, 'starting…');
    agPaintHead(g);
    if (agReplaySlot) {
      // history.js replay: land at the slot it computed (after the row that
      // delegated); no push bookkeeping, no live task-row anchoring
      agPlace(wrap, ag, agReplaySlot.before);
      agLinkGroup(wrap);
      all[ag.key] = g;
      return g;
    }
    push(wrap);   // stick/unseen bookkeeping, then move it under its task row
    var anchor = agAnchor(ag);
    if (anchor && anchor.parentNode) {
      var after = anchor;
      while (after.nextSibling && after.nextSibling.classList &&
             after.nextSibling.classList.contains('aggroup') &&
             !agIdAfter(after.nextSibling, ag)) { after = after.nextSibling; }
      anchor.parentNode.insertBefore(wrap, after.nextSibling);
    }
    agLinkGroup(wrap);
    all[ag.key] = g;
    return g;
  }

  // A group sitting right after the task row that delegated it (sibling groups
  // in between are fine) reads as one unit with it: .aglinked indents it under
  // a thin connector from that row, which is marked .agtaskrow.
  function agIsTaskRow(n) {
    if (!n || !n.classList || !n.classList.contains('toolrow')) { return false; }
    var nm = n.querySelector('.tname');
    return !!nm && nm.textContent === 'task';
  }
  function agLinkGroup(wrap) {
    var p = wrap.previousElementSibling;
    while (p && p.classList.contains('aggroup')) { p = p.previousElementSibling; }
    var linked = agIsTaskRow(p);
    wrap.classList.toggle('aglinked', linked);
    if (linked) { p.classList.add('agtaskrow'); }
  }

  // put a group before bef (null = the log's end), in worker-id order
  function agPlace(wrap, ag, bef) {
    if (bef === wrap) { bef = wrap.nextSibling; }
    if (wrap.parentNode) { wrap.parentNode.removeChild(wrap); }
    if (!(bef && bef.parentNode === log)) { bef = null; }
    var prev = bef ? bef.previousSibling : log.lastChild;
    while (prev && agIdAfter(prev, ag)) { bef = prev; prev = prev.previousSibling; }
    log.insertBefore(wrap, bef);
  }
  // A task row made at its END because the start was missed (toolEnd): it goes
  // above the groups that no task row owns yet, not below them.
  function agAdopt(rowEl) {
    var top = null, n;
    for (n = rowEl.previousElementSibling; n; n = n.previousElementSibling) {
      if (n.classList.contains('aggroup')) { if (!n.classList.contains('aglinked')) { top = n; } }
      else if (n.classList.contains('msg') || agIsTaskRow(n)) { break; }
    }
    if (!top) { return; }
    log.insertBefore(rowEl, top);
    for (n = rowEl.nextElementSibling; n && n.classList.contains('aggroup'); n = n.nextElementSibling) { agLinkGroup(n); }
  }

  // A worker's words: one .agtext block per stretch between its rows, always
  // shown in an open card. Its reasoning (.agthink) is gears-only.
  var AG_TEXT_CAP = 100000;   // chars of one block; the rest is counted, not shown
  var AG_THINK_CAP = 4000;    // reasoning keeps its tail
  // the newest row of a card, hidden reasoning aside: it never splits a text
  function agLastRow(g) {
    var n = g.body.lastChild;
    while (n && n.classList && n.classList.contains('agthink')) { n = n.previousSibling; }
    return n;
  }
  // node.__raw (markdown source) -> node; .agmd = rendered, else plain text
  function agTextPaint(b) {
    var md = !!window.mdRender;
    b.__todo = false;
    // true: a worker may repeat text from a hostile page, no remote image loads
    if (md) { try { window.mdRender(b.__raw, b, true); } catch (e) { md = false; } }
    if (!md) { b.textContent = b.__raw; }
    b.classList.toggle('agmd', md);
    if (b.__cut) { b.appendChild(el('div', 'agtextcut', agCutNote(b.__cut))); }
  }
  function agCutNote(n) { return '… ' + n + ' more characters not shown'; }
  // characters missing from t when the server says it had len (it counts code points)
  function agLost(t, len) {
    len = Number(len) || 0;
    return len > 0 ? Math.max(0, len - Array.from(t).length) : 0;
  }
  // Replay into a closed card: the markdown waits until the card is opened
  // (setAgGroupOpen) or until a small slice of idle time gets to it, so a chat
  // with many long reports does not freeze the page. Hidden: no row moves.
  var agLater = [], agLaterTimer = 0;
  function agTextShow(g, b) {
    if (!agReplaySlot || g.wrap.classList.contains('open')) { agTextPaint(b); return; }
    b.textContent = b.__raw;
    b.classList.remove('agmd');
    if (!b.__todo) { b.__todo = true; agLater.push(b); }
    if (!agLaterTimer) { agLaterTimer = setTimeout(agLaterPass, 500); }
  }
  function agLaterPass() {
    var t0 = performance.now();
    agLaterTimer = 0;
    while (agLater.length && performance.now() - t0 < 8) {
      var b = agLater.shift();
      if (b.__todo && b.isConnected) { agTextPaint(b); }   // else: painted, or not in the log (opening it paints)
    }
    if (agLater.length) { agLaterTimer = setTimeout(agLaterPass, 30); }
  }
  // Live text is rendered in passes, not per token: one timer for all cards,
  // and a pass that took long pushes the next one back (about 5% of the time).
  var agTextQ = [], agTextTimer = 0, agTextWait = 400;
  function agTextPass() {
    var q = agTextQ, t0 = performance.now();
    agTextQ = [];
    agTextTimer = 0;
    q.forEach(agTextPaint);
    agTextWait = Math.max(400, 20 * (performance.now() - t0));
    scrollToBottom();
  }
  // the start of a message as one plain line, for the card's head
  function agTextLine(raw) {
    return raw.slice(0, 300).replace(/^\s*(#{1,6}|>|[-*+])\s+/gm, '').replace(/\*\*|`+/g, '');
  }
  // len: the text's real size when the server cut it for the replay (0 = whole)
  function agentText(ag, t, reasoning, len) {
    if (!t) { return; }
    t = String(t);
    var g = ensureAgentGroup(ag), b = agLastRow(g);
    // the last row is a text block: it goes on (unless its end is missing)
    var open = !!b && b.__raw !== undefined && !b.__short;
    if (reasoning) {
      // inside an open read group, so it does not end the group either: the
      // server logs no reasoning, and a reload must group the reads the same
      var host = g.readGroup ? g.readGroup.body : g.body, k = host.lastChild;
      if (!k || !k.classList.contains('agthink')) {
        k = el('div', 'agtext agthink', '');
        host.appendChild(k);
      }
      var s = k.textContent + t;
      if (s.length > AG_THINK_CAP) { s = '…' + s.slice(s.length - AG_THINK_CAP + 1); }
      k.textContent = s;
      if (!open) { agActivity(g, '💭 thinking…'); }   // a message on the head stays
      scrollToBottom();
      return;
    }
    // a saved text that is not whole ends with a note of the server's own
    // (serve.py _wtext_more): it becomes our one note
    var own = agReplaySlot ? /\n\n\[… (\d+) more characters, not (kept|loaded)\]$/.exec(t) : null;
    var lost = own ? Number(own[1]) : agLost(t, len);
    if (own) { t = t.slice(0, own.index); }
    t = g.blank + t;
    g.blank = '';
    if (!open) {
      if (!t.trim()) { g.blank = t; return; }   // blank text opens no block
      b = el('div', 'agtext', '');
      b.__raw = '';
      b.__cut = 0;
      g.readGroup = null;
      g.body.appendChild(b);
      noteUnseen(false);
    }
    var add = t.slice(0, AG_TEXT_CAP - b.__raw.length);
    b.__raw += add;
    b.__cut += t.length - add.length + lost;
    if (lost && (!own || own[2] === 'loaded')) { b.__short = true; }   // cut for this reply only
    if (agReplaySlot) { agTextShow(g, b); }
    else {
      if (!b.classList.contains('agmd')) { b.textContent = b.__raw.trim(); }   // until the first pass
      var note = add ? null : b.querySelector('.agtextcut');
      if (note) { note.textContent = agCutNote(b.__cut); }
      else if (agTextQ.indexOf(b) < 0) { agTextQ.push(b); }
      if (agTextQ.length && !agTextTimer) { agTextTimer = setTimeout(agTextPass, agTextWait); }
    }
    agActivity(g, '✍ ' + agTextLine(b.__raw));
    scrollToBottom();
  }

  function agentInfo(ag, text, cls) {
    var g = ensureAgentGroup(ag);
    var r = el('div', 'line ' + (cls || 'info'), String(text || ''));
    if (INTERNAL_RE.test(String(text))) { r.classList.add('gearline'); }
    g.readGroup = null;
    g.body.appendChild(r);
    agActivity(g, (cls === 'err' ? '✖ ' : '') + text);
    scrollToBottom();
  }

  // diff.js renders the card into the log; move it into the worker's group
  function agentDiff(ag, path, text) {
    var g = ensureAgentGroup(ag);
    diffCard(path, text);
    var cards = log.querySelectorAll(':scope > .diffcard');
    var c = cards.length ? cards[cards.length - 1] : null;
    if (c) { g.readGroup = null; g.body.appendChild(c); }
    agActivity(g, '✎ ' + path);
  }

  // agent_final: ✓/✖ + one-line excerpt on the head, full text one click away.
  // The group closes; the next delegation of the same worker opens a new one.
  // len: the report's real size when the server cut the text (0 = whole)
  function agentFinal(ag, text, ok, model, len) {
    var g = ensureAgentGroup(ag);
    var t = String(text || '');
    var one = agTextLine(t).replace(/\s+/g, ' ').trim();
    if (one.length > 100) { one = one.slice(0, 100) + '…'; }
    var headText = (ok ? '✓ ' : '✖ ') + (one || (ok ? 'done' : 'failed'));
    if (model) { headText += ' · ' + model; }
    g.act.textContent = headText;
    g.done = true;
    g.ok = !!ok;
    g.fin = t;
    g.t1 = agReplaySlot ? agReplaySlot.ts * 1000 : Date.now();
    g.wrap.classList.add('final', ok ? 'agok' : 'agbad');
    if (t) {
      // the full result leads the body: one click on the head shows it (no
      // extra '▸ result' line under the head)
      var res = el('div', 'aggrestext' + (ok ? '' : ' bad'), t);
      var more = agLost(t, len);
      if (ok) { res.__raw = t; res.__cut = more; agTextShow(g, res); }   // an error text stays as it came
      else if (more) { res.appendChild(el('div', 'agtextcut', agCutNote(more))); }
      res.setAttribute('role', 'note');
      res.setAttribute('aria-label', ok ? 'result' : 'result (failed)');
      // the answer was streamed too: that last block goes when the result holds
      // it, or is its cut start (serve.py _same_report: the saved log's rule).
      // A failed worker's result is an error text: only the very same text goes.
      var last = agLastRow(g), flat = function (s) { return String(s || '').replace(/\s+/g, ' ').trim(); };
      var said = last && last.__raw ? flat(last.__raw) : '', whole = flat(t);
      var same = ok ? whole.indexOf(said) >= 0 || (more && whole && said.indexOf(whole) === 0) : said === whole;
      var dup = said && !last.__short && same ? last : null;
      // it goes in above the steps: someone reading those in the open card
      // keeps their line
      var lead = function () {
        g.body.insertBefore(res, g.body.firstChild);
        if (dup) { g.body.removeChild(dup); }
      };
      var at = agReplaySlot || refreshStick() ? null : agReadRow(g);
      if (at && at === dup) {   // reading that very text: follow it to the top
        var y = dup.getBoundingClientRect().top;
        lead();
        moveLog(res.getBoundingClientRect().top - y);
      } else if (at) { keepPlace(at, lead); } else { lead(); }
      g.tog.title = 'show / hide this worker\u2019s result and steps (Gears shows them all)';
    }
    agPaintHead(g);
    delete agGroups()[ag.key];
    noteUnseen(!ok);
    scrollToBottom();
  }
  // the first row of an open card's body that is on screen, else null
  function agReadRow(g) {
    if (state.tab !== 'chat') { return null; }
    var box = log.getBoundingClientRect(), hd = g.head.getBoundingClientRect();
    var top = Math.max(box.top, hd.bottom);
    for (var n = g.body.firstElementChild; n; n = n.nextElementSibling) {
      var r = n.getBoundingClientRect();
      if (r.height && r.bottom > top) { return r.top < box.bottom ? n : null; }
    }
    return null;
  }

  // approval / ask card header: the asking worker's badge leads the line
  function agCardHead(card, ag, text) {
    var head = el('div', 'aphead');
    // text: a string, or a ready node (the approval question carries a code span)
    var body = (text && text.nodeType) ? text : document.createTextNode(String(text));
    if (ag) {
      card.classList.add('fromagent');
      card.__agKey = ag.key;   // its worker's card reads 'needs you' meanwhile (agAsks)
      card.style.setProperty('--ag', agColor(ag.key));
      head.appendChild(agentBadge(ag));
      head.appendChild(document.createTextNode(' '));
    }
    head.appendChild(body);
    card.appendChild(head);
  }

  // ---------- run recap: Claude Code's "✻ Worked for 1m 04s" pill ----------
  // Aggregates the run's tool calls into one collapsed line, the way Claude
  // Code hides the whole tool trail behind a single summary. Clicking it (or
  // Ctrl+O anywhere) expands/collapses every detail block in the log.
  function fmtDur(ms) {
    var s = Math.max(0, Math.round(ms / 1000));
    if (s < 60) { return s + 's'; }
    var m = Math.floor(s / 60);
    if (m < 60) { return m + 'm ' + ('0' + (s % 60)).slice(-2) + 's'; }
    return Math.floor(m / 60) + 'h ' + ('0' + (m % 60)).slice(-2) + 'm';
  }

  function toggleAllDetails(open) {
    Array.prototype.forEach.call(document.querySelectorAll('.readgroup'), function (g) {
      g.classList.toggle('open', open);
    });
    setAgGroupsOpen(open);
    Array.prototype.forEach.call(document.querySelectorAll('details.tres, details.diffdet'), function (d) {
      d.open = open;
    });
  }

  function workSummary(secsOpt) {
    var calls = state.runTools || [];
    state.runTools = null;
    if (!calls.length) { return; }
    var counts = {}, order = [];
    calls.forEach(function (c) {
      var verb = (FRIENDLY[c.name] || ['⚙', c.name])[1];
      if (!(verb in counts)) { counts[verb] = 0; order.push(verb); }
      counts[verb]++;
    });
    var secs = (typeof secsOpt === 'number' && isFinite(secsOpt)) ? secsOpt
      : (state.runStart ? (Date.now() - state.runStart) / 1000 : 0);
    var dur = fmtDur(secs * 1000);
    var card = el('div', 'worksum');
    card.title = 'click to expand / collapse every tool detail (Ctrl+O)';
    card.appendChild(el('span', 'wshead', '✻ Worked for ' + dur));
    var parts = order.slice(0, 5).map(function (v) { return v + ' ' + counts[v] + '×'; });
    if (order.length > 5) { parts.push('+'); }
    card.appendChild(el('span', 'wsbreak', parts.join(' · ')));
    card.addEventListener('click', function () {
      keepAnchor(card, function () {
        var open = !card.classList.contains('open');
        card.classList.toggle('open', open);
        toggleAllDetails(open);
      });
    });
    makeClickable(card);
    push(card);
  }

  var SHORTCUTS = [
    ['Enter', 'send (queues when the agent is busy)'],
    ['Shift+Enter', 'newline'],
    ['Ctrl+Enter', 'Steer: interrupt the run, your message goes next'],
    ['Esc', 'stop the run / close the History panel'],
    ['Tab', 'complete a /slash command in the composer'],
    ['Ctrl+O', 'expand / collapse every tool detail (gears)'],
    ['Y / A / N', 'Allow / Always / Deny the pending approval card'],
    ['?', 'this list'],
    ['Alt+1…7', 'switch tabs'],
    ['paste', 'attach an image to your next message']
  ];
  var scOverlay = null;
  function showShortcuts() {
    if (scOverlay) { scOverlay.remove(); scOverlay = null; return; }
    scOverlay = el('div', 'scrim');
    var box = el('div', 'scbox');
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-modal', 'true');
    box.setAttribute('aria-label', 'Keyboard shortcuts');
    box.appendChild(el('div', 'sctitle', 'Keyboard'));
    SHORTCUTS.forEach(function (r) {
      var rowEl = el('div', 'scrow');
      rowEl.appendChild(el('kbd', undefined, r[0]));
      rowEl.appendChild(el('span', undefined, r[1]));
      box.appendChild(rowEl);
    });
    var close = el('button', 'hbtn', 'close');
    close.addEventListener('click', function () { scOverlay.remove(); scOverlay = null; });
    box.appendChild(close);
    scOverlay.appendChild(box);
    scOverlay.addEventListener('click', function (ev) {
      if (ev.target === scOverlay) { scOverlay.remove(); scOverlay = null; }
    });
    document.body.appendChild(scOverlay);
    close.focus();   // dialog opens with focus on its dismiss control
  }

  document.addEventListener('keydown', function (e) {
    // Esc: close the image lightbox first, then the shortcuts overlay;
    // otherwise stop the run when focus is NOT in a text field (the composer
    // keeps its own Esc handler, so Esc always stops — matching the Stop
    // button's promise).
    if (e.key === 'Escape') {
      if (lbOverlay) { closeLightbox(); return; }
      if (scOverlay) { scOverlay.remove(); scOverlay = null; return; }
      // the History dialog (history.js) owns Esc while open: it closes the
      // dialog and marks the event consumed — never also stop the run
      if (e.defaultPrevented || (typeof histPanel !== 'undefined' && !histPanel.hidden)) { return; }
      var tag0 = ((document.activeElement || {}).tagName || '').toLowerCase();
      if (tag0 !== 'textarea' && tag0 !== 'input' && tag0 !== 'select' && state.busy) {
        e.preventDefault();
        requestStop();
        return;
      }
    }
    // Claude Code's ctrl+O: show/hide the whole tool trail
    if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && String(e.key).toLowerCase() === 'o') {
      e.preventDefault();
      var anyClosed = document.querySelector('.readgroup:not(.open), .aggroup:not(.open), details.tres:not([open])');
      keepView(function () { toggleAllDetails(!!anyClosed); });
      return;
    }
    // "?" outside a text field: the shortcuts cheat-sheet (discoverability —
    // every hotkey is real but invisible otherwise)
    if (!e.ctrlKey && !e.metaKey && !e.altKey && e.key === '?') {
      var tag2 = ((document.activeElement || {}).tagName || '').toLowerCase();
      if (tag2 !== 'textarea' && tag2 !== 'input' && tag2 !== 'select') {
        e.preventDefault();
        showShortcuts();
        return;
      }
    }
    // Y/A/N decide the pending approval card (Claude Code muscle memory) —
    // only while focus is NOT in a text field, so typing is never hijacked
    if (!e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey) {
      var tag = ((document.activeElement || {}).tagName || '').toLowerCase();
      if (tag === 'textarea' || tag === 'input' || tag === 'select') { return; }
      var k = String(e.key).toLowerCase();
      var want = k === 'y' ? 'yes' : k === 'a' ? 'all' : k === 'n' ? 'no' : null;
      if (!want) { return; }
      var open = null;
      Array.prototype.forEach.call(document.querySelectorAll('.approval:not(.resolved):not(.askcard)'), function (c) {
        if (!open) { open = c; }   // the oldest pending card wins
      });
      if (!open) { return; }
      var btn = open.querySelector('.apbtn[data-k="' + want + '"]');
      if (btn && !btn.disabled) { e.preventDefault(); btn.click(); }
    }
  });


  // the approval question in the future tense (nothing has run yet), the
  // command / path in a code span: 'Run: `npm test`?', 'Edit `app.py`?'
  function apQuestion(name, args) {
    args = args || {};
    var q = el('span', 'apq');
    function txt(s) { q.appendChild(document.createTextNode(s)); }
    function code(s) {
      s = String(s).replace(/\s+/g, ' ');
      if (s.length > 200) { s = s.slice(0, 200) + '…'; }
      q.appendChild(el('code', 'apcmd', s));
    }
    var n = String(name || '?');
    var p = args.path ? String(args.path) : '';
    if (n === 'run_command' && args.command) { txt('Run: '); code(args.command); txt('?'); }
    else if (n === 'write_file' && p) { txt('Write '); code(p); txt('?'); }
    else if (n === 'edit_file' && p) { txt('Edit '); code(p); txt('?'); }
    else if (n === 'git_commit') {
      txt('Commit'); if (args.message) { txt(' '); code(String(args.message).split('\n')[0]); } txt('?');
    } else if (n === 'git_push') { txt('Push to the remote?'); }
    else if (n === 'media') { txt('Generate media?'); }
    else if (n === 'task') {
      var nt = Array.isArray(args.tasks) ? args.tasks.length : 0;
      txt('Delegate ' + (nt ? nt + ' task' + (nt === 1 ? '' : 's') : 'work') + ' to workers?');
    } else {
      txt('Use '); code(n);
      var w = p || args.url || args.pattern || '';
      if (w) { txt(' on '); code(w); }
      txt('?');
    }
    return q;
  }

  // the still-open tool row this approval gates: same tool, same agent, same
  // args (oldest first: a batch executes in order); else the oldest open one
  function apFindRow(req, ag) {
    var arr = state.openTools[String(req.name)] || [];
    var ak = ag ? ag.key : null;
    var want = null, first = null;
    try { want = JSON.stringify(req.args || {}); } catch (e) { want = null; }
    for (var i = 0; i < arr.length; i++) {
      var en = arr[i];
      if (en.done || (en.ak || null) !== ak) { continue; }
      if (!first) { first = en; }
      var got = null;
      try { got = JSON.stringify(en.args || {}); } catch (e2) { got = null; }
      if (want !== null && got === want) { return en.el; }
    }
    return first ? first.el : null;
  }

  // what a decision means. 'all' allows the tool for the session; run_command
  // only its run:<prefix>, and a chained/piped/redirected command, or one whose
  // first word holds a '=' (NAME=value cmd), just once (same as agent.py _cmd_prefix)
  function apWord(card, decision) {
    var n = card.__apName || 'this tool';
    if (decision === 'yes') { return 'allowed'; }
    if (decision === 'all') {
      if (n === 'run_command') {
        var cmd = card.__apCmd || '';
        if (/[;|&<>({`\r\n]/.test(cmd)) { return 'allowed once (chained commands are always asked)'; }
        var pre = cmd.trim().split(/\s+/)[0] || '';
        if (pre.indexOf('=') >= 0) { return 'allowed once (name=value commands are always asked)'; }
        if (!pre) { return 'allowed once'; }
        n = 'run:' + pre;
      }
      return 'always allowed for ' + n + ' this session';
    }
    if (decision === 'no') { return 'denied'; }
    return 'already decided';
  }

  // a decided card shrinks to ONE line inside the tool row it gated (above
  // the result); with no row it collapses in place. good: true ✔ / false ✖ /
  // null neutral. The line is not .approval: the unseen pill (core.js) must
  // not escalate on a card that is already decided.
  function apResolve(card, text, good) {
    if (card.__apDone) { return; }
    card.__apDone = true;
    var hd = card.querySelector('.aphead');
    var q = hd ? hd.textContent.replace(/\s+/g, ' ').trim() : '';
    var row = card.__apRow;
    var inRow = !!(row && row.isConnected);
    var ln = el('div', 'apline ' + (good === true ? 'ok' : good === false ? 'bad' : 'na'),
      (good === true ? '✔ ' : good === false ? '✖ ' : '• ') + (inRow || !q ? '' : q + ' → ') + text);
    ln.title = q;
    if (inRow) {
      row.insertBefore(ln, row.querySelector('details.tres'));   // null -> append
      if (card.parentNode) { card.parentNode.removeChild(card); }
    } else if (card.parentNode) {
      card.parentNode.replaceChild(ln, card);
    }
  }

  function approvalCard(req, ag) {
    var card = el('div', 'approval');
    card.title = 'Y = allow · A = always · N = deny (click outside the text box first)';
    card.__apName = String(req.name || '?');
    card.__apCmd = String((req.args && req.args.command) || '');
    // a worker's request names the worker: '#3 builder asks: Run: `…`?'
    var q = apQuestion(req.name, req.args);
    if (ag) { q.insertBefore(document.createTextNode('asks: '), q.firstChild); }
    agCardHead(card, ag, q);
    var rawHead = el('div', 'aphead gearline', 'Allow tool: ' + String(req.name || '?') + ' ?');
    card.appendChild(rawHead);
    // review-first: when the server sent a preview diff (file edits), show
    // the actual change; raw JSON moves to a collapsed fallback
    if (req.diff) {
      var lines = String(req.diff).split('\n').length;
      if (lines > 40) {
        // a huge diff must not push the Allow/Deny buttons off-screen
        var dd = el('details', 'apdiff');
        dd.open = true;   // show it, but the user can fold it away
        dd.appendChild(el('summary', undefined,
          'proposed change (' + lines + ' lines)'));
        dd.appendChild(diffBody(req.diff));
        card.appendChild(dd);
      } else {
        card.appendChild(diffBody(req.diff));
      }
    }
    var args;
    try { args = JSON.stringify(req.args, null, 2); } catch (e) { args = String(req.args); }
    var argsBox = el('pre', 'apargs', args);
    if (req.diff) {
      var ad = el('details', 'apdiff');
      ad.appendChild(el('summary', undefined, 'raw arguments'));
      ad.appendChild(argsBox);
      card.appendChild(ad);
    } else {
      card.appendChild(argsBox);
    }
    var btns = el('div', 'apbtns');
    var choice = el('span', 'apchoice', '');
    card.__apId = req.id;   // closeApprovalCards() matches by this
    var buttons = [['Allow', 'yes', 'primary'], ['Always', 'all', ''], ['Deny', 'no', 'danger']];
    if (req.diff) {
      // review BEFORE applying: the reviewer chat audits the proposed diff
      // text itself (it is not on disk yet), verdict before you decide
      var rbtn = el('button', 'revbtn', '🔍 Review first');
      rbtn.title = 'Open a read-only reviewer chat and have it audit this change before you allow it';
      rbtn.addEventListener('click', function () {
        reviewDiff(String((req.args && req.args.path) || 'change'), String(req.diff));
      });
      btns.appendChild(rbtn);
    }
    buttons.forEach(function (b) {
      var btn = el('button', 'apbtn ' + b[2], b[0]);
      function decide() {
        if (card.classList.contains('resolved')) { return; }
        // disable NOW: two fast clicks would otherwise fire two POSTs and the
        // server acts on the first decision while the card shows the second
        var all = btns.querySelectorAll('button');
        Array.prototype.forEach.call(all, function (x) { x.disabled = true; });
        post('/api/approve', { id: req.id, decision: b[1], session: state.chat }).then(function (r) {
          if (r.status === 409) {   // another window (or the timeout) was first
            closeApprovalCards(req.id, 'answered'); return;
          }
          if (!r.ok) {
            Array.prototype.forEach.call(all, function (x) { x.disabled = false; });
            line('approval failed: HTTP ' + r.status, 'err');
            toast('approval failed: HTTP ' + r.status + ' — the agent is blocked', 'bad'); return;
          }
          card.classList.add('resolved');
          var word = apWord(card, b[1]);
          cons('approval ' + String(req.name || '?') + ' → ' + word, 'info');
          apResolve(card, word, b[1] !== 'no');
          paintAgentStates(card.__agKey);
        }).catch(function () {
          Array.prototype.forEach.call(all, function (x) { x.disabled = false; });
          line('approval failed: cannot reach the server', 'err');
          toast('approval failed — cannot reach the server; the agent is blocked', 'bad');
        });
      }
      // data-k: the keyboard path (Y/A/N) finds this card's buttons by it
      btn.setAttribute('data-k', b[1]);
      btn.addEventListener('click', decide);
      btns.appendChild(btn);
    });
    btns.appendChild(choice);
    card.appendChild(btns);
    // An approval arriving is the agent's doing, not the user's: follow only if
    // the user was already at the bottom, otherwise the jump button appears.
    push(card);
    // keep it next to the row it gates. Main's rows live in the log; a
    // worker's row sits in its (maybe folded) group body, so there the card
    // stays at the bottom where it can't be hidden. Decided, it moves into
    // the row as one line (apResolve).
    var row = apFindRow(req, ag);
    card.__apRow = row;
    if (row && row.parentNode === log && card.parentNode === log) { log.insertBefore(card, row.nextSibling); }
    if (ag) { paintAgentStates(ag.key); }
  }

  // ask_user: the agent's question card — quick-pick buttons plus a free
  // answer; answering posts /api/ask which wakes the blocked tool call.
  function askCard(req, ag) {
    var card = el('div', 'approval askcard');
    agCardHead(card, ag, (ag ? 'asks: ' : '') + '❓ ' + String(req.question || ''));
    var btns = el('div', 'apbtns');
    var done = false;
    card.__apId = req.id;   // closeAskCards() matches by this
    function send(ans, btn) {
      if (done) { return; }
      done = true;
      Array.prototype.forEach.call(btns.querySelectorAll('button'), function (x) { x.disabled = true; });
      post('/api/ask', { id: req.id, answer: ans, session: state.chat }).then(function (r) {
        if (r.status === 409) { closeAskCards(req.id, 'answered'); return; }
        if (!r.ok) {
          done = false;
          Array.prototype.forEach.call(btns.querySelectorAll('button'), function (x) { x.disabled = false; });
          line('answer failed: HTTP ' + r.status, 'err');
          toast('answer failed: HTTP ' + r.status + ' — the agent is blocked', 'bad'); return;
        }
        card.classList.add('resolved');
        paintAgentStates(card.__agKey);
        cons('answered: ' + (ans || '(you decide)'), 'info');
      }).catch(function () {
        done = false;
        Array.prototype.forEach.call(btns.querySelectorAll('button'), function (x) { x.disabled = false; });
        line('answer failed: cannot reach the server', 'err');
        toast('answer failed — cannot reach the server; the agent is blocked', 'bad');
      });
    }
    (req.options || []).forEach(function (o) {
      var b = el('button', 'apbtn', String(o));
      b.addEventListener('click', function () { send(String(o), b); });
      btns.appendChild(b);
    });
    var inp = el('input', 'askinput');
    inp.placeholder = 'answer… (Enter)';
    inp.addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter') { send(inp.value.trim(), inp); ev.preventDefault(); }
    });
    var free = el('button', 'apbtn primary', 'send');
    free.addEventListener('click', function () { send(inp.value.trim(), free); });
    var decide = el('button', 'apbtn', 'you decide');
    decide.title = 'send no answer — the agent picks the most reasonable option';
    decide.addEventListener('click', function () { send('', decide); });
    btns.appendChild(inp);
    btns.appendChild(free);
    btns.appendChild(decide);
    card.appendChild(btns);
    // same as approvalCard: an inbound question must not yank the view
    push(card);
    if (ag) { paintAgentStates(ag.key); }
  }

  // approval_closed / ask_closed: a pending card is over — answered here or in
  // another window, or the wait timed out, or Stop fired. Resolve + disable the
  // matching card in EVERY tab: without this a stale enabled card would let a
  // late click post to a dead id and the 409 would read as a network error.
  var AP_WORD = { yes: 'allowed', all: 'always allowed', no: 'denied' };
  function closeApprovalCards(id, reason, decision) {
    var hit = false;
    Array.prototype.forEach.call(document.querySelectorAll('.approval:not(.askcard):not(.resolved)'), function (c) {
      if (c.__apId !== undefined && c.__apId !== id) { return; }
      hit = true;
      c.classList.add('resolved');
      Array.prototype.forEach.call(c.querySelectorAll('button'), function (x) { x.disabled = true; });
      if (reason === 'timeout') { apResolve(c, 'expired (no decision)', false); }
      else if (reason === 'answered') {
        apResolve(c, apWord(c, decision),
          decision === 'yes' || decision === 'all' ? true : decision === 'no' ? false : null);
      } else { apResolve(c, 'closed', false); }
    });
    if (hit) { cons('approval #' + id + ' closed (' + String(reason || '?') + ')', 'warn'); paintAgentStates(); }
  }
  function closeAskCards(id, reason) {
    var hit = false;
    Array.prototype.forEach.call(document.querySelectorAll('.approval.askcard:not(.resolved)'), function (c) {
      if (c.__apId !== undefined && c.__apId !== id) { return; }
      hit = true;
      c.classList.add('resolved');
      Array.prototype.forEach.call(c.querySelectorAll('button'), function (x) { x.disabled = true; });
      var inp = c.querySelector('.askinput');
      if (inp) { inp.disabled = true; }
    });
    if (hit) { cons('question #' + id + ' closed (' + String(reason || '?') + ')', 'warn'); paintAgentStates(); }
  }
