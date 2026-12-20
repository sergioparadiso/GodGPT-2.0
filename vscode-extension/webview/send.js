/* GodGPT2 chat webview — send.js. stall watchdog, send/queue/steer, composer listeners.
 * Plain classic script (no build step): top-level vars/functions are globals
 * shared with the other webview/*.js files, loaded in order after md.js. */
'use strict';

  // ---------- stall watchdog: a busy run that goes silent gets called out ----------
  var stallWarned = 0;
  setInterval(function () {
    if (!state.busy || !state.connected || !state.lastActivity) { stallWarned = 0; return; }
    var quiet = Date.now() - state.lastActivity;
    if (quiet > 8 * 60000 && stallWarned < 2) {
      stallWarned = 2;
      line('no activity for ' + Math.round(quiet / 60000) +
        ' min — the run looks stuck: Stop, or check the model server', 'err');
      cons('STALLED? no events for ' + Math.round(quiet / 60000) + ' min', 'bad');
    } else if (quiet > 3 * 60000 && stallWarned < 1) {
      stallWarned = 1;
      line('quiet for 3 min — long model call, or stuck?', 'info');
      cons('quiet 3 min while busy', 'warn');
    }
  }, 15000);

  // ---------- send (busy → enqueue: nothing you type is ever swallowed) ----------
  // A queued bubble is dashed + dim; once its text actually goes out it becomes
  // a normal sent bubble. Handles a single body and a merged queue batch.
  function setQueued(body, on) {
    if (!body) { return; }
    var list = body.bubbles || (body.bubble ? [body.bubble] : []);
    list.forEach(function (b) { if (b && b.classList) { b.classList.toggle('queued', !!on); } });
  }

  // The last body that actually went out, kept so an errored run's "↻ retry"
  // button (core.js error handler) can re-send it through dispatch() — the
  // same path a 409 re-queue uses, never a separate fetch. chat = the session
  // it ran in, so retry is only offered for the chat that errored (the SSE
  // error payload carries no session field).
  var lastDispatch = null;

  // Retry entry point for core.js: re-dispatch the failed run's message.
  function retryLast() {
    if (!lastDispatch || state.busy) { return false; }
    line('retrying your last message', 'info');
    dispatch(lastDispatch.body);
    return true;
  }

  function dispatch(body) {
    setQueued(body, false);
    state.sentAt = Date.now();
    // the pinned plan stays put until the agent posts a new one: clearing it
    // here hid the strip and re-showed it a moment later, jumping the chat
    setBusy(true);
    body.session = state.chat;
    var sentChat = state.chat;   // responses must not corrupt a DIFFERENT
                                 // chat's queue/busy after a fast switch
    lastDispatch = { body: body, chat: sentChat };
    histPush(body.text);
    post('/api/run', body).then(function (r) {
      if (sentChat !== state.chat) { return; }
      if (r.status === 409) {
        state.queue.unshift(body);
        setQueued(body, true);   // it went back to the queue — dashed again
        setBusy(false);
        line('server busy — message queued, it goes first when the run ends', 'info');
      } else if (r.ok) {
        // the server may have PARKED the text in its own inbox instead of
        // starting a run (chat busy or restart pending): it drains between
        // turns or right after the run, survives reload and restart, and
        // every window sees it on the Board — nothing local to re-queue
        r.json().then(function (d) {
          if (d && d.slash) { forgetOwn(body); }
          if (d && d.inbox) {
            setQueued(body, true);
            line('the server holds your message (' + d.inbox + ' waiting) — ' +
                 'it runs when the current run ends', 'info');
          }
        }).catch(function () { /* no JSON body: plain 202, stay busy */ });
      } else {
        setBusy(false);
        forgetOwn(body);
        // the server says why (e.g. an attached image it cannot take)
        r.json().catch(function () { return {}; }).then(function (d) {
          if (sentChat !== state.chat) { return; }
          line('not sent: ' + ((d && d.error) || 'HTTP ' + r.status), 'err');
        });
      }
      // 202: stay busy until the done/error event arrives on the SSE stream.
    }).catch(function () {
      if (sentChat !== state.chat) { return; }
      // unreachable server (e.g. still booting): the text must NOT be lost —
      // same idiom as the 409 branch above (mutually exclusive paths, so this
      // can never double-queue); boot.js re-flushes the restored queue
      state.queue.unshift(body);
      setQueued(body, true);   // it went back to the queue — dashed again
      setBusy(false);
      line('cannot reach the server at ' + API + ' — your message stays queued', 'err');
      renderQueue();
    });
  }

  // the message never entered the conversation (a /command answered on the
  // spot, a refusal): no 'user_msg' will come back for it, so its record must
  // not swallow the next matching message from another window
  function forgetOwn(body) {
    var o = body && body.bubble && body.bubble._own, own = state.ownSent || [];
    var i = o ? own.indexOf(o) : -1;
    if (i >= 0) { own.splice(i, 1); }
  }

  function flushQueue() {
    if (state.busy || !state.queue.length || state.queueHeld) { renderQueue(); return; }
    // skip bodies whose /api/queue handoff is still in flight — the server may
    // already own that text (double-send guard); the .then re-flushes
    var idx = -1;
    for (var i = 0; i < state.queue.length; i++) {
      if (!state.queue[i].inflight) { idx = i; break; }
    }
    if (idx < 0) { return; }
    var body = state.queue.splice(idx, 1)[0];
    line('sending queued message (' + state.queue.length + ' still waiting)', 'info');
    renderQueue();
    dispatch(body);
  }

  // Queued messages survive a reload/server restart: the webview page is
  // rebuilt on restart, so a copy lives in localStorage (per chat; text and
  // run options only — bubbles and image bytes can't be kept).
  function queueKey() { return 'godgpt.queue.' + (state.chat || 'main'); }
  function saveQueue() {
    try {
      var keep = state.queue.filter(function (b) { return b && b.text; }).map(function (b) {
        var o = { text: b.text };
        if (b.unattended) { o.unattended = true; o.max_turns = b.max_turns; o.max_minutes = b.max_minutes; }
        if (b.swarm) { o.swarm = true; }
        return o;
      });
      if (keep.length) { localStorage.setItem(queueKey(), JSON.stringify(keep)); }
      else { localStorage.removeItem(queueKey()); }
    } catch (e) { /* storage off */ }
  }
  function restoreQueue() {
    try {
      var raw = localStorage.getItem(queueKey());
      var saved = raw ? JSON.parse(raw) : [];
      if (!Array.isArray(saved) || !saved.length || state.queue.length) { return; }
      state.queue = saved.filter(function (b) { return b && typeof b.text === 'string' && b.text; });
      if (state.queue.length) {
        line(state.queue.length + ' queued message(s) restored after the reload \u2014 sent when the run ends', 'info');
      }
    } catch (e) { /* bad data: ignore */ }
  }

  // ---------- composer history: ArrowUp walks back through sent messages ----
  // Global (not per-chat), persisted like the queue copy above.
  var HIST_KEY = 'godgpt.sentHistory';
  var sentHistory = [];
  try {
    var _h = JSON.parse(localStorage.getItem(HIST_KEY) || '[]');
    if (Array.isArray(_h)) { sentHistory = _h.filter(function (t) { return typeof t === 'string' && t; }).slice(-20); }
  } catch (e) { /* storage off */ }
  function histPush(text) {
    if (!text || sentHistory[sentHistory.length - 1] === text) { return; }  // dedupe consecutive dupes
    sentHistory.push(text);
    if (sentHistory.length > 20) { sentHistory.shift(); }
    try { localStorage.setItem(HIST_KEY, JSON.stringify(sentHistory)); } catch (e) { /* storage off */ }
  }
  var histIdx = -1, histDraft = null;   // -1 = showing the live draft

  function renderQueue() {
    saveQueue();
    var n = state.queue.length;
    queueBar.hidden = !n;
    if (!n) { return; }
    queueTxt.textContent = n + ' queued' + (state.queueHeld ? ' — held after Stop' :
      ' — the agent gets it between turns or at run end');
    queueNow.title = state.busy ? 'interrupt the run and send the queued message(s) now'
      : 'send the queued message(s) now';
    // per-message rows: click the text to pull it back into the composer,
    // ✕ drops just that one, ↑ moves it forward in the send order
    queueList.textContent = '';
    state.queue.forEach(function (b, i) {
      var row = el('div', 'qrow');
      // mid-handoff to /api/queue: the server may already own this text, so
      // pulling it back (double-send) or dropping it (no cancel) must not
      // work — the row stays inert until the POST settles and re-renders
      var hand = !!b.inflight;
      var txt = el('span', 'qrowtxt', (b.text || '(attachment only)').slice(0, 120));
      if (hand) {
        row.classList.add('handoff');
        row.setAttribute('aria-disabled', 'true');
        row.style.opacity = '0.55';
        txt.title = 'handing this message to the server…';
        row.appendChild(txt);
        var hx = el('button', 'qbtn', '✕');
        hx.disabled = true;
        hx.title = 'being handed to the server — cannot be dropped now';
        hx.setAttribute('aria-label', 'Queued message is being handed to the server');
        row.appendChild(hx);
        queueList.appendChild(row);
        return;
      }
      txt.title = 'click to edit — pulls this message back into the input box';
      txt.addEventListener('click', function () {
        if (b.inflight) { return; }
        state.queue.splice(i, 1);
        if (b.bubble && b.bubble.remove) { b.bubble.remove(); }
        ta.value = (ta.value ? ta.value + '\n\n' : '') + (b.text || '');
        if (b.media && b.media.length) {
          state.pending = state.pending.concat(b.media.map(function (m) {
            return { name: m.name || 'image', data: m.data, mime: m.mime };
          }));
          renderChips();
        }
        renderQueue();
        ta.focus();
      });
      makeClickable(txt);
      row.appendChild(txt);
      if (i > 0) {
        var up = el('button', 'qbtn', '↑');
        up.title = 'move earlier';
        up.setAttribute('aria-label', 'Move queued message earlier');
        up.addEventListener('click', function () {
          var it = state.queue.splice(i, 1)[0];
          state.queue.splice(i - 1, 0, it);
          renderQueue();
        });
        row.appendChild(up);
      }
      var x = el('button', 'qbtn', '✕');
      x.title = 'drop this one';
      x.setAttribute('aria-label', 'Remove queued message');
      x.addEventListener('click', function () {
        if (b.inflight) { return; }
        state.queue.splice(i, 1);
        if (b.bubble && b.bubble.remove) { b.bubble.remove(); }
        renderQueue();
      });
      row.appendChild(x);
      queueList.appendChild(row);
    });
  }

  // every queued message merged into one body (texts in order, all attachments)
  function takeQueue() {
    // bodies whose /api/queue handoff is still in flight stay in the queue:
    // the server may already own that text, and merging it into a steer now
    // would deliver it twice (flushQueue has the same guard)
    var q = state.queue.filter(function (b) { return !b.inflight; });
    state.queue = state.queue.filter(function (b) { return b.inflight; });
    state.queueHeld = false;
    renderQueue();
    var body = { text: q.map(function (b) { return b.text; }).filter(Boolean).join('\n\n'), media: [] };
    body.bubbles = q.map(function (b) { return b.bubble; }).filter(Boolean);
    q.forEach(function (b) {
      body.media = body.media.concat(b.media || []);
      if (b.unattended) { body.unattended = true; }
      if (b.swarm) { body.swarm = true; }
    });
    return body;
  }

  function steer(body) {
    setQueued(body, false);   // it goes out now, not later
    state.queueHeld = false;
    body.session = state.chat;
    // Set before the POST: the interrupted run's done event can beat the
    // HTTP response, and that done must be read as a handover, not an end.
    state.steering = true;
    postJson('/api/steer', body).then(function (x) {
      if (!x.ok) {
        state.steering = false;
        state.queue.unshift(body);
        setQueued(body, true);   // back to waiting — dashed again
        renderQueue();
        toast('steer failed: ' + (x.d.error || 'server too old? run "GodGPT2: Restart server"'));
        refreshState();  // a done may already have been read as a handover
        return;
      }
      if (x.d.steered) {
        cons('steer sent — interrupting the run', 'warn');
      } else {
        state.steering = false;
        // the run had already ended: it simply started
        state.sentAt = Date.now();
        setBusy(true);   // the plan stays pinned (see dispatch)
      }
    }).catch(function () {
      state.steering = false;
      state.queue.unshift(body);
      setQueued(body, true);   // back to waiting — dashed again
      renderQueue();
      toast('cannot reach the server');
      refreshState();
    });
  }

  function takeComposer() {
    var text = ta.value.trim();
    if (!text && !state.pending.length) { return null; }
    if (mediaBusy()) {
      // Enter while a paste is still being read: the image WOULD be dropped.
      // Keep everything in the composer and say so instead of sending text-only.
      toast('attachment still loading — send again in a second', 'info');
      return null;
    }
    if (mediaBad()) {
      toast('an attachment could not be read — remove its chip first', 'err');
      return null;
    }
    var body = {
      text: text,
      media: state.pending.map(function (f) {
        return { name: f.name, mime: f.mime, data: f.data };
      })
    };
    if (unatt.checked) { body.unattended = true; }
    // always send the bool: unchecking must clear the server's per-chat choice
    body.swarm = swarmChk.checked;
    body.bubble = addUser(text, state.pending.slice());
    ta.value = '';
    histIdx = -1; histDraft = null;   // sent: the recalled entry is no longer "current"
    state.pending = [];
    renderChips();
    steerBtn.disabled = true;
    return body;
  }

  function send() {
    var body = takeComposer();
    if (!body) { return; }
    if (state.busy) {
      // the bubble is already in the log (takeComposer) — mark it as waiting so
      // it reads differently from a message that actually went out
      if (body.bubble && body.bubble.classList) { body.bubble.classList.add('queued'); }
      state.queue.push(body);
      renderQueue();
      line('queued — the agent gets it between turns or when the run ends (' +
        state.queue.length + ' waiting). Steer sends it now.', 'info');
      // Mid-run inbox: hand the text to the server so an unattended run picks
      // it up BETWEEN turns. On success it leaves the local queue (no double
      // send at run end). Text-only bodies only — media must ride the normal
      // run path — and old servers keep everything in the local queue.
      if (body.text && !(body.media && body.media.length)) {
        // Mark the handoff: until the server confirms it owns the text, this
        // body must NOT be dispatched locally, or a run that ends before the
        // POST resolves would send it twice (once from flushQueue, once from
        // the server inbox).
        body.inflight = true;
        renderQueue();   // grey the row out while the handoff is in flight
        postJson('/api/queue', { text: body.text, session: state.chat }).then(function (x) {
          body.inflight = false;
          if (!x.ok) { renderQueue(); flushQueue(); return; }
          var i = state.queue.indexOf(body);
          if (i >= 0) { state.queue.splice(i, 1); }
          if (body.bubble && body.bubble.classList) { body.bubble.classList.remove('queued'); }
          renderQueue();
          if (x.d && x.d.started) {
            // the server was idle: that message IS a new run — light up busy
            state.sentAt = Date.now();
            setBusy(true);
            line('the server was idle — your message started a run', 'info');
          } else {
            line('delivered to the running agent — it lands between turns', 'info');
          }
        }).catch(function () {
          // server too old or unreachable: the handoff never happened, the
          // body stays in the local queue and must be dispatchable again
          body.inflight = false;
          renderQueue();   // interactive again
          flushQueue();
        });
      }
      return;
    }
    state.queueHeld = false;
    dispatch(body);
    renderQueue();
  }

  function steerNow() {
    var body = takeComposer();
    if (!body) { return; }
    if (!state.busy) { dispatch(body); return; }
    steer(body);
  }

  queueNow.addEventListener('click', function () {
    if (!state.queue.length) { return; }
    // every entry is mid-handoff: the server may already own those texts and
    // the in-flight .then re-flushes — merging nothing would unshift a
    // phantom text:'' row that flushQueue later POSTs as an empty run
    var real = state.queue.filter(function (b) { return !b.inflight; });
    if (!real.length) { return; }
    var body = takeQueue();
    if (!body.text && !(body.media || []).length) {
      // nothing real came back: put the taken bodies back rather than send
      // an empty steer (they were never merged into anything)
      state.queue = real.concat(state.queue);
      renderQueue();
      return;
    }
    if (state.busy) { steer(body); } else { dispatch(body); }
  });
  queueDrop.addEventListener('click', dropQueue);

  // one place computes the send/steer enablement; the input listener and the
  // history recall below (which sets ta.value programmatically, firing no
  // input event) both re-run it so the buttons never show a stale state
  function syncComposer() {
    sendBtn.disabled = (!ta.value.trim() && !state.pending.length) || mediaBusy() || mediaBad();
    steerBtn.disabled = sendBtn.disabled;
  }
  ta.addEventListener('input', function () {
    syncComposer();
    histIdx = -1; histDraft = null;   // typed by hand: back to the live draft
  });
  ta.addEventListener('keydown', function (e) {
    if (e.isComposing || e.keyCode === 229) { return; }   // IME (CJK) Enter confirms a candidate, not a send
    if (e.key === 'Enter' && !e.shiftKey && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      steerNow();
    } else if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      send();
    } else if (e.key === 'ArrowUp' && !e.ctrlKey && !e.metaKey && !e.altKey) {
      // shell-style recall, but only when nothing would be lost: no selection
      // and the caret sits on the first line (multi-line edits keep their caret)
      var pos = ta.selectionStart;
      if (ta.selectionStart !== ta.selectionEnd ||
          ta.value.slice(0, pos).indexOf('\n') >= 0 || !sentHistory.length) { return; }
      if (histIdx < 0 && histDraft === null) { histDraft = ta.value; }
      if (histIdx >= sentHistory.length - 1) { e.preventDefault(); return; }  // already oldest
      histIdx++;
      ta.value = sentHistory[sentHistory.length - 1 - histIdx];
      ta.setSelectionRange(ta.value.length, ta.value.length);
      syncComposer();   // programmatic set fires no input event
      e.preventDefault();
    } else if (e.key === 'ArrowDown' && histIdx >= 0 &&
               !e.ctrlKey && !e.metaKey && !e.altKey &&
               ta.selectionStart === ta.selectionEnd &&
               ta.value.slice(ta.selectionEnd).indexOf('\n') < 0) {
      // only while browsing history and the caret is on the LAST line
      histIdx--;
      ta.value = histIdx < 0 ? (histDraft || '') : sentHistory[sentHistory.length - 1 - histIdx];
      ta.setSelectionRange(ta.value.length, ta.value.length);
      syncComposer();   // programmatic set fires no input event
      e.preventDefault();
    }
  });
  sendBtn.addEventListener('click', send);
  steerBtn.addEventListener('click', steerNow);
