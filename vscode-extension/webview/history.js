/* GodGPT2 chat webview — history.js. history panel: past conversations + replay of the saved conversation.
 * Plain classic script (no build step): top-level vars/functions are globals
 * shared with the other webview/*.js files, loaded in order after md.js. */
'use strict';

  // ---------- History: past conversations, reopen one to continue it ----------
  var histPanel = el('div', 'histpanel');
  histPanel.setAttribute('role', 'dialog');
  histPanel.setAttribute('aria-label', 'Past conversations');
  histPanel.hidden = true;
  var histHead = el('div', 'histhead');
  histHead.appendChild(el('span', 'histtitle', 'Conversations'));
  var histClose = el('button', 'toastx', '×');
  histClose.title = 'close (Esc)';
  histClose.setAttribute('aria-label', 'Close history');
  histHead.appendChild(histClose);
  var histList = el('div', 'histlist');
  histPanel.appendChild(histHead);
  histPanel.appendChild(histList);
  app.appendChild(histPanel);

  // the hist button (core.js) owns the panel: announce it as a dialog toggle
  histBtn.setAttribute('aria-haspopup', 'dialog');
  histBtn.setAttribute('aria-expanded', 'false');
  function histOpen(on) {
    var wasOpen = !histPanel.hidden;
    histPanel.hidden = !on;
    histBtn.classList.toggle('on', on);
    histBtn.setAttribute('aria-expanded', on ? 'true' : 'false');
    if (on) {
      histFetch();
      // role=dialog: move focus into it (rows load async; the close button
      // is always there)
      try { histClose.focus(); } catch (e) { /* no-op */ }
    } else if (wasOpen) {
      // closing (Esc, ×, outside click, after opening a session): focus goes
      // back to the button that opened the dialog when it was inside the
      // panel or got dropped to <body>. An outside click on a focusable
      // element still moves focus there right after (mousedown default).
      var a = document.activeElement;
      if (!a || a === document.body || histPanel.contains(a)) {
        try { histBtn.focus(); } catch (e) { /* no-op */ }
      }
    }
  }
  histBtn.addEventListener('click', function (e) { e.stopPropagation(); histOpen(histPanel.hidden); });
  histClose.addEventListener('click', function () { histOpen(false); });
  document.addEventListener('mousedown', function (e) {
    if (!histPanel.hidden && !histPanel.contains(e.target) && e.target !== histBtn) { histOpen(false); }
  });
  document.addEventListener('keydown', function (e) {
    // preventDefault marks the Esc as consumed: chat.js's document handler
    // (and the composer's) must not also treat it as "stop the run"
    if (e.key === 'Escape' && !histPanel.hidden) { histOpen(false); e.stopPropagation(); e.preventDefault(); }
  }, true);

  function histFetch() {
    clear(histList);
    // shimmering skeleton while /api/sessions is in flight (style.css .histnote.loading)
    histList.appendChild(el('div', 'histnote loading', 'loading…'));
    fetch(API + '/api/sessions').then(function (r) {
      if (r.status === 404) { throw new Error('server too old — run "GodGPT2: Restart server"'); }
      return r.json();
    }).then(function (d) {
      clear(histList);
      var rows = (d && d.sessions) || [];
      if (!rows.length) {
        histList.appendChild(el('div', 'histnote',
          'No saved conversations yet. "New session" archives the current one here.'));
        return;
      }
      if (state.busy) {
        histList.appendChild(el('div', 'histnote warn', 'A run is in progress — stop it to switch conversations.'));
      }
      rows.forEach(function (s) {
        var row = el('button', 'histrow' + (s.current ? ' current' : ''));
        row.disabled = !!s.current || state.busy || histOpening;
        row._baseDisabled = !!s.current || state.busy;
        var top = el('div', 'histrtop');
        top.appendChild(el('span', 'histrtitle', s.title || '(untitled)'));
        if (s.current) { top.appendChild(el('span', 'histbadge', 'open')); }
        row.appendChild(top);
        if (s.last && s.last !== s.title) { row.appendChild(el('div', 'histrlast', '… ' + s.last)); }
        row.appendChild(el('div', 'histrmeta', s.messages + (s.messages === 1 ? ' message' : ' messages') + ' · ' + fmtAgo(s.mtime)));
        row.title = s.current ? 'this is the conversation you are in'
          : 'open this conversation and continue it (the current one is archived)';
        if (!s.current) {
          row.addEventListener('click', function () { openSession(s); });
        }
        histList.appendChild(row);
      });
    }).catch(function (e) {
      clear(histList);
      histList.appendChild(el('div', 'histnote warn',
        'cannot list conversations: ' + (e && e.message ? e.message : e)));
    });
  }

  // one /api/session/open at a time: a double-click used to fire two
  var histOpening = false;
  function histRowsLock(on) {
    Array.prototype.forEach.call(histList.querySelectorAll('.histrow'), function (b) {
      b.disabled = on ? true : !!b._baseDisabled;
    });
  }
  function openSession(s) {
    if (histOpening) { return; }
    if (state.busy) { toast('stop the run first', 'info'); return; }
    histOpening = true;
    histRowsLock(true);
    function settle() { histOpening = false; histRowsLock(false); }
    postJson('/api/session/open', { name: s.name, session: state.chat }).then(function (x) {
      settle();
      if (!x.ok) { toast('could not open: ' + (x.d.error || 'failed')); return; }
      histOpen(false);
      resetChatView();
      dropQueue();
      loadHistory('— reopened: ' + (s.title || s.name) + ' —');
      refreshState();
      toast('conversation reopened — the agent continues from where it left off', 'good');
      cons('session reopened: ' + s.name +
        (x.d.archived ? ' (current archived to ' + x.d.archived + ')' : ''), 'info');
    }).catch(function () {
      if (histOpening) { settle(); }
      toast('cannot reach the server');
    });
  }

  // ---------- worker groups after a reload ----------
  // /api/history `workers` = [{seq, after, ts, ev, d}]: each worker's logged
  // payloads (d.agent stamped). They go through the SAME chat.js helpers the
  // live stream uses — not sseEvent, so no console lines, toasts or
  // announcements — and each group lands before rows[after] (after the row
  // that delegated). A group left open stays in agGroups(), so live events
  // for that worker afterwards reuse it instead of opening a second one.
  // run = {rows, messages, busy, flight}: the rows of the same response, how many
  // messages the file held, is a run going, is its newest step still in tools.
  function replayWorkers(list, rowNodes, endRef, run) {
    if (!Array.isArray(list)) { list = []; }
    var groups = agGroups();
    var flight = null, underTask = false;
    // The server counts messages: a worker's events fall between the step that
    // called task and the task's RESULT, and the task row is that result. So
    // rows[after] is the row the groups belong under, not the one below them.
    function taskRowFor(a, ts) {
      var hit = null;
      for (var j = a; j < run.rows.length; j++) {
        var r = run.rows[j];
        if (!r || r.role === 'user' || r.role === 'assistant') { break; }
        if (String(r.name) !== 'task' || !rowNodes[j] || rowNodes[j].parentNode !== log) { continue; }
        hit = rowNodes[j];
        if (!ts || !(Number(r.ts) < ts)) { break; }   // several task calls in one step: the one not over yet
      }
      return hit;
    }
    // a task call still running is in no saved row: the live row if its start
    // was seen, else a running row made here (the live tool_end closes it)
    function flightRow(ts) {
      if (flight && flight.parentNode === log) { return flight; }
      var end = endRef && endRef.parentNode === log ? endRef : null, at = null;
      for (var x = end; x; x = x.nextSibling) {
        if (agIsTaskRow(x)) { flight = x; return x; }
        if (!at && x.classList && x.classList.contains('aggroup')) { at = x; }
      }
      flight = makeToolRow('task', {});
      if (ts) {
        flight._t0 = ts * 1000;
        var st = flight.querySelector('.tstamp');
        if (st) { st.textContent = fmtTs(ts); st.title = new Date(ts * 1000).toLocaleString(); }
      }
      log.insertBefore(flight, at || end);
      (state.openTools.task || (state.openTools.task = [])).push(
        { el: flight, done: false, group: null, args: {}, ak: null, ag: null });
      return flight;
    }
    function slotFor(w) {
      var a = Math.floor(Number(w.after)), ts = Number(w.ts || w.d.ts) || 0;
      underTask = false;
      if (isFinite(a) && a >= 0) {
        var tr = taskRowFor(a, ts);
        if (!tr && run.busy && a >= run.rows.length && Number(w.after_msg) > run.messages) { tr = flightRow(ts); }
        if (tr) {
          underTask = true;
          do { tr = tr.nextSibling; } while (tr && tr.classList && tr.classList.contains('aggroup'));
          return tr;
        }
        for (var j = a; j < rowNodes.length; j++) {
          if (rowNodes[j] && rowNodes[j].parentNode === log) { return rowNodes[j]; }
        }
      }
      return endRef && endRef.parentNode === log ? endRef : null;   // end of history / log
    }
    // A worker the live stream already rebuilt a group for (events arrived
    // during the fetch): its older delegations replay as their own groups;
    // the entries after its last agent_final belong to that live group and go
    // ABOVE its live rows (parked in a fragment, re-appended at the end).
    var lastFin = {}, parked = {};
    list.forEach(function (w, i) {
      var ag = w && w.d ? agentOf(w.d) : null;
      if (ag && w.ev === 'agent_final') { lastFin[ag.key] = i; }
    });
    Object.keys(groups).forEach(function (k) {
      if (groups[k] && groups[k].wrap.isConnected) { parked[k] = { g: groups[k], frag: null }; }
      delete groups[k];
    });
    // replayed tool calls must not count in the live run recap
    var rt = state.runTools ? state.runTools.map(function (t) { return { name: t.name, ok: t.ok }; }) : state.runTools;
    var rs = state.runStart;
    try {
      list.forEach(function (w, i) {
        try {
          if (!w || !w.d || typeof w.d !== 'object') { return; }
          var d = w.d, ag = agentOf(d);
          if (!ag) { return; }
          var p = parked[ag.key];
          // (same worker only: an id reused after a restart is someone else)
          if (p && !p.frag && p.g.fp === agFp(ag) && !(lastFin[ag.key] >= i)) {
            if (groups[ag.key] && groups[ag.key] !== p.g) { agAbandon(groups[ag.key]); }
            p.frag = document.createDocumentFragment();
            while (p.g.body.firstChild) { p.frag.appendChild(p.g.body.firstChild); }
            p.g.readGroup = null;
            groups[ag.key] = p.g;
          }
          var g0 = groups[ag.key], first = !!(p && p.frag && !p.placed), before = null;
          if (first || !(g0 && g0.wrap.isConnected && g0.fp === agFp(ag))) { before = slotFor(w); }
          if (first) {   // the live group moves under its task row
            p.placed = true;
            if (underTask) { agPlace(p.g.wrap, ag, before); }
          }
          agReplaySlot = { before: before, ts: Number(w.ts || d.ts) || 0 };
          switch (w.ev) {
            case 'tool_start':
              toolStart(d.name, d.args, d.id || d.call_id, ag);
              var ent = findOpenTool(String(d.name), ag.key);
              var t0 = Number(w.ts || d.ts);
              if (ent && t0 > 0) {   // real start: the row's stamp and ticker
                ent.el._t0 = t0 * 1000;
                var tst = ent.el.querySelector('.tstamp');
                if (tst) { tst.textContent = fmtTs(t0); tst.title = new Date(t0 * 1000).toLocaleString(); }
              }
              break;
            case 'tool_end': toolEnd(d.name, !!d.ok, d.result, d, ag); break;
            case 'info': agentInfo(ag, d.text || '', 'info'); break;
            case 'error': agentInfo(ag, d.text || d.error || d.message || 'error', 'err'); break;
            case 'diff': agentDiff(ag, d.path || '?', d.diff || ''); break;
            case 'media': mediaShot(d, ag); break;
            case 'agent_text': agentText(ag, d.text || '', false, d.cut ? d.len : 0); break;
            case 'agent_final': agentFinal(ag, d.text || '', d.ok !== false, '', d.len); break;
          }
        } catch (e) {
          if (window.console) { console.log('worker replay entry skipped:', e); }
        }
      });
    } finally {
      agReplaySlot = null;
      state.runTools = rt;
      state.runStart = rs;
      Object.keys(parked).forEach(function (k) {
        var p = parked[k];
        if (p.frag) {
          // a text in progress: its saved start and what arrived live are one block
          var tx = agLastRow(p.g), nx = p.frag.firstChild;
          while (nx && nx.classList.contains('agthink')) { nx = nx.nextSibling; }
          if (tx && nx && tx.__raw !== undefined && !tx.__short && nx.__raw !== undefined) {
            nx.__raw = liveMerge(tx.__raw, nx.__raw);
            p.g.body.removeChild(tx);
            agTextPaint(nx);
          }
          p.g.body.appendChild(p.frag);
        }
        // the live group keeps the key; a replayed leftover on it is dead
        if (groups[k] && groups[k] !== p.g) { agAbandon(groups[k]); }
        groups[k] = p.g;
      });
      // a finished worker's unclosed calls (stopped mid-tool): close them as
      // stopped so a later delegation's tool_end can't match a stale row
      Object.keys(state.openTools).forEach(function (nm) {
        var arr = state.openTools[nm];
        for (var i = arr.length - 1; i >= 0; i--) {
          var en = arr[i];
          if (en.done || !en.ag || !en.ag.done) { continue; }
          arr.splice(i, 1);
          en.done = true;
          en.el.classList.add('bad');
          var mk = en.el.querySelector('.tmark');
          if (mk) { mk.textContent = '\u25A0'; }
          var tel = en.el.querySelector('.telapsed');
          if (tel) { tel.remove(); }
        }
      });
    }
    // a group opened by live events whose worker is not in the log yet, while
    // the step's tools run: its task call started before this page connected
    if (run.flight) {
      var known = {};
      list.forEach(function (w) { var a = w && w.d ? agentOf(w.d) : null; if (a) { known[a.key] = 1; } });
      var loose = Array.prototype.some.call(log.children, function (n) {
        return n.classList.contains('aggroup') && !n.classList.contains('aglinked') && !known[n.getAttribute('data-agent')];
      });
      if (loose) { flightRow(0); }
    }
    Array.prototype.forEach.call(log.children, function (n) {
      if (n.classList.contains('aggroup')) { agLinkGroup(n); }
    });
  }

  // ---------- per-turn actions: fork from here / cut the chat after here ----------
  // Every user bubble gets both. Replayed rows know their turn (`turn` and
  // `turn_key` from /api/history); a bubble sent in this window looks its turn
  // up on click. The key lets the server refuse a turn that moved meanwhile.
  function turnNorm(s) { return String(s || '').replace(/\s+/g, ' ').trim(); }
  function turnResolve(bubble) {
    if (bubble._turn) { return Promise.resolve(bubble._turn); }
    return fetch(API + '/api/history?session=' + encodeURIComponent(state.chat)).then(function (r) {
      return r.json();
    }).then(function (d) {
      var rows = ((d && d.rows) || []).filter(function (r) { return r && r.role === 'user' && r.turn; });
      // newest first on both sides; the saved text may carry a prefix (project
      // knowledge, a mid-run marker), so it only has to END with the bubble's
      var bubbles = Array.prototype.slice.call(log.querySelectorAll('.msg.user:not(.queued)')).reverse();
      var at = rows.length - 1;
      for (var i = 0; i < bubbles.length; i++) {
        var mt = bubbles[i].querySelector('.msgtext');
        var want = turnNorm(mt && mt.textContent);
        var j = at;
        while (j >= 0 && want && turnNorm(rows[j].text).slice(-want.length) !== want) { j--; }
        if (j >= 0) { at = j - 1; }
        if (bubbles[i] === bubble) {
          if (j >= 0) { return { turn: rows[j].turn, key: rows[j].turn_key }; }
          break;
        }
      }
      throw new Error('this message is not in the saved conversation (yet)');
    });
  }
  function turnFail(e) { toast(String((e && e.message) || e)); }

  function turnCutAsk(bubble, opener) {
    if (bubble.querySelector('.turnask')) { return; }
    if (state.busy) { toast('stop the run first', 'info'); return; }
    var sid = state.chat;
    var ask = el('div', 'turnask');
    ask.setAttribute('role', 'group');
    ask.setAttribute('aria-label', 'Confirm: cut chat after here');
    ask.appendChild(el('div', undefined, 'Remove every message after this turn from the chat? ' +
      'The full chat is archived first (History). Files on disk are not changed; /rewind does that.'));
    var yes = el('button', 'hbtn', 'Cut chat');
    var nope = el('button', 'hbtn', 'Cancel');
    yes.type = nope.type = 'button';
    ask.appendChild(yes);
    ask.appendChild(nope);
    function close() { ask.remove(); try { opener.focus(); } catch (e) { /* gone */ } }
    nope.addEventListener('click', close);
    ask.addEventListener('keydown', function (e) {
      // consumed: Esc must not also stop a run (chat.js document handler)
      if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(); }
    });
    yes.addEventListener('click', function () {
      yes.disabled = true;
      turnResolve(bubble).then(function (t) {
        return postJson('/api/chat/cut', { session: sid, turn: t.turn, key: t.key });
      }).then(function (x) {
        if (!x.ok) { throw new Error('not cut: ' + (x.d.error || 'server too old?')); }
        toast('chat cut: ' + x.d.removed + (x.d.removed === 1 ? ' message removed' : ' messages removed') + ', the full chat is in History', 'good');
        // the server's event does this in every window; here too if it is late
        if (state.chat === sid) { historyReload(x.d); }
      }).catch(function (e) { yes.disabled = false; turnFail(e); });
    });
    bubble.appendChild(ask);
    nope.focus();
  }

  function turnActs(bubble, turn, key) {
    if (turn) { bubble._turn = { turn: turn, key: key }; }
    if (bubble.querySelector('.turnacts')) { return; }
    var box = el('div', 'turnacts');
    function btn(text, title, run) {
      var b = el('button', 'turnact', text);
      b.type = 'button';
      b.title = title;
      b.setAttribute('aria-label', title);
      b.addEventListener('click', function () { run(b); });
      box.appendChild(b);
    }
    btn('Fork from here', 'Fork from here: new chat with the messages up to and including this turn', function (b) {
      var sid = state.chat;
      b.disabled = true;
      turnResolve(bubble).then(function (t) {
        var c = (state.chats || []).filter(function (k) { return k && k.id === sid; })[0];
        forkChat(c || { id: sid, title: '' }, t);
      }).catch(turnFail).then(function () { b.disabled = false; });
    });
    btn('Cut chat after here', 'Cut chat after here: remove later messages (archived first, files are not changed)',
      function (b) { turnCutAsk(bubble, b); });
    bubble.appendChild(box);
  }
  // bubbles made by Send (media.js addUser) get the same buttons
  new MutationObserver(function (muts) {
    muts.forEach(function (m) {
      Array.prototype.forEach.call(m.addedNodes, function (n) {
        if (n.classList && n.classList.contains('msg') && n.classList.contains('user')) { turnActs(n); }
      });
    });
  }).observe(log, { childList: true });

  // The saved conversation got shorter (cut here or in another window): show it
  // again. The event and the POST reply both land here; `archived` is unique.
  var lastReload = '';
  // banner: the line over the replay (default: a cut after a turn)
  function historyReload(d, banner) {
    var id = String((d && d.archived) || '');
    if (id && id === lastReload) { return; }
    lastReload = id;
    var staged = state.pending;      // images picked for the next message stay
    state.pending = [];
    resetChatView();
    state.pending = staged;
    renderChips();
    loadHistory(banner || ('— chat cut after turn ' + d.turn + '; the full chat is in History —'));
    refreshState();
    fetchAgents();
    fetchJobs();
  }

  // ---------- replay the saved conversation (restart must not blank the chat) ----------
  // Thinking that came before a saved row (server field `reasoning`, absent on
  // old servers): the same details.think DOM as the live stream (media.js
  // assistantEl/closeAssistant), already sealed and collapsed.
  function hasThink(r) {
    return typeof r.reasoning === 'string' && !!r.reasoning.trim();
  }
  function replayThink(text) {
    var s = String(text || '');
    var think = el('details', 'think');
    think.style.display = state.showThinking ? '' : 'none';
    think.appendChild(el('summary', 'thinksum', '\ud83d\udcad thought (' + fmtTok(s.length) + ' chars)'));
    think.appendChild(el('div', 'thinkbody', s.length > 40000 ? s.slice(-40000) : s));
    return think;
  }

  // snap = the server's text up to its snapshot; cur = what live events gave
  // this view since the SSE (re)connected, i.e. a tail that may overlap the
  // snapshot's end. Result: snap + the part of cur the snapshot lacks.
  function liveMerge(snap, cur) {
    if (!snap) { return cur; }
    if (!cur) { return snap; }
    var k = Math.min(snap.length, cur.length, 20000);
    for (; k > 0; k--) {
      if (snap.slice(snap.length - k) === cur.slice(0, k)) { break; }
    }
    return snap + cur.slice(k);
  }
  // hand the in-flight step to the live bubble state (media.js assistantEl,
  // flushThink, scheduleLiveMd): later SSE events append to the same blocks
  function restoreLive(lr, lt) {
    var a = assistantEl();
    if (lr) {
      var th = liveMerge(lr, a.thinkText);
      a.thinkChars += th.length - a.thinkText.length;
      a.thinkText = th;
      if (!thinkRaf) { thinkRaf = requestAnimationFrame(flushThink); }
    }
    if (lt) {
      // merged always ends with (raw + pendingDelta): keep the pending tail
      // where it is, flushDelta appends it on the next frame
      var cur = a.raw + pendingDelta;
      var tx = liveMerge(lt, cur);
      a.raw = tx.slice(0, tx.length - pendingDelta.length);
      if (a.raw) {
        a.got = true;
        if (!a.rendered) { a.text.textContent = a.raw; }
        scheduleLiveMd(a);
      }
    }
  }

  // a finished assistant bubble from a saved row
  function histBubble(r) {
    var b = el('div', 'msg assistant finished'), txt = String(r.text || '');
    if (hasThink(r)) { b.appendChild(replayThink(r.reasoning)); }
    if (!txt.trim() && hasThink(r)) { b.classList.add('thinkonly'); }
    else {
      var bt = el('div', 'msgtext', txt);
      if (window.mdRender && txt) { try { window.mdRender(txt, bt); } catch (e) { /* raw */ } }
      b.appendChild(bt);
    }
    if (r.ts || r.model) {
      var ts = r.ts ? tsSpan(r.ts) : el('div', 'msgts', '');
      if (r.model) {
        var ms = el('span', 'msgmodel', ' · ' + r.model);
        ms.title = 'model that generated this message';
        ts.appendChild(ms);
      }
      b.appendChild(ts);
    }
    return b;
  }

  // ---------- steps that arrived live while history was being fetched ----------
  // The stream opens before the fetch, so a step can be in the log AND in the
  // rows. Both sides are cut into steps ({text, tools}), and the live steps
  // that repeat the newest rows are found as an overlap of the two lists, by
  // text and tool-call id. A step that does not match is never touched.
  function liveSteps() {
    var out = [], cur = null, a = state.assistant;
    function step(root) {
      cur = { root: root, text: (root && root.__raw) || '', think: (root && root.__think) || '', tools: [], at: null };
      out.push(cur);
    }
    Array.prototype.forEach.call(log.children, function (n) {
      var c = n.classList;
      if (c.contains('msg')) {
        if (c.contains('queued')) { return; }
        cur = null;
        if (c.contains('assistant') && !(a && a.root === n)) { step(n); }
        return;
      }
      var trs = c.contains('toolrow') ? [n] : c.contains('readgroup') ? n.querySelectorAll('.toolrow') : [];
      Array.prototype.forEach.call(trs, function (t) {
        if (!cur) { step(null); }
        if (!cur.at) { cur.at = n; }
        if (!t.classList.contains('tooldraft')) { cur.tools.push({ el: t, top: n }); }
      });
    });
    return { steps: out, draft: !!log.querySelector(':scope > .tooldraft'),
             open: { text: (a ? a.raw : '') + pendingDelta, think: a ? a.thinkText : '' } };
  }
  // open: the step's tools are still running, its row says nothing about them
  function rowSteps(rows, lastOpen) {
    var out = [], cur = null;
    rows.forEach(function (r, i) {
      if (!r || typeof r !== 'object') { return; }
      if (r.role === 'user') { cur = null; return; }
      if (r.role === 'assistant') {
        out.push(cur = { at: i, text: String(r.text || ''), tools: [],
                         open: r.inflight === true || (lastOpen && i === rows.length - 1) });
        return;
      }
      if (!cur || hasThink(r)) { out.push(cur = { at: null, text: '', tools: [], open: false }); }
      cur.tools.push({ i: i, r: r });
    });
    return out;
  }
  // first: the page may have connected in the middle of this one, so its live
  // side can miss the start of the text and the first calls
  function stepMatch(L, S, first) {
    var lt = turnNorm(L.text), st = turnNorm(S.text);
    if (lt !== st && !(first && (!lt || st.slice(-lt.length) === lt))) { return false; }
    if (S.open && !S.tools.length) { return true; }
    var off = S.tools.length - L.tools.length;
    if (off < 0 || (off && !first)) { return false; }
    if (!L.tools.length) { return !!lt && lt === st && !S.tools.length; }
    return L.tools.every(function (t, j) {
      var r = S.tools[off + j].r, nm = t.el.querySelector('.tname');
      return t.el.__cid && r.id ? t.el.__cid === String(r.id) : !!nm && nm.textContent === String(r.name);
    });
  }
  // Returns {k, skip}: k = live steps that are in the rows too; skip[i] = the
  // live node that already shows rows[i]. The first step's text comes from the
  // row (whole), every other part stays live, where later events reach it.
  function dropShown(rows, live, lastOpen) {
    var Ls = live.steps, Ss = rowSteps(rows, lastOpen), n = Ss.length, skip = {}, k, i;
    for (k = Math.min(Ls.length, n); k > 0; k--) {
      for (i = 0; i < k && stepMatch(Ls[i], Ss[n - k + i], i === 0); i++) { /* count */ }
      if (i === k) { break; }
    }
    Ls.slice(0, k).forEach(function (L, x) {
      var S = Ss[n - k + x], row = S.at === null ? null : rows[S.at], off = S.tools.length - L.tools.length;
      L.tools.forEach(function (t, j) {
        var s = S.tools[off + j];
        if (!s) { return; }
        // a stand-in for a call whose start was missed (chat.js toolEnd): the
        // saved row knows more
        if (!x && t.el._args && t.el._args.note === 'reconnected' && t.el === t.top && !agIsTaskRow(t.el)) { t.el.remove(); return; }
        skip[s.i] = { node: t.top, think: !x && !L.root };
      });
      if (row && x) { if (L.root) { skip[S.at] = { node: L.root }; } }
      else if (row) {
        if (L.root) {
          if (!hasThink(row) && L.think) { row.reasoning = L.think; }
          L.root.remove();
        }
      } else if (!x && L.root && S.tools[0] && hasThink(S.tools[0].r) && S.tools[0].r.reasoning.length > L.think.length) {
        // thinking only: the live block may lack its start
        var old = L.root.querySelector('.think');
        if (old) { L.root.replaceChild(replayThink(S.tools[0].r.reasoning), old); }
      }
    });
    // the text is here but its tool_start is not yet: the row shows it, and
    // the tool row will follow below
    var last = Ss[n - 1], ot = turnNorm(live.open.text);
    if (!Ls.length && last && last.open && ot && ot === turnNorm(last.text)) {
      if (rafPending) { cancelAnimationFrame(rafPending); rafPending = 0; }
      pendingDelta = '';
      if (state.assistant) { state.assistant.root.remove(); state.assistant = null; }
    }
    return { k: k, skip: skip };
  }
  // The snapshot's step went on to its tools before the reply was processed,
  // and no row has it: show it finished above its first tool row, with what
  // the stream added after the snapshot. false = no tool row to put it above.
  function insertLost(lr, lt, live) {
    var f = live.steps.filter(function (s) { return s.at; })[0];
    if (!f) { return false; }
    // the whole step came over the stream (a later step is matched only by a
    // start long enough to mean something)
    function has(key, snap) {
      var s = turnNorm(snap);
      return live.steps.concat([live.open]).some(function (x) {
        return x[key] && (x === f || s.length >= 8) &&
          (turnNorm(x[key]).indexOf(s) === 0 || (key === 'think' && x[key].length >= 40000));
      });
    }
    var needT = !!lt.trim() && !has('text', lt), needR = !!lr.trim() && !has('think', lr);
    if (!needT && !needR) { return true; }
    var b = histBubble({ text: needT ? liveMerge(lt, f.text) : f.text,
                         reasoning: needR ? liveMerge(lr, f.think) : f.think,
                         ts: Date.now() / 1000, model: state.assistantModel });
    log.insertBefore(b, f.root || f.at);
    if (f.root) { f.root.remove(); }
    return true;
  }

  function loadHistory(banner) {
    var sid = state.chat;     // a late reply for a chat we left must not render
    // Claim this view generation: es.onopen won't replay it again, and a reply
    // that lands after another resetChatView (gen moved on) is discarded.
    var gen = viewGen;
    replayedGen = gen;
    replayGen = gen;          // done events hold until this replay settles
    var anchor = log.firstChild;   // history lands ABOVE anything made meanwhile
    var toolSeq0 = state.mainToolSeq || 0;   // main-agent tool_starts seen so far (core.js sseEvent)
    // The server's history view lists a call still awaiting its result as
    // '(stopped here)' whether the run died or is still going. Ask whether
    // this chat is busy (state.busy may not be known yet right after a
    // reload) so those trailing rows can render as RUNNING instead.
    var busyP = fetch(API + '/api/state?session=' + encodeURIComponent(sid)).then(function (r) {
      return r && r.ok ? r.json() : null;
    }).then(function (s) { return !!(s && s.busy === true); }, function () { return false; });
    var histP = fetch(API + '/api/history?session=' + encodeURIComponent(sid)).then(function (r) {
      if (!r.ok) { throw new Error('HTTP ' + r.status); }
      return r.json();
    });
    Promise.all([histP, busyP]).then(function (both) {
      var d = both[0];
      var runBusy = !!state.busy || both[1] || (state.chats || []).some(function (c) {
        return c && String(c.id) === String(sid) && c.busy === true;
      });
      // index of the first row of the trailing run of non-message rows: only
      // those can be the pending calls of a run still in progress
      var tailFrom = d && Array.isArray(d.rows) ? d.rows.length : 0;
      while (tailFrom > 0) {
        var tr0 = d.rows[tailFrom - 1];
        if (!tr0 || typeof tr0 !== 'object' || tr0.role === 'user' || tr0.role === 'assistant') { break; }
        tailFrom--;
      }
      // A newer replay owns the queue now; this stale path must not flush it.
      if (sid !== state.chat || gen !== viewGen) { flushPendingDones(gen); return; }
      // The main agent's step in flight (server `live`: thinking + partial
      // answer so far). It goes into the LIVE bubble (state.assistant) so the
      // next reasoning / delta events continue the very same blocks. A fresh
      // bubble is pushed at the log's end now; the history chunks below
      // splice in ABOVE it. If live events already built the bubble during
      // the fetch, that bubble is kept and only the head it missed is
      // prepended (liveMerge), never a second copy. When a tool call began
      // meanwhile that step is over: its text comes from its row, or, if no
      // row has it, from the snapshot (insertLost). Old servers: no `live`.
      var rows = d && d.ok && Array.isArray(d.rows) ? d.rows : [];
      var lastRow = rows[rows.length - 1];
      var inflight = lastRow && lastRow.inflight === true ? lastRow : null;
      var lv = runBusy && d && d.ok && d.live && typeof d.live === 'object' ? d.live : {};
      var lr = typeof lv.reasoning === 'string' ? lv.reasoning : '';
      var lt = typeof lv.text === 'string' ? lv.text : '';
      if (inflight) {   // the same step in both: the row is enough
        if (turnNorm(inflight.text).indexOf(turnNorm(lt)) === 0) { lt = ''; }
        if (turnNorm(inflight.reasoning).indexOf(turnNorm(lr)) === 0) { lr = ''; }
      }
      var skip = {};
      try {
        var live = liveSteps();
        var shown = dropShown(rows, live, runBusy && !lr && !lt);
        skip = shown.skip;
        if (lr || lt) {
          if ((state.mainToolSeq || 0) === toolSeq0 && !live.draft) { restoreLive(lr, lt); }
          else if (!shown.k && !insertLost(lr, lt, live)) { restoreLive(lr, lt); }
        }
      } catch (e) {
        if (window.console) { console.log('live step restore failed:', e); }
        cons('live step restore failed: ' + (e && e.message ? e.message : e), 'bad');
      }
      anchor = log.firstChild;   // everything in the log so far is live
      if (!d || !d.ok || !(d.rows || []).length) { flushPendingDones(gen); return; }
      // Chunked replay: a heavy chat (hundreds of rows, markdown per bubble)
      // must not block the UI thread in one pass. Build nodes in per-frame
      // slices inside a fragment spliced in ABOVE the live nodes — push()
      // would append below them and scramble the order.
      var frag = document.createDocumentFragment();
      // rowNodes[i] = the node of d.rows[i]: worker groups land by `after`
      var rowNodes = [], lastNode = null;
      function emit(node) { frag.appendChild(node); lastNode = node; }
      emit(el('div', 'line info', banner || ('— restored ' + d.messages +
        ' saved messages from before the restart —')));
      if (d.messages > d.rows.length) {
        emit(el('div', 'line info', '(showing the most recent ' + d.rows.length + ' entries)'));
      }
      var i0 = 0;
      function buildChunk() {
        // re-check on EVERY frame: a chat switch mid-replay must stop this
        // loop, or the old chat's rows keep splicing into the new chat's log
        if (sid !== state.chat || gen !== viewGen) { return; }
        var t0 = Date.now();
        while (i0 < d.rows.length) {
          var r = d.rows[i0++];
          if (!r || typeof r !== 'object') { continue; }  // one bad row must not kill the replay
          var sk = skip[i0 - 1];
          if (sk) {   // a live node below shows this row already
            if (sk.think && hasThink(r)) { emit(histBubble({ reasoning: r.reasoning })); }
            if (agIsTaskRow(sk.node)) { sk.node._taskRow = true; }
            rowNodes[i0 - 1] = sk.node;
            continue;
          }
        if (r.role === 'user') {
          var ub = el('div', 'msg user');
          // content may be a plain string or a parts array with image
          // data_urls (or the disk stub) — render thumbnails either way
          var up = userRowParts(r);
          // read_image hands its picture to the model as a user message: show
          // it under the call that opened it, as live, not as the user's words
          var shotRow = shotRowFor(up, d.rows, rowNodes, i0 - 1);
          if (shotRow) {
            shotRow.appendChild(imageBlock(up.thumbs, up.stubs));
            rowNodes[i0 - 1] = lastNode;
            if (Date.now() - t0 > 12) { break; }
            continue;
          }
          if (up.thumbs.length || up.stubs.length) { ub.appendChild(imageBlock(up.thumbs, up.stubs)); }
          if (up.text) { ub.appendChild(el('div', 'msgtext', up.text)); }
          if (r.ts) { ub.appendChild(tsSpan(r.ts)); }
          turnActs(ub, r.turn, r.turn_key);
          emit(ub);
        } else if (r.role === 'assistant') {
          emit(histBubble(r));
          // remember the RAW text of the newest assistant row: a done/turn
          // event repeating it (mid-run reload) must not print it twice
          if (String(r.text || '').trim()) { lastFinal = r.text; }
        } else {
          // thinking before a tool-calls-only message rides on its first tool row
          if (hasThink(r)) {
            var tb = el('div', 'msg assistant finished thinkonly');
            tb.appendChild(replayThink(r.reasoning));
            emit(tb);
          }
          var tr = makeToolRow(String(r.name || '?'), r.args || {});
          // GET /api/toolcall finds the uncut call from these (chat.js fullTextBtn)
          if (r.id) { tr.__cid = String(r.id); tr.__mi = r.mi; }
          var res = String(r.result || '');
          // a pending call of the run still in progress: a RUNNING row,
          // registered as open so the live tool_end closes it normally
          var running = runBusy && i0 > tailFrom && res.indexOf('(stopped here)') === 0;
          if (!running) {
            var tsp = tr.querySelector('.telapsed');   // replayed rows are finished:
            if (tsp) { tsp.remove(); }                 // no live "0s" ticker on them
          } else if (Number(r.ts) > 0) {
            tr._t0 = Number(r.ts) * 1000;              // the ticker counts from the real start
          }
          if (r.ts) {                                // server ts beats the live stamp
            var tst = tr.querySelector('.tstamp');
            if (tst) { tst.textContent = fmtTs(r.ts); tst.title = new Date(r.ts * 1000).toLocaleString(); }
          } else {
            var tst0 = tr.querySelector('.tstamp');  // old session without ts: no fake stamp
            if (tst0) { tst0.remove(); }
          }
          if (running) {
            var nm = String(r.name || '?');
            (state.openTools[nm] || (state.openTools[nm] = [])).push(
              { el: tr, done: false, group: null, args: r.args || {}, ak: null, ag: null });
            emit(tr);
            rowNodes[i0 - 1] = lastNode;
            continue;
          }
          var stopped = res.indexOf('(stopped here)') === 0 || res.indexOf('[stopped') === 0;
          // the live rules (chat.js toolOutcome): denied = ✖, past tense only
          // when it went well, todo plan line, quiet task row
          toolOutcome(tr, String(r.name || '?'), r.args || {},
                      !stopped && resultOk(r.ok, res), res, stopped ? '■' : undefined);
          emit(tr);
          // the task row counts its worker groups, which replayWorkers adds later
          if (String(r.name) === 'task') { tr._taskRow = true; }
        }
          rowNodes[i0 - 1] = lastNode;
          if (Date.now() - t0 > 12) { break; }   // ~12ms slice per frame, then yield
        }
        // splice this slice in; the fragment is empty afterwards and refills.
        // The captured anchor may have been removed meanwhile (hideEmpty drops
        // the empty-state node the moment a live node arrives) — then history
        // belongs above every live node, i.e. at position 0.
        var ref = (anchor && anchor.parentNode === log) ? anchor : log.firstChild;
        if (ref && ref === logMarker) { ref = ref.nextSibling; }   // history stays under it
        log.insertBefore(frag, ref);
        hideEmpty();
        if (i0 < d.rows.length) { requestAnimationFrame(buildChunk); return; }
        // workers' groups: rebuilt in place, before the forced scroll below
        replayWorkers(d.workers, rowNodes, lastNode ? lastNode.nextSibling : null,
          { rows: d.rows, messages: Number(d.messages) || 0, busy: runBusy, flight: runBusy && !!inflight });
        // now that the groups sit under their task rows: the quiet summary
        Array.prototype.forEach.call(log.querySelectorAll('.toolrow'), function (tr) {
          if (tr._taskRow) { taskSummary(tr); }
        });
        pruneLog(true);   // a long conversation replays into the same bounded log
        scrollToBottom(true);
        cons('chat replayed from the saved session (' + d.messages + ' messages)', 'dim');
        flushPendingDones(gen);
      }
      buildChunk();
    }).catch(function (e) {
      // a failed replay used to be console-only: the chat looked silently empty
      if (window.console) { console.log('history replay failed:', e); }
      if (sid === state.chat && gen === viewGen) {
        toast('history unavailable: ' + (e && e.message ? e.message : e));
      }
      flushPendingDones(gen); });
  }
