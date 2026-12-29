/* GodGPT2 chat webview — agents.js. agents page skeleton + live agent list, roster poll, transcript drawer.
 * Plain classic script (no build step): top-level vars/functions are globals
 * shared with the other webview/*.js files, loaded in order after md.js. */
'use strict';

  // ---- agents page skeleton ----
  var agHead = el('div', 'aghead');
  agHead.appendChild(el('span', 'agtitle', 'instances'));
  // scope: 'chat' = this chat only (?session=…), 'all' = every chat (?session=all,
  // server tags each record with its chat id)
  var agScope = 'chat';
  var agScopeSel = el('select', 'agscope');
  var agOpChat = el('option', undefined, 'this chat'); agOpChat.value = 'chat';
  var agOpAll = el('option', undefined, 'all chats'); agOpAll.value = 'all';
  agScopeSel.appendChild(agOpChat);
  agScopeSel.appendChild(agOpAll);
  agScopeSel.title = 'show agents of this chat only, or of every chat';
  agScopeSel.setAttribute('aria-label', 'agent scope');
  agScopeSel.addEventListener('change', function () {
    agScope = agScopeSel.value === 'all' ? 'all' : 'chat';
    state.agents = {};   // never mix records from the other scope
    fetchAgents();
  });
  agHead.appendChild(agScopeSel);
  var agHint = el('span', 'aghint', 'workers appear when the model uses the task tool — click one to read its chat');
  var agRefresh = el('button', 'hbtn', 'refresh');
  agHead.appendChild(agHint);
  agHead.appendChild(el('span', 'spacer'));
  agHead.appendChild(agRefresh);
  var agTree = el('div', 'agtree');
  agTree.setAttribute('role', 'group');
  agTree.setAttribute('aria-label', 'agents: arrow keys move between rows, Enter opens a transcript');
  var agDraw = el('div', 'agdrawer');
  agDraw.id = 'agdrawer';
  agentsPage.appendChild(agHead);
  agentsPage.appendChild(agTree);
  agentsPage.appendChild(agDraw);
  agRefresh.addEventListener('click', fetchAgents);

  // ---------- agent list (Agents tab) ----------
  // Status vocabulary shared with the Board map (board.js BD_STATUS) and the
  // chat strip: state -> glyph -> class st-<state>. Every state has its own
  // glyph so status never rests on colour alone.
  var STATUS_ICON = { running: '\u25CF', idle: '\u25CC', done: '\u2713', error: '\u2716', limit: '\u26A0', stopped: '\u25A0', timeout: '\u23F1' };
  var STATUS_WORD = { running: 'running', idle: 'idle', done: 'done', error: 'error', limit: 'hit its limit', stopped: 'stopped', timeout: 'timed out' };
  // live work first, then finished trouble, then clean finishes
  var STATUS_RANK = { running: 0, idle: 1, error: 2, limit: 3, timeout: 4, stopped: 5, done: 6 };
  // Ids collide across chats (every chat has its own main, 1, 2…), so records
  // are keyed chat/id — the shape of board.js key(chat, id) in all-chats mode.
  // A record without a chat tag came from this chat's own stream/snapshot.
  function agKey(chat, id) { return String(chat || '') + '/' + String(id); }
  function agIsMain(r) { return r.parent === null || r.parent === undefined || r.parent === ''; }
  function agIsLive(r) {
    var st = String(r.status || 'idle');
    return st === 'running' || st === 'idle';
  }

  // ---------- elapsed time + outcome (hub record started/ended/result) ----------
  // started/ended are epoch seconds. A live record without `ended` ticks; a
  // finished one shows its duration. Old servers send none -> nothing, never NaN.
  function agNum(v) { return typeof v === 'number' && isFinite(v) && v > 0 ? v : null; }
  function agElapsed(r) {   // { live, t0 } | { live:false, ms } | null
    var s = agNum(r && r.started);
    if (s === null) { return null; }
    var e = agNum(r.ended);
    if (e === null) { return agIsLive(r) && r.status !== 'idle' ? { live: true, t0: s * 1000 } : null; }
    return e >= s ? { live: false, ms: (e - s) * 1000 } : null;
  }
  // finished + carries a result -> { ok, text } (✓/✖ line on rows and chips)
  var AG_BAD_RE = /^\s*(ERROR\b|\[(error|provider error|stopped|worker stopped)\b)/i;
  function agOutcome(r) {
    var t = r && typeof r.result === 'string' ? r.result.replace(/\s+/g, ' ').trim() : '';
    if (!t || agNum(r.ended) === null) { return null; }
    var st = String(r.status || '');
    return { ok: !(st === 'error' || st === 'limit' || st === 'stopped' || st === 'timeout' || AG_BAD_RE.test(t)), text: t };
  }
  // the span Agents rows and Board chips carry; live ones tick via agTick
  function agElapsedSpan(cls, r) {
    var x = agElapsed(r);
    if (!x) { return null; }
    var sp = el('span', cls, fmtDur(x.live ? Date.now() - x.t0 : x.ms));
    if (x.live) { sp.setAttribute('data-elt0', String(x.t0)); agTickStart(); }
    return sp;
  }
  // ONE shared 1s interval: rewrites only [data-elt0] spans (no re-render),
  // and stops itself as soon as nothing on the page is running
  var agTickTimer = 0;
  function agTickStart() {
    if (agTickTimer) { return; }
    agTickTimer = setInterval(function () {
      var sps = document.querySelectorAll('[data-elt0]');
      if (!sps.length) { clearInterval(agTickTimer); agTickTimer = 0; return; }
      var now = Date.now();
      Array.prototype.forEach.call(sps, function (sp) {
        var t = fmtDur(now - Number(sp.getAttribute('data-elt0')));
        if (sp.textContent !== t) { sp.textContent = t; }
      });
    }, 1000);
  }

  // Every SSE tick lands here: coalesce bursts into ONE paint per frame for the
  // list and the chat strip (board.js batches its own repaint).
  var agRaf = 0;
  function agSchedule() {
    if (agRaf) { return; }
    var raf = window.requestAnimationFrame || function (f) { return setTimeout(f, 16); };
    agRaf = raf(function () { agRaf = 0; renderAgents(); renderWorkers(); agPaintDrawHead(); });
  }

  function upsertAgent(rec) {
    if (!rec || rec.id === undefined || rec.id === null) { return; }
    var chat = rec.chat ? String(rec.chat) : String(state.chat || '');
    var k = agKey(chat, rec.id);
    var prev = state.agents[k] || {};
    var merged = { id: rec.id, parent: rec.parent, label: rec.label, status: rec.status,
                   steps: rec.steps, tool_calls: rec.tool_calls, tokens: rec.tokens,
                   ctx_tokens: rec.ctx_tokens, role: rec.role, model: rec.model,
                   job: rec.job, doing: rec.doing };
    Object.keys(merged).forEach(function (f) {
      if (merged[f] === undefined || merged[f] === null) { merged[f] = prev[f]; }
    });
    merged.chat = chat;
    // hub timing/outcome (epoch s / epoch s|null / str). `ended: null` is real
    // (running again) so copy any key the record carries; absent = old server.
    ['started', 'ended', 'result'].forEach(function (f) {
      merged[f] = Object.prototype.hasOwnProperty.call(rec, f) ? rec[f] : prev[f];
    });
    // seenAt: first-seen-by-THIS-webview; only the chat strip's rough timer uses it.
    merged.seenAt = prev.seenAt || Date.now();
    merged.liveAt = Date.now();   // last live event: fetchAgents must not undo it
    state.agents[k] = merged;
    agSchedule();
    boardAgentsChanged();
    if (typeof paintAgentBadges === 'function') { paintAgentBadges(k); }   // chat.js badge glyphs
  }

  function fetchAgents() {
    renderAgents();   // paint what we have now; the snapshot patches it in place
    var scope = agScope, sess = String(state.chat || '');
    var q = scope === 'all' ? '?session=all' : '?session=' + encodeURIComponent(sess);
    var asked = Date.now();
    fetch(API + '/api/agents' + q).then(function (r) {
      // an error answer is not an empty roster: keep what we have
      if (!r.ok) { throw new Error('HTTP ' + r.status); }
      return r.json();
    }).then(function (d) {
        // scope flip or chat switch while in flight: this snapshot is stale
        if (agScope !== scope || String(state.chat || '') !== sess) { return; }
        var seen = {};
        (d.agents || []).forEach(function (r) {
          if (!r || r.id === undefined || r.id === null) { return; }
          var chat = r.chat ? String(r.chat) : sess;
          var k = agKey(chat, r.id);
          seen[k] = true;
          var prev = state.agents[k];
          if (prev && prev.liveAt >= asked) { return; }   // an event overtook the snapshot
          state.agents[k] = Object.assign({}, r, { chat: chat, seenAt: prev ? prev.seenAt : undefined });
        });
        // the hub caps its roster (drops the oldest finished): prune in-scope
        // records the snapshot no longer lists, or they stay as ghosts in the
        // Agents tab and on the board graph (click -> 404). Records without an
        // id are never treated as absent, so they are left alone.
        Object.keys(state.agents).forEach(function (k) {
          var r = state.agents[k];
          if (!r || r.id === undefined || r.id === null) { return; }
          var inScope = scope === 'all' || !r.chat || r.chat === sess;
          // (a worker that appeared while the request was in flight is not in it)
          if (inScope && !seen[k] && !(r.liveAt >= asked)) { delete state.agents[k]; }
        });
        if (typeof paintAgentBadges === 'function') { paintAgentBadges(); }
        agSchedule();
        boardAgentsChanged();
      }, function () { /* offline: keep what we have */ })
      .catch(function (e) { renderFail('agents', e); });
  }

  // Rows PERSIST, keyed chat/id, and are patched in place: focus, typed say
  // text, scroll and hover survive every SSE tick (a full rebuild sent focus to
  // <body> and threw the reader to the top).
  var agRows = {};   // key -> { key, item, row, l1, l2, l3, sig, say }
  var agSecLive = el('div', 'agsection');
  var agSecDone = el('div', 'agsection');
  var agEmpty = el('div', 'agempty',
    'no agents yet — the main agent and its workers appear here once a chat runs; ' +
    'click one to read its transcript');
  function agSetText(n, t) { if (n.textContent !== t) { n.textContent = t; } }
  function agByStatus(a, b) {
    var am = agIsMain(a), bm = agIsMain(b);
    if (am !== bm) { return am ? -1 : 1; }
    var ra = STATUS_RANK[a.status], rb = STATUS_RANK[b.status];
    ra = ra === undefined ? 6 : ra; rb = rb === undefined ? 6 : rb;
    return (ra - rb) ||
      String(a.chat).localeCompare(String(b.chat)) ||
      String(a.id).localeCompare(String(b.id), undefined, { numeric: true });
  }
  function agIsOpen(r) {
    return state.openAgent !== null && state.openAgent !== undefined &&
      String(state.openAgent) === String(r.id) && state.openAgentChat === r.chat;
  }

  function agMakeRow(k) {
    var o = { key: k, sig: '', say: null };
    o.item = el('div', 'agitem');
    o.item.setAttribute('data-key', k);
    o.row = el('button', 'agnode');
    o.row.type = 'button';
    o.row.setAttribute('aria-controls', 'agdrawer');
    o.l1 = el('span', 'agl1');
    o.l2 = el('span', 'agl2');
    o.l3 = el('span', 'agl3');   // the task, under a live action; shown when open
    o.row.appendChild(o.l1);
    o.row.appendChild(o.l2);
    o.row.appendChild(o.l3);
    o.item.appendChild(o.row);
    o.row.addEventListener('click', function () {
      var r = state.agents[o.key];
      if (!r) { return; }
      openTranscript(String(r.id), r.chat);
    });
    return o;
  }

  // Per-agent chat: talk to a live agent (main or worker) without going
  // through the orchestrator. Finished agents get no input — they're gone.
  function agMakeSay(o, r) {
    var who = agIsMain(r) ? 'main' : '#' + r.id;
    var sayRow = el('div', 'agsayrow');
    var sayIn = el('input', 'agentsay');
    sayIn.type = 'text';
    sayIn.dataset.key = o.key;
    sayIn.placeholder = 'say to ' + who + '…';
    sayIn.setAttribute('aria-label', 'message to agent ' + who);
    var sayBtn = el('button', 'agsaybtn', 'say');
    sayBtn.type = 'button';
    sayBtn.setAttribute('aria-label', 'send message to agent ' + who);
    function doSay() {
      var cur = state.agents[o.key];
      var t = String(sayIn.value || '').trim();
      if (!t || sayIn.disabled || !cur) { return; }
      sayIn.disabled = true;
      fetch(API + '/api/agent/say', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        // the record's OWN chat: in 'all chats' scope #3 may live elsewhere
        body: JSON.stringify({ id: cur.id, text: t, session: cur.chat || state.chat })
      }).then(function (res) {
        return res.json();
      }).then(function (j) {
        sayIn.disabled = false;
        if (!j.ok) { toast(String(j.text || 'refused'), 'info'); }
        else { sayIn.value = ''; toast(String(j.text || 'delivered'), 'good'); }
      }, function () {
        sayIn.disabled = false;
        toast('server unreachable', 'bad');
      });
    }
    // compact until asked for: a small 'say' button on the row; clicking it
    // (Enter/Space on it) opens the input for THIS row only. The input node
    // persists with the row, so a draft, its caret and focus survive updates;
    // Escape on an empty input folds it back.
    var openBtn = el('button', 'agsaybtn agsayopen', 'say');
    openBtn.type = 'button';
    openBtn.title = 'write a message to agent ' + who;
    openBtn.setAttribute('aria-label', 'write a message to agent ' + who);
    openBtn.setAttribute('aria-expanded', 'false');
    function setOpen(on, focus) {
      sayRow.classList.toggle('open', on);
      openBtn.hidden = on;
      sayIn.hidden = !on;
      sayBtn.hidden = !on;
      openBtn.setAttribute('aria-expanded', on ? 'true' : 'false');
      if (on && focus) { sayIn.focus(); }
    }
    openBtn.addEventListener('click', function (ev) { ev.stopPropagation(); setOpen(true, true); });
    sayBtn.addEventListener('click', doSay);
    sayIn.addEventListener('keydown', function (ev) {
      // IME (CJK) Enter confirms a candidate: it must not send a half-typed line
      if (ev.isComposing || ev.keyCode === 229) { ev.stopPropagation(); return; }
      if (ev.key === 'Enter') { doSay(); }
      else if (ev.key === 'Escape' && !String(sayIn.value || '').trim()) {
        ev.preventDefault();
        setOpen(false);
        openBtn.focus();
      }
      ev.stopPropagation();
    });
    // cancel: interrupt THIS worker only (the server sets its own stop event,
    // so the orchestrator and its siblings keep running). A stuck worker is
    // otherwise only stoppable by stopping the whole chat.
    var killBtn = el('button', 'agsaybtn agkill', 'cancel');
    killBtn.type = 'button';
    killBtn.title = 'interrupt agent ' + who + ' (this worker only — the rest keep running)';
    killBtn.setAttribute('aria-label', 'cancel agent ' + who);
    killBtn.addEventListener('click', function (ev) {
      ev.stopPropagation();
      if (killBtn.disabled) { return; }
      killBtn.disabled = true;
      postJson('/api/agent/stop', { id: r.id, session: String(r.chat || state.chat || '') })
        .then(function (j) {
          killBtn.disabled = false;
          if (!j.ok) { toast(String((j.d && j.d.error) || 'refused'), 'info'); }
          else { toast(String((j.d && j.d.text) || 'cancel requested'), 'good'); }
        }, function () {
          killBtn.disabled = false;
          toast('server unreachable', 'bad');
        });
    });
    sayRow.appendChild(openBtn);
    sayRow.appendChild(killBtn);
    sayRow.appendChild(sayIn);
    sayRow.appendChild(sayBtn);
    setOpen(false);
    return sayRow;
  }

  // Clipboard write that also works where the async API is missing or refused.
  function agCopy(text) {
    function old() {
      // a contenteditable DIV, not a textarea: focusing + selecting a textarea
      // steals focus from whatever had it (the composer) and on a touch device
      // can raise the soft keyboard just from tapping Copy. The div keeps
      // execCommand('copy') alive; the previous focus is restored after.
      var was = document.activeElement;
      var t = el('div');
      t.contentEditable = 'true';
      t.textContent = text;
      t.style.position = 'fixed';
      t.style.opacity = '0';
      document.body.appendChild(t);
      var ok = false;
      try {
        var r = document.createRange(); r.selectNodeContents(t);
        var s = window.getSelection(); s.removeAllRanges(); s.addRange(r);
        ok = document.execCommand('copy');
      } catch (e) { /* refused */ }
      var s2 = window.getSelection(); if (s2) { s2.removeAllRanges(); }
      t.remove();
      try { if (was && was.focus && document.activeElement !== was) { was.focus({ preventScroll: true }); } } catch (e) { /* gone */ }
      return ok ? Promise.resolve() : Promise.reject(new Error('the clipboard is not available'));
    }
    return navigator.clipboard && navigator.clipboard.writeText
      ? navigator.clipboard.writeText(text).catch(old) : old();
  }

  // Finished workers: copy the FULL report (the row shows one line of it), or
  // start the same job again. The server decides whether a re-run is allowed.
  function agMakeActs(o, r) {
    var who = 'agent #' + r.id;
    var box = el('div', 'agacts');
    function btn(text, title, run) {
      var b = el('button', 'agsaybtn agact', text);
      b.type = 'button';
      b.title = title;
      b.setAttribute('aria-label', text + ', ' + who);
      b.addEventListener('click', function (ev) {
        ev.stopPropagation();
        var cur = state.agents[o.key];
        if (!cur || b.disabled) { return; }
        b.disabled = true;
        run(cur, String(cur.chat || state.chat)).catch(function (e) {
          toast(String((e && e.message) || e));
        }).then(function () { b.disabled = false; });
      });
      box.appendChild(b);
    }
    btn('Copy report', 'copy the full final report of ' + who, function (cur, chat) {
      return fetch(API + '/api/agents/' + encodeURIComponent(cur.id) + '?report=1&session=' +
                   encodeURIComponent(chat)).then(function (res) { return res.json(); }).then(function (d) {
        if (typeof d.report !== 'string') { throw new Error(d.error || 'server too old: restart it'); }
        return agCopy(d.report).then(function () {
          toast('report of #' + cur.id + ' copied (' + d.report.length + ' characters)', 'good');
        });
      });
    });
    btn('Re-run', 'start the job of ' + who + ' again: same prompt, role, model and tools', function (cur, chat) {
      return postJson('/api/agent/rerun', { id: cur.id, session: chat }).then(function (x) {
        if (!x.ok) { throw new Error('re-run refused: ' + (x.d.error || 'server too old?')); }
        toast(x.d.text || 'started again', 'good');
      });
    });
    return box;
  }

  // Two lines: [glyph] #id ROLE status model … steps·tokens / the live action
  // (running) or the task. Gears mode (.gears on #app) adds tools + context.
  function agPaintRow(o, r, depth) {
    var st = String(r.status || 'idle');
    var main = agIsMain(r);
    var live = agIsLive(r);
    var open = agIsOpen(r);
    var idTxt = main ? 'main' : '#' + r.id;
    var chatTag = agScope === 'all' && r.chat ? String(r.chat) : '';
    var role = String(r.job || (main ? '' : (r.role || '')));
    var model = r.model ? String(r.model) : '';
    var task = String(r.label || (main ? 'orchestrator' : '')).replace(/\s+/g, ' ').trim();
    var doing = live && r.doing ? String(r.doing).replace(/\s+/g, ' ').trim() : '';
    var steps = Number(r.steps || 0);
    var meta = steps + (steps === 1 ? ' step' : ' steps') + ' \u00B7 ' + fmtTok(r.tokens) + ' tok';
    var raw = ' \u00B7 ' + Number(r.tool_calls || 0) + ' tools' + (r.ctx_tokens ? ' \u00B7 ctx ' + fmtTok(r.ctx_tokens) : '');
    var word = STATUS_WORD[st] || st;
    var outc = doing ? null : agOutcome(r);   // finished: ✓/✖ <result> on line 2
    var elx = agElapsed(r);
    var durTxt = elx && !elx.live ? fmtDur(elx.ms) : '';
    var sig = [st, idTxt, chatTag, role, model, task, doing, meta, raw, depth, open ? 1 : 0,
      r.started, r.ended, outc ? (outc.ok ? 1 : 0) + outc.text : ''].join('\u0001');
    if (o.sig !== sig) {
      o.sig = sig;
      o.item.className = 'agitem' + (depth ? ' agchild' : '');
      o.item.style.setProperty('--agdepth', String(Math.min(depth, 6)));
      o.row.className = 'agnode st-' + st + (main ? ' main' : '') + (open ? ' sel' : '');
      o.row.setAttribute('aria-expanded', open ? 'true' : 'false');
      clear(o.l1);
      var ic = el('span', 'agic', STATUS_ICON[st] || '\u25CB');
      ic.setAttribute('aria-hidden', 'true');
      o.l1.appendChild(ic);
      o.l1.appendChild(el('span', 'agid', idTxt));
      if (chatTag) { o.l1.appendChild(el('span', 'agchatbadge', chatTag)); }
      if (role) { o.l1.appendChild(el('span', 'agjob', role)); }
      o.l1.appendChild(el('span', 'agst', word));
      var els = agElapsedSpan('agel', r);   // live: ticks in place via agTick
      if (els) { o.l1.appendChild(els); }
      if (model) { o.l1.appendChild(el('span', 'agmodel', model)); }
      var m = el('span', 'agmeta', meta);
      m.appendChild(el('span', 'agraw', raw));
      o.l1.appendChild(m);
      clear(o.l2);
      clear(o.l3);
      if (doing) {
        o.l2.appendChild(el('span', 'agdoing', '\u21B3 ' + doing));
        if (task) { o.l3.appendChild(el('span', 'aglabel', task)); }
      } else if (outc) {
        // ellipsized here; the open row wraps it in full (.sel rules)
        var rs = el('span', 'agresult ' + (outc.ok ? 'ok' : 'bad'), (outc.ok ? '\u2713 ' : '\u2716 ') + outc.text);
        o.l2.appendChild(rs);
        if (task) { o.l3.appendChild(el('span', 'aglabel', task)); }
      } else if (task) {
        o.l2.appendChild(el('span', 'aglabel', task));
      }
      var desc = (main ? 'main agent' : 'agent #' + r.id + (role ? ' ' + role : '')) +
        (chatTag ? ' in chat ' + chatTag : '') + ', ' + word + (durTxt ? ' in ' + durTxt : '') +
        (model ? ', model ' + model : '') + ', ' + steps + ' steps, ' + fmtTok(r.tokens) + ' tokens' +
        (task ? '. Task: ' + task : '') + (doing ? '. Now: ' + doing : '') +
        (outc ? '. Result: ' + outc.text : '');
      o.row.setAttribute('aria-label', desc + '. Enter opens its transcript');
      o.row.title = desc + '\n\u2014 click for its transcript';
    }
    if (live && !o.say) { o.say = agMakeSay(o, r); o.item.appendChild(o.say); }
    else if (!live && o.say) { o.item.removeChild(o.say); o.say = null; }
    if (!live && !main && !o.acts) { o.acts = agMakeActs(o, r); o.item.appendChild(o.acts); }
    else if (live && o.acts) { o.item.removeChild(o.acts); o.acts = null; }
  }

  function renderAgents() {
    if (state.tab !== 'agents') { return; }
    // remember focus (row button or say box) by key: if a status change moves
    // the row to the other section, put focus back where it was
    var had = document.activeElement;
    if (!had || !agTree.contains(had)) { had = null; }
    var hadItem = had && had.closest ? had.closest('.agitem') : null;
    var hadKey = hadItem ? hadItem.getAttribute('data-key') : null;
    var selA = had && had.tagName === 'INPUT' ? had.selectionStart : null;
    var selB = had && had.tagName === 'INPUT' ? had.selectionEnd : null;

    var recs = Object.keys(state.agents).map(function (k) { return state.agents[k]; });
    var order = [];   // nodes in display order
    var seen = {};
    // Active vs finished: one tree walk per partition. Roots = records whose
    // parent is missing from the partition (or main); a cycle still shows.
    function walk(list) {
      var kids = {}, inPart = {}, roots = [];
      list.forEach(function (r) { inPart[agKey(r.chat, r.id)] = true; });
      list.forEach(function (r) {
        var pk = agIsMain(r) ? '' : agKey(r.chat, r.parent);
        if (pk && inPart[pk] && pk !== agKey(r.chat, r.id)) { (kids[pk] || (kids[pk] = [])).push(r); }
        else { roots.push(r); }
      });
      function add(r, depth) {
        var k = agKey(r.chat, r.id);
        if (seen[k]) { return; }
        seen[k] = true;
        var o = agRows[k] || (agRows[k] = agMakeRow(k));
        agPaintRow(o, r, depth);
        order.push(o.item);
        (kids[k] || []).sort(agByStatus).forEach(function (c) { add(c, depth + 1); });
      }
      roots.sort(agByStatus).forEach(function (r) { add(r, 0); });
      list.forEach(function (r) { add(r, 0); });
    }
    if (!recs.length) {
      order.push(agEmpty);
    } else {
      var live = recs.filter(agIsLive);
      var finished = recs.filter(function (r) { return !agIsLive(r); });
      if (live.length) {
        agSetText(agSecLive, 'active \u00B7 ' + live.length);
        order.push(agSecLive);
        walk(live);
      }
      if (finished.length) {
        agSetText(agSecDone, 'finished \u00B7 ' + finished.length);
        order.push(agSecDone);
        walk(finished);
      }
    }
    Object.keys(agRows).forEach(function (k) { if (!seen[k]) { delete agRows[k]; } });
    // drop what is no longer shown, then move only what is out of place
    Array.prototype.slice.call(agTree.childNodes).forEach(function (n) {
      if (order.indexOf(n) < 0) { agTree.removeChild(n); }
    });
    var cur = agTree.firstChild;
    order.forEach(function (n) {
      if (n === cur) { cur = cur.nextSibling; } else { agTree.insertBefore(n, cur); }
    });
    if (had && document.activeElement !== had) {
      var back = had.isConnected ? had : (hadKey && agRows[hadKey] ? agRows[hadKey].row : null);
      if (back) {
        try { back.focus({ preventScroll: true }); } catch (e) { back.focus(); }
        if (back === had && selA !== null) {
          try { had.setSelectionRange(selA, selB); } catch (e) { /* no-op */ }
        }
      }
    }
  }
  // arrow keys walk the rows (Tab still reaches the say boxes)
  agTree.addEventListener('keydown', function (e) {
    var curEl = document.activeElement;
    if (!curEl || !curEl.classList || !curEl.classList.contains('agnode')) { return; }
    var rows = Array.prototype.slice.call(agTree.querySelectorAll('.agnode'));
    var i = rows.indexOf(curEl), j = -1;
    if (e.key === 'ArrowDown') { j = Math.min(rows.length - 1, i + 1); }
    else if (e.key === 'ArrowUp') { j = Math.max(0, i - 1); }
    else if (e.key === 'Home') { j = 0; }
    else if (e.key === 'End') { j = rows.length - 1; }
    if (j < 0 || !rows[j]) { return; }
    e.preventDefault();
    rows[j].focus();
  });

  var agPoll = 0;   // transcript refresh timer (the drawer promises a LIVE view)
  function closeTranscript() {
    // shared by the close button and by resetChatView: agent ids collide
    // across chats, so a switch must stop the poll and drop the drawer
    state.openAgent = null;
    state.openAgentChat = null;
    if (agPoll) { clearInterval(agPoll); agPoll = 0; }
    clear(agDraw);
    agDrawHead = null;
    agSchedule();   // drop the row's open marker
  }
  // the drawer head: whose transcript, and how that agent is doing right now
  var agDrawHead = null;   // {key, head, role, st, word, time} of the open drawer
  function agPaintDrawHead() {
    var h = agDrawHead;
    if (!h) { return; }
    var r = state.agents[h.key] || {};
    // the job title ('researcher'); the hub's role is just 'worker'. A worker
    // the hub no longer knows: its card in the chat still does
    var card = null;
    Array.prototype.forEach.call(log.querySelectorAll('.aggroup'), function (w) {
      if (w.__g && w.getAttribute('data-agent') === h.key) { card = w.__g; }
    });
    var role = String(r.job || (card && card.ag.role) || r.role || '');
    agSetText(h.role, role && role !== h.id ? role : '');
    // nothing to cancel once it is over
    if (h.kill) { h.kill.style.display = (r.status ? !agIsLive(r) : !!(card && card.done)) ? 'none' : ''; }
    var st = r.status ? agStateOf(String(r.status)) : '';
    if (h.st !== st) {
      if (h.st) { h.head.classList.remove('st-' + h.st); }
      if (st) { h.head.classList.add('st-' + st); }
      h.st = st;
    }
    agSetText(h.word, st ? agStateWord(String(r.status)) : '');
    var x = agElapsed(r);
    if (x && x.live) { h.time.setAttribute('data-elt0', String(x.t0)); agTickStart(); }
    else { h.time.removeAttribute('data-elt0'); }
    agSetText(h.time, x ? fmtDur(x.live ? Date.now() - x.t0 : x.ms) : '');
  }
  // id = agent id; chat = the chat that agent lives in (ids collide across
  // chats). Without chat: the drawer's own chat when re-opening the same id
  // (core.js showTab re-arms the poll that way), else the current chat.
  // rearm: that showTab call, not a click: do not scroll the page to the drawer.
  function openTranscript(id, chat, rearm) {
    var ochat = chat ? String(chat) :
      (state.openAgent === id && state.openAgentChat ? state.openAgentChat : String(state.chat || ''));
    state.openAgent = id;
    state.openAgentChat = ochat;
    clear(agDraw);
    var head = el('div', 'agdh');
    var back = el('button', 'hbtn agback', '← back to chat');
    back.type = 'button';
    back.title = 'back to the chat, where you were reading';
    back.addEventListener('click', function () { showTab('chat'); });   // showTab restores the scroll position
    head.appendChild(back);
    head.appendChild(el('span', undefined, 'transcript \u00B7 ' + (id === 'main' ? 'main' : '#' + id) +
      (ochat !== String(state.chat || '') ? ' \u00B7 chat ' + ochat : '')));
    agDrawHead = { key: agKey(ochat, id), id: String(id), head: head, st: '',
                   role: el('span', 'agdrole', ''), word: el('span', 'agdstate', ''), time: el('span', 'agdtime', '') };
    agDrawHead.time.title = 'elapsed time';
    head.appendChild(agDrawHead.role);
    head.appendChild(agDrawHead.word);
    head.appendChild(agDrawHead.time);
    agPaintDrawHead();
    var x = el('button', 'hbtn', 'close');
    x.setAttribute('aria-label', 'close transcript');
    x.addEventListener('click', closeTranscript);
    head.appendChild(el('span', 'spacer'));
    if (id !== 'main') {
      // cancel THIS worker from its transcript (the row button does the same);
      // hidden once it has finished (agPaintDrawHead)
      var kill = el('button', 'hbtn agkill', 'cancel');
      kill.setAttribute('aria-label', 'cancel agent ' + id);
      kill.title = 'interrupt this worker only (the orchestrator and siblings keep running)';
      kill.addEventListener('click', function () {
        if (kill.disabled) { return; }
        kill.disabled = true;
        postJson('/api/agent/stop', { id: id, session: ochat }).then(function (j) {
          kill.disabled = false;
          if (!j.ok) { toast(String((j.d && j.d.error) || 'refused'), 'info'); }
          else { toast(String((j.d && j.d.text) || 'cancel requested'), 'good'); }
        }, function () {
          kill.disabled = false;
          toast('server unreachable', 'bad');
        });
      });
      head.appendChild(kill);
      agDrawHead.kill = kill;
      agPaintDrawHead();
    }
    head.appendChild(x);
    agDraw.appendChild(head);
    var body = el('div', 'agdb');
    agDraw.appendChild(body);
    agSchedule();   // mark the open row
    // the drawer sits below the whole list: bring it into view when it opens
    // and once more when its first rows give it its height
    var toShow = !rearm;
    function show() {
      if (state.tab === 'agents' && agDraw.scrollIntoView) { agDraw.scrollIntoView({ block: 'nearest' }); }
    }
    if (toShow) { show(); }
    function fill(tr) {
      // Sample stickiness BEFORE the re-render: clear() resets scrollTop to 0,
      // so testing afterwards would never follow. Opening the drawer lands at
      // the bottom (empty body reads as stuck); the 2s poll only follows if the
      // reader was already there.
      // Same transcript as the last poll: leave the DOM alone so a text
      // selection (or an expanded tool result) survives the 2s refresh.
      var last = tr && tr.length ? tr[tr.length - 1] : null;
      var sig = (tr ? tr.length : 0) + '|' + JSON.stringify(last);
      if (body._sig === sig) { return; }
      body._sig = sig;
      var stick = body.scrollHeight - body.scrollTop - body.clientHeight < 80;
      var oldTop = body.scrollTop;
      // keep expanded tool results expanded across a real re-render
      var opened = {};
      Array.prototype.forEach.call(body.querySelectorAll('details[open]'), function (dd) {
        opened[dd.getAttribute('data-i')] = 1;
      });
      clear(body);
      if (!tr || !tr.length) { body.appendChild(el('div', 'agempty', 'nothing yet')); return; }
      tr.forEach(function (e, i) {
        if (!e || typeof e !== 'object') { body.appendChild(el('div', 'agt dim', String(e))); return; }
        if (e.role === 'tool' || e.name) {
          // one-line summary, the full result one click away
          var full = String(e.result || '');
          var det = el('details', 'agt tool');
          det.setAttribute('data-i', String(i));
          if (opened[String(i)]) { det.open = true; }
          det.appendChild(el('summary', undefined, '⚙ ' + (e.name || '?') + '(' + compactArgs(e.args || {}) + ') → ' +
            full.replace(/\s+/g, ' ').slice(0, 160)));
          var pre = el('pre', 'agtres', full);
          pre.style.whiteSpace = 'pre-wrap';
          det.appendChild(pre);
          body.appendChild(det);
        } else {
          var d = el('div', 'agt ' + (e.role || 'text'));
          d.appendChild(el('span', 'agtrole', e.role || 'text'));
          var raw = String(e.text || '');
          var tx = el('div', 'agtxt');
          if (window.mdRender && raw) {
            // a worker may repeat text from a hostile page: its remote images stay links
            try { window.mdRender(raw, tx, String(id) !== 'main'); } catch (er) { tx.textContent = raw; }
          } else { tx.textContent = raw; }
          d.appendChild(tx);
          body.appendChild(d);
        }
      });
      // reading higher up: the rebuild must not throw the reader to the top
      if (stick) { follow(body, true); } else { body.scrollTop = oldTop; }
      if (toShow) { toShow = false; show(); }
    }
    function load() {
      if (state.tab !== 'agents') {   // tab hidden: stop the timer, the next
        if (agPoll) { clearInterval(agPoll); agPoll = 0; }   // openTranscript re-arms
        return;
      }
      // the response must belong to THIS drawer: ids collide across chats, and
      // reopening #3 of another chat before this fetch lands would otherwise
      // fill the drawer with the wrong agent's data
      var sess = ochat;
      fetch(API + '/api/agents/' + encodeURIComponent(id) +
            '?session=' + encodeURIComponent(sess))
        .then(function (r) { return r.json(); })
        .then(function (d) {
          if (state.openAgent === id && state.openAgentChat === sess) { fill(d.transcript || []); }
        }, function () { /* offline: keep the last snapshot */ })
        .catch(function (e) { renderFail('transcript', e); });
    }
    load();
    if (agPoll) { clearInterval(agPoll); }
    agPoll = setInterval(load, 2000);   // live while open; stopped on close
  }
