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
      waitLine.textContent = '⏳ waiting for ' + liveCount + ' worker' +
        (liveCount > 1 ? 's' : '') + '… their live progress is in the strip above ' +
        '(click a row for the transcript)';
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
      showTab('agents');
      openTranscript(String(o.r.id), o.r.chat);
    });
    return o;
  }
  function renderWorkers() {
    var rows = workerRows();
    var live = rows.filter(function (r) { return r.status === 'running' || r.status === 'idle'; });
    // show whenever this chat has any workers (running or finished) so they
    // stay pinned and clickable; auto-collapse when the run ends to save space
    var show = rows.length > 0;
    var runAlive = state.busy || live.length > 0;
    // design: while the orchestrator is blocked on workers, the log itself
    // must say WHY it is quiet — one live line under the last tool row
    updateWaitingLine(runAlive ? live.length : 0);
    workerPanel.classList.toggle('hidden', !show);
    // auto-collapse when the run finishes; user can expand to see finished workers
    if (!runAlive && wsOpen) {
      wsOpen = false;
      workerPanel.classList.add('collapsed');
      wsChev.textContent = '▸';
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
    rows.forEach(function (r, i) {
      var k = wsRowKey(r);
      seen[k] = true;
      var o = wsRowMap[k] || (wsRowMap[k] = wsMakeRow());
      o.r = r;
      var cls = 'wsrow st-' + (r.status || 'idle');
      if (o.row.className !== cls) { o.row.className = cls; }
      // same per-worker hue as its chat badge/group and its board chip
      o.row.style.setProperty('--ag', agColor(agKey(r.chat || state.chat, r.id)));
      wsSetText(o.icon, STATUS_ICON[r.status] || '○');
      wsSetText(o.id, '#' + r.id);
      wsSetText(o.job, (r.job || r.label) ? String(r.job || r.label) : '');
      // live activity: what this worker is in right now (thinking… / calling X)
      wsSetText(o.doing, (r.doing && (r.status === 'running' || r.status === 'idle')) ? String(r.doing) : '');
      var meta = (Number(r.steps || 0)) + ' steps · ' + Number(r.tool_calls || 0) + ' tools · ' + fmtTok(r.tokens) + ' tok';
      if (r.status === 'running' && r.seenAt) { meta += ' · ' + agoText(Date.now() - r.seenAt); }
      wsSetText(o.meta, meta);
      var ttl = (r.job || r.label || ('worker #' + r.id)) + ' — click for its live transcript';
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
  function jobTailAppend(id, text) {
    var key = String(id);
    var txt = (state.jobOut[key] || '') + String(text || '');
    if (txt.length > 8000) { txt = '…' + txt.slice(txt.length - 7999); }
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
          jobBody.appendChild(rowEl);
          var tail = state.jobOut[String(j.id)];
          if (tail) {
            var pre = el('pre', 'tlive', tail);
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
