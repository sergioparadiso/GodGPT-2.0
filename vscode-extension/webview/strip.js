/* GodGPT2 chat webview — strip.js. pinned worker strip + background jobs strip (Chat tab): rows, timers, fetchJobs.
 * Plain classic script (no build step): top-level vars/functions are globals
 * shared with the other webview/*.js files, loaded in order after md.js. */
'use strict';

  // ---------- pinned worker strip (Chat tab) ----------
  var wsTimer = 0;
  // wsOpen and wsChev are declared in core.js (same global scope)
  function workerRows() {
    // every agent except the main one (no parent = main); this chat only —
    // the Agents tab 'all' scope mixes other chats' records into state.agents
    return Object.keys(state.agents).map(function (k) { return state.agents[k]; })
      .filter(function (r) { return r.parent !== null && r.parent !== undefined; })
      .filter(function (r) { return !r.chat || r.chat === state.chat; })
      .sort(function (a, b) { return String(a.id).localeCompare(String(b.id), undefined, { numeric: true }); });
  }
  function agoText(ms) {
    var s = Math.max(0, Math.round(ms / 1000));
    if (s < 60) { return s + 's'; }
    var m = Math.floor(s / 60);
    if (m < 60) { return m + 'm' + ('0' + (s % 60)).slice(-2); }
    return Math.floor(m / 60) + 'h' + ('0' + (m % 60)).slice(-2);
  }
  // The waiting line: when the orchestrator is blocked on workers the log
  // goes silent, and silence reads as a hang. One quiet live line under the
  // last row says who is working and for how long (design pass v1.0.2).
  var waitLine = null;
  function anchorWaitLine() {
    // under the LAST tool row, not the bottom of the log: in a long
    // conversation the bottom is far from the delegation being awaited
    // direct children only: rows nested in a .readgroup/.aggroup are not
    // log's children, and log.insertBefore(x, nested.nextSibling) throws
    var rows = log.querySelectorAll(':scope > .toolrow, :scope > .trow, :scope > .worksum, :scope > .line, ' +
      ':scope > .readgroup, :scope > .aggroup');
    var anchor = rows.length ? rows[rows.length - 1] : null;
    // already there: leave the DOM alone (this runs on every worker event)
    if (waitLine.parentNode === log && (anchor ? anchor.nextSibling === waitLine : log.lastChild === waitLine)) { return; }
    if (anchor && anchor.nextSibling) { log.insertBefore(waitLine, anchor.nextSibling); }
    else { log.appendChild(waitLine); }
  }
  function updateWaitingLine(liveCount) {
    // live workers exist only while a run is alive — do NOT also require
    // state.busy: a run started outside this window (API, another tab) has
    // workers here but may not have flipped busy yet (design review v32)
    if (liveCount > 0) {
      if (!waitLine || !waitLine.parentNode) {
        waitLine = el('div', 'waitingline');
      }
      var wt = '⏳ waiting for ' + liveCount + ' worker' +
        (liveCount > 1 ? 's' : '') + '… their live progress is in the strip above ' +
        '(click a row to jump to its card)';
      if (waitLine.textContent !== wt) { waitLine.textContent = wt; }
      anchorWaitLine();
      // the waiting line re-anchors on its own timer — never yank the view
      scrollToBottom();
    } else if (waitLine && waitLine.parentNode) {
      waitLine.parentNode.removeChild(waitLine);
    }
  }

  // keyed worker-strip rows: chat:id -> {row, icon, id, job, doing, meta, r}
  var wsRowMap = {};
  function wsRowKey(r) { return String(r.chat || state.chat) + ':' + String(r.id); }
  function wsSetText(node, txt) {
    if (node.textContent !== txt) { node.textContent = txt; }
    node.hidden = !txt;   // optional spans (job/doing) vanish when empty
  }
  function wsMakeRow() {
    var o = { r: null };
    o.row = el('button', 'wsrow');
    o.row.type = 'button';
    o.icon = el('span', 'wsicon');
    o.id = el('span', 'wsid');
    o.job = el('span', 'wsjob');
    o.doing = el('span', 'wsdoing');
    o.meta = el('span', 'wsmeta');
    [o.icon, o.id, o.job, o.doing, o.meta].forEach(function (s) { o.row.appendChild(s); });
    // the record's own chat: ids collide across chats (main, 1, 2… in each);
    // o.r is refreshed every render so the handler never goes stale
    o.row.addEventListener('click', function () {
      if (!o.r) { return; }
      // its card in this chat; no card (dropped from the view): the transcript
      if (jumpToWorker(agKey(o.r.chat || state.chat, o.r.id))) { return; }
      showTab('agents');
      openTranscript(String(o.r.id), o.r.chat);
    });
    return o;
  }
  // a strip-hosted batch line must keep the strip visible: a fan-out whose
  // worker records have not landed yet is exactly the case that needs it
  function batchWantsStrip() {
    var m = batchMap(), now = Date.now();
    return Object.keys(m).some(function (k) {
      var b = m[k];
      return b && b.host === 'strip' && b.node && b.node.wrap.parentNode &&
        (!b.final || now - (b.seenAt || 0) < 60000);
    });
  }
  function renderWorkers() {
    var rows = workerRows();
    var live = rows.filter(function (r) { return r.status === 'running' || r.status === 'idle'; });
    // show whenever this chat has any workers (running or finished) so they
    // stay pinned and clickable; auto-collapse when the run ends to save space
    var show = rows.length > 0 || batchWantsStrip();
    var runAlive = state.busy || live.length > 0;
    // design: while the orchestrator is blocked on workers, the log itself
    // must say WHY it is quiet — one live line under the last tool row
    updateWaitingLine(runAlive ? live.length : 0);
    workerPanel.classList.toggle('hidden', !show);
    // auto-collapse at the moment the run finishes, not on every later render:
    // opened afterwards (or toggled during the run) it stays as the user left
    // it. The next run unfolds it again unless the user had closed it.
    if (runAlive !== wsWasAlive) {
      wsWasAlive = runAlive;
      if (!runAlive) { if (!wsUserSet) { setWsOpen(false); } }
      else if (wsOpen || !wsUserSet) { wsUserSet = false; setWsOpen(true); }
    }
    if (!show) {
      if (wsTimer) { clearInterval(wsTimer); wsTimer = 0; }
      return;
    }
    wsCount.textContent = live.length + ' running · ' + rows.length + ' total';
    // rows are keyed by chat:id and updated in place (like agents.js
    // agMakeRow): rebuilding them every tick dropped keyboard focus and ate
    // clicks that landed mid-rebuild
    var seen = {};
    var badW = batchBadWorkers();   // swarm batch: failed/timeout workers stand out
    rows.forEach(function (r, i) {
      var k = wsRowKey(r);
      seen[k] = true;
      var o = wsRowMap[k] || (wsRowMap[k] = wsMakeRow());
      o.r = r;
      var cls = 'wsrow st-' + (r.status || 'idle');
      if (badW[String(r.id)]) { cls += ' wsb-' + badW[String(r.id)]; }
      if (o.row.className !== cls) { o.row.className = cls; }
      // same per-worker hue as its chat badge/group and its board chip
      o.row.style.setProperty('--ag', agColor(agKey(r.chat || state.chat, r.id)));
      wsSetText(o.icon, STATUS_ICON[r.status] || '○');
      wsSetText(o.id, '#' + r.id);
      wsSetText(o.job, (r.job || r.label) ? String(r.job || r.label) : '');
      // live activity: what this worker is in right now (thinking… / calling X)
      wsSetText(o.doing, (r.doing && (r.status === 'running' || r.status === 'idle')) ? String(r.doing) : '');
      var meta = (Number(r.steps || 0)) + ' steps · ' + Number(r.tool_calls || 0) + ' tools · ' + fmtTok(r.tokens) + ' tok';
      // the server's clock (agents.js agElapsed); an older server sends none:
      // time since this window first saw the worker
      var elp = agElapsed(r);
      if (elp) { meta += ' · ' + agoText(elp.live ? Date.now() - elp.t0 : elp.ms); }
      else if (r.status === 'running' && r.seenAt) { meta += ' · ' + agoText(Date.now() - r.seenAt); }
      wsSetText(o.meta, meta);
      var ttl = (r.job || r.label || ('worker #' + r.id)) + ' — click to jump to its card in the chat';
      if (o.row.title !== ttl) { o.row.title = ttl; }
      // move only when out of place: re-inserting a focused node blurs it
      if (wsBody.children[i] !== o.row) { wsBody.insertBefore(o.row, wsBody.children[i] || null); }
    });
    Object.keys(wsRowMap).forEach(function (k) {
      if (!seen[k]) {
        var gone = wsRowMap[k].row;
        if (gone.parentNode) { gone.parentNode.removeChild(gone); }
        delete wsRowMap[k];
      }
    });
    if (!wsTimer) { wsTimer = setInterval(renderWorkers, 5000); }  // keep elapsed honest
  }

  // ---------- swarm batch progress (SSE 'batch', /api/state batches) ----------
  // One task-tool fan-out = one batch: '⚡ swarm 5/8 · 1 failed · 1:12' with a
  // thin bar. It rides the delegation group's head when the payload's owner
  // maps to a worker group on screen, otherwise the worker strip's own box, so
  // a fan-out never looks like a frozen UI. A final payload freezes the line
  // as a summary; frozen lines of this chat stay until the view resets.
  var wsBatchBox = null;      // div.wsbbatches, lives inside workerPanel
  var batchTimer = 0;
  var BAD_WST = { limit: 1, stuck: 1, stopped: 1, error: 1, timeout: 1 };
  // keyed 'chat:batch' -> {batch, owner, label, total, done, failed, running,
  // queued, final, elapsed|t0, workers, node, host, gen, seenAt}. Deliberately
  // NOT state.batches: that name is the /api/state array handed to batchesResync.
  function batchMap() { return state.batchLines || (state.batchLines = {}); }
  function batchKey(b) { return String(b.chat || state.chat) + ':' + String(b.batch); }
  // 'm:ss' for a batch clock (the spec's 1:12), not the recap pill's 1m 12s
  function batchClock(sec) {
    sec = Math.max(0, Math.round(Number(sec) || 0));
    return Math.floor(sec / 60) + ':' + ('0' + (sec % 60)).slice(-2);
  }
  // owner -> a delegation group on screen. The server may name the owner as a
  // hub id, a 'chat/id' key or the main agent; anything unmapped returns null.
  function batchGroup(b) {
    var own = b.owner;
    if (own === undefined || own === null || own === '') { return null; }
    var id = own;
    if (typeof own === 'object') { id = own.id !== undefined ? own.id : own.key; }
    if (id === undefined || id === null || id === '') { return null; }
    var chat = (typeof own === 'object' && own.chat) ? String(own.chat) : String(b.chat || state.chat);
    var g = agGroups()[agKey(chat, id)];
    return (g && g.wrap && g.wrap.isConnected) ? g : null;
  }
  function batchMakeNode() {
    var wrap = el('div', 'wsbatch');
    var txt = el('span', 'wsbtext', '⚡ swarm…');
    var bar = el('div', 'wsbbar');
    var fill = el('i');
    bar.appendChild(fill);
    wrap.appendChild(txt);
    wrap.appendChild(bar);
    return { wrap: wrap, txt: txt, fill: fill };
  }
  // the one line + bar of a batch: '⚡ swarm 5/8 · 1 failed (1 timeout) · 1:12'
  function batchPaint(b) {
    if (!b.node) { b.node = batchMakeNode(); }
    var total = Number(b.total || 0), done = Number(b.done || 0), failed = Number(b.failed || 0);
    var timeouts = 0;
    (b.workers || []).forEach(function (w) { if (w && w.status === 'timeout') { timeouts++; } });
    var parts = ['⚡ swarm ' + done + '/' + total];
    if (failed) {
      if (timeouts) { parts.push(failed + ' failed (' + timeouts + ' timeout' + (timeouts > 1 ? 's' : '') + ')'); }
      else { parts.push(failed + ' failed'); }
    }
    if (b.running) { parts.push(b.running + ' running'); }
    if (b.final) {
      if (!failed && !timeouts) { parts = ['⚡ swarm ' + done + '/' + total + ' ✔']; }
      else if (failed && timeouts && failed === timeouts) { parts = ['⚡ swarm ' + done + '/' + total + ' · ' + failed + ' timeout' + (failed > 1 ? 's' : '')]; }
      else if (failed) { parts = ['⚡ swarm ' + done + '/' + total + ' · ' + failed + ' failed' + (timeouts ? ' (' + timeouts + ' timeout' + (timeouts > 1 ? 's' : '') + ')' : '')]; }
    } else if (b.elapsed !== undefined || b.t0) {
      parts.push(batchClock(b.elapsed !== undefined ? b.elapsed
        : (Date.now() - b.t0) / 1000));
    }
    b.node.txt.textContent = parts.join(' · ');
    var lab = String(b.label || '');
    b.node.wrap.title = (lab ? lab + ' — ' : '') + 'swarm fan-out: ' + done + ' done, ' +
      failed + ' failed' + (timeouts ? ' (' + timeouts + ' timeout' + (timeouts > 1 ? 's' : '') + ')' : '') +
      (b.running ? ', ' + b.running + ' running' : '') +
      (b.queued ? ', ' + b.queued + ' queued' : '') + (b.final ? ' — finished' : '');
    var fin = Math.min(total, done + failed);
    b.node.fill.style.width = total > 0 ? Math.round((fin / total) * 100) + '%' : '0%';
    b.node.wrap.classList.toggle('final', !!b.final);
    b.node.wrap.classList.toggle('hasfail', !!(failed || timeouts));
    // the failed / timed-out workers by name, one click away in the title
    var bad = (b.workers || []).filter(function (w) { return w && BAD_WST[w.status]; });
    if (bad.length) {
      b.node.txt.title = bad.slice(0, 8).map(function (w) {
        return '#' + (w.i !== undefined ? w.i : '?') + ' ' + (w.label || '') + ' ' + w.status;
      }).join('\n');
    } else if (b.node.txt.title) {
      b.node.txt.removeAttribute('title');
    }
    return b.node.wrap;
  }
  // where it goes: the delegation group head when mappable, else the strip box
  function batchPlace(b) {
    var node = batchPaint(b);
    var g = batchGroup(b);
    if (g) {
      var head = g.head || g.wrap.querySelector('.aggh');
      if (head) {
        head.classList.add('hasbatch');
        if (node.parentNode !== head) { head.appendChild(node); }
        b.host = 'group';
        return;
      }
    }
    if (!wsBatchBox) {
      wsBatchBox = el('div', 'wsbbatches');
      workerPanel.insertBefore(wsBatchBox, wsBody);
    }
    if (node.parentNode !== wsBatchBox) { wsBatchBox.appendChild(node); }
    b.host = 'strip';
  }
  // a batch whose final payload never arrived (server restarted mid-fan-out):
  // freeze it after 5 min of silence instead of ticking a dead clock forever
  var BATCH_STALE_MS = 300000;
  function batchTick() {
    var live = 0;
    Object.keys(batchMap()).forEach(function (k) {
      var b = batchMap()[k];
      if (!b || b.final || !b.node) { return; }
      if (Date.now() - (b.seenAt || 0) > BATCH_STALE_MS) {
        b.final = true;
        b.node.wrap.title += ' — no update for 5 minutes; the run may have ended';
        batchPaint(b);
        return;
      }
      live++;
      // no server elapsed: repaint from the local clock so the line ticks
      if (b.elapsed === undefined && b.t0) { batchPaint(b); }
    });
    if (!live && batchTimer) { clearInterval(batchTimer); batchTimer = 0; }
  }
  // one SSE 'batch' payload (or one /api/state entry): upsert + paint
  function batchEvent(d) {
    if (!d || d.batch === undefined || d.batch === null) { return; }
    var m = batchMap();
    var k = batchKey(d);
    var b = m[k];
    // a payload from before a view reset (chat switch, Clear, resync) belongs to
    // a log that no longer exists: drop its node and start the record fresh
    if (b && b.gen !== viewGen) {
      if (b.node && b.node.wrap.parentNode) { b.node.wrap.parentNode.removeChild(b.node.wrap); }
      b = null;
    }
    if (!b) {
      b = m[k] = { chat: String(d.chat || state.chat), gen: viewGen };
      // a live payload without elapsed: anchor a local clock so the line ticks
      b.t0 = Date.now() - (Number(d.elapsed || 0) * 1000);
    }
    ['batch', 'owner', 'label', 'total', 'done', 'failed', 'running', 'queued', 'final'].forEach(function (f) {
      if (d[f] !== undefined) { b[f] = d[f]; }
    });
    if (d.elapsed !== undefined) { b.elapsed = Number(d.elapsed) || 0; }
    if (Array.isArray(d.workers)) { b.workers = d.workers; }
    b.seenAt = Date.now();
    try {
      batchPlace(b);
    } catch (e) {
      if (window.console) { console.error('swarm batch render failed:', e); }
      return;
    }
    // the strip may have to appear for this line (no worker records yet) and
    // the failed/timeout highlight may have changed
    if (typeof renderWorkers === 'function') { renderWorkers(); }
    if (!b.final && !batchTimer) { batchTimer = setInterval(batchTick, 1000); }
    if (b.final) {
      batchTick();
      // keep only the last ~5 final batch lines
      var finals = Object.keys(batchMap()).filter(function (k) { return batchMap()[k].final; });
      if (finals.length > 5) {
        var toDrop = finals.slice(0, finals.length - 5);
        toDrop.forEach(function (k) {
          var b2 = batchMap()[k];
          if (b2 && b2.node && b2.node.wrap.parentNode) { b2.node.wrap.parentNode.removeChild(b2.node.wrap); }
          delete batchMap()[k];
        });
      }
      var timeouts = 0;
      (b.workers || []).forEach(function (w) { if (w && w.status === 'timeout') { timeouts++; } });
      var word = b.failed ? (timeouts && b.failed === timeouts ? 'timeout' : 'failed') : 'done';
      cons('⚡ swarm ' + (b.label ? b.label + ' ' : '') + b.done + '/' + b.total +
        (b.failed ? ' · ' + b.failed + ' ' + word : '') + ' ✔ ' + word,
        b.failed ? 'warn' : 'ok');
    }
  }
  // /api/state batches (the non-final payloads): resync after a reload so a
  // fan-out that started before the reload is on screen again
  function batchesResync(list) {
    if (!Array.isArray(list)) { return; }
    // drop local lines whose id is absent from the resync list
    var serverKeys = new Set();
    list.forEach(function (d) {
      if (d && d.batch !== undefined && d.batch !== null) {
        serverKeys.add(batchKey(d));
      }
    });
    var m = batchMap();
    Object.keys(m).forEach(function (k) {
      if (!serverKeys.has(k)) {
        var b = m[k];
        if (b && b.node && b.node.wrap.parentNode) { b.node.wrap.parentNode.removeChild(b.node.wrap); }
        delete m[k];
      }
    });
    list.forEach(function (d) {
      try { batchEvent(d); } catch (e) { if (window.console) { console.error('batch resync skipped:', e); } }
    });
  }
  // drop this view's batches (chat switch / Clear): the nodes go with the log
  function batchesClear() {
    var m = batchMap();
    Object.keys(m).forEach(function (k) {
      var n = m[k] && m[k].node;
      if (n && n.wrap.parentNode) { n.wrap.parentNode.removeChild(n.wrap); }
      delete m[k];
    });
    if (batchTimer) { clearInterval(batchTimer); batchTimer = 0; }
    if (wsBatchBox) { clear(wsBatchBox); }
  }
  // failed / timed-out workers of a live batch, by hub id ('' = unmapped)
  function batchBadWorkers() {
    var bad = {};
    Object.keys(batchMap()).forEach(function (k) {
      var b = batchMap()[k];
      if (!b || b.chat !== String(state.chat)) { return; }
      (b.workers || []).forEach(function (w) {
        if (!w || !BAD_WST[w.status]) { return; }
        var a = w.agent;
        if (a && typeof a === 'object') { a = a.id; }
        if (a !== undefined && a !== null && a !== '') { bad[String(a)] = w.status; }
      });
    });
    return bad;
  }

  // ---------- background jobs strip (Chat tab) ----------
  // state.jobs: id -> job dict from the server ('job' SSE events + /api/jobs).
  // The badge counts them; terminal ones drop off the badge ~60s after ending
  // but stay listed in the panel until the view changes.
  var jobTimer = 0;
  var jobsSig = '';   // signature of the last panel render — skip no-op DOM rebuilds
  var JOB_HIDE_MS = 60000;
  function jobRows() {
    return Object.keys(state.jobs).map(function (k) { return state.jobs[k]; })
      .sort(function (a, b) { return Number(a.id) - Number(b.id); });
  }
  function jobIsLive(j) { return j && j.status === 'running'; }
  // one row's meta line — shared by the rebuild and the in-place refresh
  function jobMeta(j, now) {
    var dur = agoText(((j.ended || now) - (j.started || now)) * 1000);
    return (j.status || '?') + ' · ' + dur +
      (j.status === 'error' && j.exit !== null && j.exit !== undefined ? ' · exit ' + j.exit : '');
  }
  var jobFull = {};   // job id -> true once its whole output was loaded (no 8k tail cap)
  function jobTailAppend(id, text) {
    var key = String(id);
    var txt = (state.jobOut[key] || '') + String(text || '');
    if (!jobFull[key] && txt.length > 8000) { txt = '…' + txt.slice(txt.length - 7999); }
    state.jobOut[key] = txt;
  }
  function renderJobs() {
    var rows = jobRows();
    var live = rows.filter(jobIsLive);
    var now = Date.now() / 1000;
    // badge counts jobs that ended less than a minute ago (or still run)
    var recent = rows.filter(function (j) {
      return jobIsLive(j) || !j.ended || (now - Number(j.ended)) * 1000 < JOB_HIDE_MS;
    });
    if (recent.length) {
      jobBadge.style.display = '';
      jobBadge.textContent = '⧉ ' + recent.length + ' background job' +
        (recent.length === 1 ? '' : 's') +
        (live.length ? ' (' + live.length + ' running)' : '');
      jobBadge.classList.toggle('busy', live.length > 0);
      // pulse the badge while jobs run — reuses the stylesheet's pulse keyframes
      jobBadge.style.animation = live.length ? 'pulse 1s ease-in-out infinite' : '';
    } else {
      jobBadge.style.display = 'none';
      if (!rows.length) { jobPanel.classList.add('hidden'); }
    }
    jobPanel.classList.toggle('hidden', !(rows.length && jobOpen));
    if (rows.length && jobOpen) {
      jobCount.textContent = live.length + ' running · ' + rows.length + ' total';
      // cheap signature of everything rendered except elapsed time: while the
      // panel is open a full rebuild every tick kills text selection and resets
      // scroll, so skip it when nothing but the clock moved
      var sig = rows.map(function (j) {
        return j.id + '|' + (j.status || '?') + '|' + j.exit + '|' +
          (j.kind || '?') + '|' + (j.label || '') + '|' +
          (state.jobOut[String(j.id)] || '').length;
      }).join(';');
      if (sig === jobsSig) {
        // only elapsed time can have changed — refresh the meta spans in place
        var metas = jobBody.querySelectorAll('.wsmeta');
        rows.forEach(function (j, i) {
          if (metas[i]) { metas[i].textContent = jobMeta(j, now); }
        });
      } else {
        jobsSig = sig;
        clear(jobBody);
        rows.forEach(function (j) {
          var rowEl = el('div', 'wsrow st-' + (j.status || 'idle'));
          rowEl.appendChild(el('span', 'wsicon', STATUS_ICON[j.status] || '○'));
          rowEl.appendChild(el('span', 'wsid', '#' + j.id));
          rowEl.appendChild(el('span', 'wsjob', String(j.kind || '?') + ' ' + String(j.label || '')));
          rowEl.appendChild(el('span', 'wsmeta', jobMeta(j, now)));
          rowEl.title = (j.label || ('job #' + j.id)) + ' — ' + (j.kind || '?');
          rowEl.appendChild(jobButtons(j));
          jobBody.appendChild(rowEl);
          var tail = state.jobOut[String(j.id)];
          if (tail) {
            var pre = el('pre', 'tlive' + (jobFull[String(j.id)] ? ' jobfull' : ''), tail);
            pre.setAttribute('data-job', String(j.id));
            jobBody.appendChild(pre);
          }
        });
      }
    } else if (jobsSig) {
      jobsSig = '';   // panel closed: force a rebuild when it reopens
    }
    // keep the 5s heartbeat only while something can still visibly change:
    // a live job, a job recent enough for the badge, or an open panel showing
    // elapsed time — terminal jobs linger in state.jobs, so rows.length alone
    // would keep the interval (and its DOM work) alive on every tab forever
    var keepTimer = live.length > 0 || recent.length > 0 || (rows.length > 0 && jobOpen);
    if (keepTimer && !jobTimer) {
      jobTimer = setInterval(renderJobs, 5000);   // keep elapsed + auto-hide honest
    } else if (!keepTimer && jobTimer) {
      clearInterval(jobTimer); jobTimer = 0;
    }
  }
  // per-row actions: the whole kept output (GET /api/jobs/output) and, while
  // it runs, cancel (POST /api/jobs/kill) — a terminal the agent left running
  function jobButtons(j) {
    var box = el('span', 'jobbtns');
    var full = el('button', 'jobbtn', jobFull[String(j.id)] ? 'full \u2713' : 'full output');
    full.type = 'button';
    full.title = 'load everything this job printed (not just the last 8k)';
    full.addEventListener('click', function () {
      full.disabled = true;
      fetch(API + '/api/jobs/output?session=' + encodeURIComponent(state.chat) + '&id=' + encodeURIComponent(j.id))
        .then(function (r) { return r.json(); })
        .then(function (d) {
          if (!d || !d.ok) { throw new Error((d && d.error) || 'not found'); }
          jobFull[String(j.id)] = true;
          state.jobOut[String(j.id)] = String(d.text || '');
          jobsSig = '';
          renderJobs();
        })
        .catch(function (e) { full.disabled = false; toast('job output: ' + (e.message || e), 'info'); });
    });
    box.appendChild(full);
    if (j.status === 'running') {
      var kill = el('button', 'jobbtn jobkill', 'cancel');
      kill.type = 'button';
      kill.title = 'stop this background job';
      kill.addEventListener('click', function () {
        kill.disabled = true;
        fetch(API + '/api/jobs/kill', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                        body: JSON.stringify({ session: state.chat, id: j.id }) })
          .then(function (r) { return r.json(); })
          .then(function (d) {
            if (d && d.ok) { toast('job #' + j.id + ' cancelled', 'good'); }
            else { kill.disabled = false; toast('cancel: ' + ((d && d.error) || 'refused'), 'info'); }
          })
          .catch(function () { kill.disabled = false; toast('server unreachable', 'bad'); });
      });
      box.appendChild(kill);
    }
    return box;
  }
  // live output arrived: buffer it, refresh the visible tail only when open
  function jobOutput(d) {
    if (!d || d.job === undefined || d.job === null) { return; }
    jobTailAppend(d.job, String(d.text || ''));
    if (!(rowsOpen())) { return; }
    var pre = null;
    Array.prototype.forEach.call(jobBody.querySelectorAll('pre.tlive'), function (p) {
      if (p.getAttribute('data-job') === String(d.job)) { pre = p; }
    });
    if (pre) { pre.textContent = state.jobOut[String(d.job)] || ''; }
  }
  function rowsOpen() { return jobOpen && !jobPanel.classList.contains('hidden'); }
  function fetchJobs() {
    fetch(API + '/api/jobs?session=' + encodeURIComponent(state.chat))
      .then(function (r) { return r.ok ? r.json() : { jobs: [] }; })
      .then(function (d) {
        (d.jobs || []).forEach(function (j) {
          if (j && j.id !== undefined && j.id !== null) { state.jobs[j.id] = j; }
        });
        renderJobs();
      }).catch(function () { /* offline or old server: keep what we have */ });
  }
