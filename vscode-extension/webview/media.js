/* GodGPT2 chat webview — media.js. image thumbnails + lightbox, pending media chips, resetChatView, dropQueue, postJson.
 * Plain classic script (no build step): top-level vars/functions are globals
 * shared with the other webview/*.js files, loaded in order after md.js. */
'use strict';

  // ---------- image thumbnails + lightbox ----------
  // Attachments and replayed history carry images as data URLs. The on-disk
  // session copy keeps a stub instead of the bytes (godgpt/agent.py
  // IMAGE_STUB) — those render as a placeholder chip, never a broken <img>.
  var IMG_STUB_MARK = '[image bytes omitted from the disk copy]';
  function isStubDataUrl(u) {
    return typeof u === 'string' && u.indexOf(IMG_STUB_MARK) >= 0;
  }
  function isRealDataUrl(u) {
    return typeof u === 'string' && /^data:image\//i.test(u) && !isStubDataUrl(u);
  }
  function dataUrlOf(f) {
    if (!f || typeof f !== 'object') { return ''; }
    if (f.data_url) { return String(f.data_url); }
    if (f.data) { return 'data:' + (f.mime || 'image/png') + ';base64,' + f.data; }
    return '';
  }
  var lbOverlay = null;
  var lbReturn = null;   // element focused before the lightbox opened
  function closeLightbox() {
    if (lbOverlay) {
      lbOverlay.remove();
      lbOverlay = null;
      var back = lbReturn;
      lbReturn = null;
      if (back && back.isConnected) {
        try { back.focus(); } catch (e) { /* no-op */ }
      }
    }
  }
  // full-size viewer on the shared .scrim overlay: a modal dialog with one
  // focusable close button; click anywhere closes it, Esc closes it from the
  // document keydown handler (checked BEFORE the shortcuts overlay and the
  // stop-run branch, so it never fights them); focus returns to the opener
  function showLightbox(src, name) {
    var ret = lbOverlay ? lbReturn : document.activeElement;
    lbReturn = null;
    closeLightbox();
    lbReturn = ret;
    lbOverlay = el('div', 'scrim lb');
    lbOverlay.setAttribute('role', 'dialog');
    lbOverlay.setAttribute('aria-modal', 'true');
    lbOverlay.setAttribute('aria-label', 'Image: ' + (name || 'image'));
    // no handler of its own: its click bubbles to the overlay's close
    var x = el('button', 'lbclose', '×');
    x.type = 'button';
    x.title = 'close (Esc)';
    x.setAttribute('aria-label', 'Close image');
    var img = document.createElement('img');
    img.className = 'lbimg';
    img.src = src;
    img.alt = name || 'image';
    lbOverlay.appendChild(x);
    lbOverlay.appendChild(img);
    lbOverlay.addEventListener('click', closeLightbox);
    // modal: Tab has nowhere else to go
    lbOverlay.addEventListener('keydown', function (e) {
      if (e.key === 'Tab') { e.preventDefault(); x.focus(); }
    });
    document.body.appendChild(lbOverlay);
    try { x.focus(); } catch (e) { /* no-op */ }
  }
  function stubChipText(n) {
    return '🖼 ' + (n || 'image') + ' (bytes not kept on disk)';
  }
  // stubOnError: a server-kept image (/api/image) that fails to load (bytes
  // pruned, server gone) turns into the same placeholder chip as a stub
  function imgThumb(src, name, stubOnError) {
    var btn = el('button', 'imgthumbbtn');
    btn.type = 'button';
    btn.setAttribute('aria-label', 'Enlarge image' + (name ? ': ' + name : ''));
    btn.title = (name || 'image') + ' — click to enlarge';
    var img = document.createElement('img');
    img.className = 'imgthumb';
    img.src = src;
    img.alt = name || 'image';
    btn.appendChild(img);
    btn.addEventListener('click', function () { showLightbox(src, name); });
    img.addEventListener('error', function () {
      if (stubOnError) {
        btn.replaceWith(el('div', 'imgstubchip', stubChipText(name)));
        return;
      }
      img.classList.add('broken');
      btn.disabled = true;
      btn.title = 'could not decode ' + (name || 'image');
      btn.setAttribute('aria-label', btn.title);
    });
    return btn;
  }
  // items: [{src, name}] real images → grid; stubs: [name] → placeholder chip
  function imageBlock(items, stubs) {
    var frag = document.createDocumentFragment();
    if (items && items.length) {
      var g = el('div', 'imggrid');
      items.forEach(function (it) { g.appendChild(imgThumb(it.src, it.name, !!it.served)); });
      frag.appendChild(g);
    }
    if (stubs && stubs.length) {
      frag.appendChild(el('div', 'imgstubchip', stubs.map(stubChipText).join(' · ')));
    }
    return frag;
  }
  // SSE 'media': an image a tool opened for the model (read_image). The bytes
  // arrive while the tool row is still open — thumbnail them under that row so
  // the user sees what the model is seeing. ag = the worker that opened it
  // (null = main); a worker's replayed log entry carries `url` instead of the
  // bytes. No open row (race): drop it.
  function mediaShot(d, ag) {
    if (!d) { return; }
    var ak = ag ? ag.key : null, name = String(d.name || ''), entry = null;
    var served = servedImage(d);
    if (!served && !isRealDataUrl(d.data_url)) { return; }
    (state.openTools.read_image || []).forEach(function (e) {   // parallel reads: by path
      if (!e.done && (e.ak || null) === ak && String((e.args && e.args.path) || '') === name) { entry = e; }
    });
    entry = entry || findOpenTool('read_image', ak);
    if (!entry) { return; }
    var pic = imageBlock([served || { src: d.data_url, name: name || 'image' }], null);
    var rg = entry.group;
    if (rg && rg.wrap.parentNode) {
      // the row sits in a folded 'explored' box: the picture goes below the box
      if (!rg.shots) {
        rg.shots = el('div', 'readshots');
        rg.wrap.parentNode.insertBefore(rg.shots, rg.wrap.nextSibling);
      }
      rg.shots.appendChild(pic);
    } else { entry.el.appendChild(pic); }
    scrollToBottom();
  }
  // {name, url:'/api/image/<sha1>.<ext>'}: an image the server kept -> thumbnail item
  function servedImage(p) {
    var u = (p && typeof p.url === 'string') ? p.url : '';
    if (u.charAt(0) !== '/') { return null; }
    return {
      src: API + u + (u.indexOf('?') >= 0 ? '&' : '?') + 'session=' + encodeURIComponent(state.chat),
      name: p.name || 'image',
      served: true
    };
  }
  // history replay: the read_image row a tool-attached picture (user row `at`)
  // belongs to, or null when it is a message of the user's own
  var SHOT_NOTE = 'Image opened by read_image: ';
  function shotRowFor(up, rows, nodes, at) {
    if (up.text.indexOf(SHOT_NOTE) !== 0 || !(up.thumbs.length || up.stubs.length)) { return null; }
    var path = up.text.slice(SHOT_NOTE.length).trim(), any = null;
    for (var i = at - 1; i >= 0; i--) {
      var r = rows[i];
      if (!r || r.name !== 'read_image' || !nodes[i]) { continue; }
      if (String((r.args && r.args.path) || '') === path) { return nodes[i]; }
      any = any || nodes[i];
    }
    return any;
  }
  // /api/history rows today carry only flattened text (agent.history_view →
  // llm._text_of turns image parts into "[image attached]"), but accept a
  // parts array (r.content / r.parts) or an r.images list too, so a server
  // that starts shipping data_url lights up thumbnails with no webview edit.
  function userRowParts(r) {
    var thumbs = [], stubs = [], text = '';
    function takeImage(p) {
      var du = dataUrlOf(p);
      var kept = servedImage(p);
      if (kept) { thumbs.push(kept); } else if (isRealDataUrl(du)) { thumbs.push({ src: du, name: (p && p.name) || 'image' }); }
      else { stubs.push((p && p.name) || 'image'); }
    }
    var c = Array.isArray(r.content) ? r.content
      : (Array.isArray(r.parts) ? r.parts : null);
    if (c) {
      c.forEach(function (p) {
        if (!p || typeof p !== 'object') { return; }
        if (p.type === 'image') { takeImage(p); }
        else if (p.type === 'text' || typeof p.text === 'string') {
          text += (text ? '\n' : '') + String(p.text || '');
        }
      });
    } else {
      text = String(r.text || '');
    }
    Array.prototype.forEach.call(r.images || [], takeImage);
    // the flattened marker is all the old payload gives us: an image rode
    // along, and its bytes only ever exist on disk as the stub
    if (!thumbs.length && !stubs.length && text.indexOf('[image attached]') >= 0) {
      stubs.push('image');
    }
    text = text.split('\n').filter(function (l) {
      return l.trim() !== '[image attached]';
    }).join('\n');
    return { thumbs: thumbs, stubs: stubs, text: text };
  }
  // ---------- per-bubble copy button ----------
  // Code fences already carry one (md.js .mdcode-copy); this puts the same
  // quiet button in the corner of a whole message bubble, revealed on hover /
  // keyboard focus by CSS. Same idiom as md.js: clipboard write, 'copied' for
  // 1.2 s, a toast when the write rejects (a webview without permission must
  // not throw, but must not fail silently either).
  function addCopyBtn(bubble, getText) {
    var btn = el('button', 'msgcopy', 'copy');
    btn.title = 'copy this message';
    btn.addEventListener('click', function () {
      var done = function () { btn.textContent = 'copied'; setTimeout(function () { btn.textContent = 'copy'; }, 1200); };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(getText()).then(done, function () {
          toast('copy failed \u2014 select and copy manually', 'bad');
        });
      }
    });
    bubble.appendChild(btn);
  }

  // ---------- "waiting for the first token" placeholder ----------
  // The header says 'working…' and Stop lights up the moment a run starts, but
  // the log stays blank until the first delta builds the assistant bubble
  // (assistantEl() is only reached from appendDelta/appendReasoning). This
  // line fills that gap. It retires on the FIRST real content in the log: a
  // MutationObserver on the log catches tool rows too — tool_start is handled
  // in chat.js, which media.js must not edit — and closeAssistant /
  // resetChatView clear it on run end / chat switch. A 2-min safety timer
  // covers a send that never reaches the server (the line must not linger).
  var waitDotLine = null;
  var waitObs = null;
  var waitTimer = 0;
  function hideWaiting() {
    if (waitObs) { waitObs.disconnect(); waitObs = null; }
    if (waitTimer) { clearTimeout(waitTimer); waitTimer = 0; }
    if (waitDotLine) {
      if (waitDotLine.parentNode) { waitDotLine.parentNode.removeChild(waitDotLine); }
      waitDotLine = null;
    }
  }
  function showWaiting() {
    if (waitDotLine) { return; }
    waitDotLine = el('div', 'waitingdots');
    waitDotLine.title = 'waiting for the model…';
    for (var i = 0; i < 3; i++) { waitDotLine.appendChild(el('span', 'wdot')); }
    push(waitDotLine);
    waitObs = new MutationObserver(function (muts) {
      for (var m = 0; m < muts.length; m++) {
        var added = muts[m].addedNodes;
        for (var j = 0; j < added.length; j++) {
          if (added[j] !== waitDotLine) { hideWaiting(); return; }
        }
      }
    });
    waitObs.observe(log, { childList: true });
    waitTimer = setTimeout(hideWaiting, 120000);
  }
  // prompt processing (SSE 'prompt_progress': llama-server's real counts or
  // the server's estimate): the waiting dots say how far the prefill is. A
  // step after a tool call has no placeholder yet — this brings one back.
  function promptProgress(d) {
    d = d || {};
    showWaiting();
    if (!waitDotLine) { return; }
    if (waitTimer) { clearTimeout(waitTimer); }
    waitTimer = setTimeout(hideWaiting, 120000);   // a long prefill keeps it alive
    var total = Number(d.total) || 0;
    if (!total) { return; }
    var cache = Number(d.cache) || 0;
    var todo = Math.max(1, total - cache);
    var got = Math.max(0, (Number(d.processed) || 0) - cache);
    var f = Math.min(1, got / todo);
    var txt = 'processing prompt ' + Math.round(f * 100) + '% \u00b7 ' + fmtTok(got) + ' / ' + fmtTok(todo) + ' tok';
    if (cache) { txt += ' (+' + fmtTok(cache) + ' cached)'; }
    var ms = Number(d.time_ms) || 0;
    if (ms > 0 && got > 0 && f < 1) { txt += ' \u00b7 ~' + Math.ceil(ms / got * (todo - got) / 1000) + 's left'; }
    var lab = waitDotLine.querySelector('.wpp');
    if (!lab) {
      lab = el('span', 'wpp', '');
      waitDotLine.appendChild(lab);
      var bar = el('span', 'wppbar', '');
      bar.appendChild(el('span', 'wppfill', ''));
      waitDotLine.appendChild(bar);
    }
    lab.textContent = txt;
    waitDotLine.querySelector('.wppfill').style.width = (f * 100).toFixed(1) + '%';
    waitDotLine.title = txt;
  }

  // explicit pair for callers outside this file (core.js setBusy is the
  // natural wiring point; addUser below already covers the local Send path)
  window.showWaiting = showWaiting;
  window.hideWaiting = hideWaiting;

  // files: [{name, mime, data(base64)}] from the composer, or plain names.
  // Images with real bytes render as a clickable thumbnail grid ABOVE the
  // text; everything else keeps the old filename chip line.
  // remote: the message came from another window or the API (core.js
  // 'user_msg'); files is then the number of attachments it carried
  function addUser(text, files, queued, remote) {
    var b = el('div', 'msg user' + (queued ? ' queued' : ''));
    if (remote) {
      // a run streaming its answer: the reply to this message goes below it
      // (its first words may still wait for their frame, with no bubble yet)
      if (pendingDelta.trim() || (state.assistant && (state.assistant.got || pendingDelta))) { closeAssistant(); }
      var nf = Number(files) || 0;
      files = nf ? [nf + (nf === 1 ? ' attachment' : ' attachments')] : [];
    } else {
      // the server announces this message to every window, this one too:
      // the 'user_msg' handler finds it here and does not draw it twice
      var own = state.ownSent || (state.ownSent = []);
      b._own = { text: String(text || '').trim(), at: Date.now() };
      own.push(b._own);
      if (own.length > 30) { own.shift(); }
    }
    var thumbs = [], names = [];
    Array.prototype.forEach.call(files || [], function (f) {
      if (typeof f === 'string') { names.push(f); return; }
      var du = dataUrlOf(f);
      if (isRealDataUrl(du)) { thumbs.push({ src: du, name: (f && f.name) || 'image' }); }
      else if (f && f.name) { names.push(f.name); }
    });
    if (thumbs.length || names.length) {
      b.appendChild(imageBlock(thumbs, null));
    }
    if (text) { b.appendChild(el('div', 'msgtext', text)); }
    if (names.length) {
      b.appendChild(el('div', 'msgfiles', '🖼 ' + names.join(', ')));
    }
    if (text) { addCopyBtn(b, function () { return text; }); }
    b.appendChild(tsSpan(Date.now() / 1000));
    push(b);
    if (remote) { return b; }   // not this user's Send: no forced scroll, no waiting line
    // a Send in this window: the user's own message must come into view even
    // if they had scrolled up.
    scrollToBottom(true);
    // the run starts now: hold the log's "waiting" line until the first token
    // arrives (queued sends skip it — the log is already alive)
    if (!state.busy) { showWaiting(); }
    return b;
  }

  function assistantEl() {
    if (state.assistant) { return state.assistant; }
    var root = el('div', 'msg assistant');
    var think = el('details', 'think');
    think.style.display = state.showThinking ? '' : 'none';
    var tsum = el('summary', 'thinksum', '💭 thinking…');
    var tbody = el('div', 'thinkbody', '');
    think.appendChild(tsum);
    think.appendChild(tbody);
    var text = el('div', 'msgtext', '');
    root.appendChild(think);
    root.appendChild(text);
    root._ts = Date.now() / 1000;   // stamped when the bubble closes (below)
    push(root);
    state.assistant = { root: root, text: text, got: false, raw: '', rendered: false,
                        think: think,
                        thinkBody: tbody, thinkSum: tsum, thinkChars: 0,
                        thinkText: '' };
    return state.assistant;
  }

  // Thinking streams can be 100k+ chars. Never touch the DOM per SSE event:
  // textContent += on a huge node is O(n) per token (O(n²) total) and froze
  // the whole webview. Accumulate in a JS string (a.thinkText), write once/frame.
  var thinkRaf = 0;
  function flushThink() {
    thinkRaf = 0;
    var a = state.assistant;
    if (!a) { return; }
    if (a.thinkDirty !== a.thinkChars) {
      a.thinkDirty = a.thinkChars;
      a.think.classList.add('streaming');   // summary pulses while tokens arrive
      if (a.thinkText.length > 40000) {   // cap the DOM: thinking can be huge
        a.thinkText = a.thinkText.slice(-40000);
      }
      a.thinkBody.textContent = a.thinkText;
      a.thinkSum.textContent = '💭 thinking… (' + fmtTok(a.thinkChars) + ' chars)';
      scrollToBottom();
    }
  }
  function appendReasoning(t) {
    if (!t) { return; }
    // a new step's thinking opens its own block BELOW the last tool row: the
    // reads after it start a fresh exploring group, so the log stays in order
    if (!state.assistant) { closeReadGroup(); }
    var a = assistantEl();
    a.thinkChars += t.length;
    a.thinkText += t;
    if (!thinkRaf) { thinkRaf = requestAnimationFrame(flushThink); }
  }

  var pendingDelta = '';
  // Live markdown: re-render the streaming bubble every ~400ms instead of only
  // at close. The RAW source lives in a.raw — once mdRender replaces the DOM,
  // text.textContent reads back the *rendered* text (**bold** → bold), so
  // appending deltas to the DOM would corrupt both the re-render and the dup
  // guard. Deltas go to a.raw; the DOM is always rebuilt from it.
  var mdTimer = 0;
  function scheduleLiveMd(a) {
    if (mdTimer || !window.mdRender) { return; }
    mdTimer = setTimeout(function () {
      mdTimer = 0;
      var b = state.assistant;
      if (!b || !b.got || !b.raw) { return; }
      try { window.mdRender(b.raw, b.text); b.rendered = true; }
      catch (e) { try { b.text.textContent = b.raw; } catch (e2) { /* dead bubble */ } }
    }, 400);
  }
  function flushDelta() {
    rafPending = 0;
    if (!pendingDelta) { return; }
    var a = assistantEl();
    a.raw += pendingDelta;
    if (!a.rendered) { a.text.textContent = a.raw; }   // cheap until the first md pass
    pendingDelta = '';
    a.got = true;
    scheduleLiveMd(a);
    scrollToBottom();
  }
  function appendDelta(t) {
    if (!t) { return; }
    closeReadGroup();   // the model started talking again — exploration phase over
    pendingDelta += t;
    if (!rafPending) {  // one DOM write + one scroll per frame, not per token
      rafPending = requestAnimationFrame(flushDelta);
    }
  }

  var lastFinal = null;  // text of the last closed bubble (dup done guard)
  var replayGen = -1;      // viewGen whose history replay has not settled (-1 = none)
  var pendingDones = [];   // done events held until that replay settles

  // Whitespace-tolerant dup test against the last closed/replayed bubble.
  function isDup(text) {
    return lastFinal !== null &&
      String(text || '').replace(/\s+$/, '') === String(lastFinal).replace(/\s+$/, '');
  }

  // Seal the bubble that is currently streaming: markdown re-render, 'finished'
  // class, dup-guard bookkeeping. Shared by run end and by the moment the model
  // stops talking and starts calling tools (see toolStart).
  function closeAssistant() {
    if (rafPending) { cancelAnimationFrame(rafPending); rafPending = 0; }
    if (thinkRaf) { cancelAnimationFrame(thinkRaf); thinkRaf = 0; }
    if (mdTimer) { clearTimeout(mdTimer); mdTimer = 0; }
    if (pendingDelta) {  // the run closed mid-frame — don't lose the tail
      assistantEl().raw += pendingDelta;
      pendingDelta = '';
    }
    var a = assistantEl();
    if (a.raw.trim()) { a.got = true; }   // text that never reached flushDelta
    var rawText = a.got ? a.raw : '';   // raw markdown source for the dup guard
    a.root.__raw = rawText;             // history.js liveSteps compares these with the saved rows
    a.root.__think = a.thinkText;
    if (a.think) {
      if (!a.thinkChars) { a.think.remove(); }   // no reasoning this turn: no empty block
      else {
        a.think.classList.remove('streaming');   // sealed: the pulse stops
        if (a.thinkText.length > 40000) { a.thinkText = a.thinkText.slice(-40000); }
        a.thinkBody.textContent = a.thinkText;   // final flush (rAF was cancelled)
        a.thinkSum.textContent = '💭 thought (' + fmtTok(a.thinkChars) + ' chars)';
        // collapse once the answer starts, but not under someone reading it
        if (!held) { a.think.open = false; }
      }
    }
    if (!a.got && a.thinkChars) {
      // a step that only thought and then called tools: the thinking block is
      // the whole bubble (toolStart seals it so the next step thinks anew)
      a.text.remove();
      a.root.classList.add('thinkonly');
    } else if (!a.got) {
      a.text.classList.add('dim');
      a.text.textContent = '(no text — tool calls only)';
    } else if (window.mdRender) {
      // final pass from the raw source (the live timer may have last seen a prefix)
      try { window.mdRender(a.raw, a.text); a.rendered = true; }
      catch (e) { a.text.textContent = a.raw; }   // render() clears first: restore the source
    }
    a.root.classList.add('finished');
    if (!a.root.querySelector('.msgts')) {
      var _ts = tsSpan(a.root._ts || (Date.now() / 1000));
      var _mdl = a.model || state.assistantModel || '';
      if (_mdl) {
        var _ms = el('span', 'msgmodel', ' · ' + _mdl);
        _ms.title = 'model that generated this message';
        _ts.appendChild(_ms);
      }
      a.root.appendChild(_ts);
    }
    // copy the RAW markdown source (a.raw) — the DOM is rendered by now; a
    // tool-calls-only bubble has nothing worth copying, so no button there
    if (a.got) { addCopyBtn(a.root, function () { return a.raw; }); }
    hideWaiting();   // the run produced its bubble: the placeholder is done
    // dup-guard: store the RAW streamed text, captured before mdRender turned
    // the DOM node into rendered markdown. The closing done event carries the
    // raw text; comparing it against rendered text never matched, so every
    // unattended run reprinted its final answer a second time.
    lastFinal = a.got ? rawText : null;
    state.assistant = null;
    scrollToBottom();
  }

  // End of a run (or a turn): close whatever is open. When nothing streamed,
  // assistantEl() makes a fresh bubble and the server's full text fills it.
  // model: the model that actually generated this answer (free failover) —
  // stamped on the bubble next to the timestamp so it is visible per message.
  function finishAssistant(fullText, streamed, model) {
    if (model) { state.assistantModel = model; }
    if (rafPending) { cancelAnimationFrame(rafPending); rafPending = 0; }
    if (pendingDelta) {  // the run closed mid-frame — don't lose the tail
      assistantEl().raw += pendingDelta;
      pendingDelta = '';
    }
    var a = assistantEl();
    if (fullText && a.got &&
        String(fullText).replace(/\s+$/, '') !== a.raw.replace(/\s+$/, '')) {
      // The server's done payload is the authoritative final text. After a
      // mid-run reload the fresh page missed the deltas that fired before its
      // SSE reconnected, so the bubble may hold only a tail/partial stream —
      // replace it, and the dup guard then matches the closing done.
      a.raw = String(fullText);
    }
    if (!a.got && fullText) {
      a.raw = String(fullText);
      a.got = true;
    }
    closeAssistant();
  }

  // ---------- pending media chips ----------
  // A chip appears the moment a file is picked/pasted and fills in when the
  // read lands. Before this, state.pending stayed EMPTY while the FileReader
  // ran, so paste-then-Enter sent the message with zero image parts and the
  // chip only materialised afterwards — the "my image never arrives" report.
  function mediaBusy() {
    return state.pending.some(function (f) { return f.loading; });
  }
  function mediaBad() {
    return state.pending.some(function (f) { return f.failed; });
  }
  function renderChips() {
    chips.textContent = '';
    state.pending.forEach(function (f, idx) {
      var chip = el('span', 'fchip' + (f.failed ? ' bad' : ''));
      chip.appendChild(el('span', undefined, f.name + (f.loading ? ' …' : '')));
      if (f.failed) { chip.appendChild(el('span', 'fbad', 'unreadable')); }
      var x = el('button', 'fx', '×');
      x.title = 'remove';
      x.setAttribute('aria-label', 'Remove attachment ' + f.name);
      x.addEventListener('click', function () {
        state.pending.splice(idx, 1);
        renderChips();
      });
      chip.appendChild(x);
      chips.appendChild(chip);
    });
    // Send waits for the reads: sending now would ship an empty attachment
    sendBtn.disabled = (!ta.value.trim() && !state.pending.length) || mediaBusy() || mediaBad();
    steerBtn.disabled = sendBtn.disabled;
  }

  attachBtn.addEventListener('click', function () { fileInput.click(); });

  // shared pipeline for the attach button AND clipboard pastes
  function addImageFiles(files) {
    Array.prototype.forEach.call(files, function (f) {
      if (/^video\//.test(f.type || '') && f.size > 64 * 1024 * 1024) {
        toast(f.name + ' is over the 64 MB video limit — trim it first', 'err');
        return;
      }
      var entry = {
        name: f.name || (/^video\//.test(f.type || '') ? 'pasted-video' : 'pasted-image'),
        mime: f.type || 'application/octet-stream',
        data: '', loading: true
      };
      state.pending.push(entry);
      renderChips();
      var fr = new FileReader();
      fr.onload = function () {
        var m = /^data:([^;,]+)[^,]*;base64,(.*)$/.exec(String(fr.result));
        if (m) { entry.mime = m[1]; entry.data = m[2]; }
        entry.loading = false;
        entry.failed = !entry.data;
        renderChips();
        if (entry.failed) { toast('could not read ' + entry.name + ' — remove it', 'err'); }
      };
      fr.onerror = function () {
        entry.loading = false;
        entry.failed = true;
        renderChips();
        toast('could not read ' + entry.name + ' — remove it', 'err');
      };
      fr.readAsDataURL(f);
    });
  }

  fileInput.addEventListener('change', function () {
    addImageFiles(fileInput.files);
    fileInput.value = '';
  });

  // paste an image (screenshot, copied picture) anywhere in the panel, not
  // just when the composer has focus; plain text/other pastes go untouched
  document.addEventListener('paste', function (e) {
    var cd = e && e.clipboardData;
    if (!cd) { return; }
    var imgs = [];
    // files[] is the normal path, but in VS Code webviews a clipboard image
    // often shows up ONLY under items[] (kind 'file') — reading files alone
    // silently dropped pasted screenshots there.
    Array.prototype.forEach.call(cd.files || [], function (f) {
      if (f && /^(image|video)\//.test(f.type || '')) { imgs.push(f); }
    });
    if (!imgs.length && cd.items) {
      Array.prototype.forEach.call(cd.items, function (it) {
        if (it && it.kind === 'file' && /^(image|video)\//.test(it.type || '')) {
          var f = it.getAsFile && it.getAsFile();
          if (f) { imgs.push(f); }
        }
      });
    }
    if (!imgs.length) { return; }
    e.preventDefault();
    addImageFiles(imgs.map(function (f, i) {
      // clipboard images often have no name — give them a sane one
      if (f.name && f.name !== 'image.png') { return f; }
      try {
        return new File([f], f.name || ('pasted-' + String(f.type || 'image/png').split('/')[0] + '-' + (state.pending.length + i + 1) +
          '.' + String(f.type || 'image/png').split('/')[1]), { type: f.type });
      } catch (err) { return f; }
    }));
  });

  // one reset for Clear / New session / reopening a past conversation
  function resetChatView() {
    viewGen++;               // new view generation: history replay re-arms
    // This view claims its own generation: without this, an EventSource
    // auto-reconnect (no connect() call) would hit es.onopen's
    // replayedGen !== viewGen and replay the whole server history into the
    // just-cleared log — silently undoing the Clear. Callers that DO want a
    // replay (switchChat, closeChat-main) re-arm it with replayedGen = -1
    // before connect(); historyReload/reopen call loadHistory() which claims
    // the gen itself.
    replayedGen = viewGen;
    // the unbounded text-equality dedupe (core.js 'user_msg') must not carry
    // the old chat's sent-texts into the new view: an identical message from
    // another window would be swallowed as "mine"
    state.ownSent = [];
    // A done that arrives before this view's replay settles must wait (dup
    // check needs the replayed rows); held events from the OLD chat are
    // worthless here — drop them.
    pendingDones = [];
    replayGen = viewGen;
    // Safety net: if the replay never settles (server down, SSE never opens),
    // release held done events after 8s instead of freezing the chat. Capture
    // THIS view's generation: viewGen is mutable, and reading it at fire time
    // would release a NEWER chat's held dones early (dup risk) after a fast
    // double switch. flushPendingDones ignores a stale gen.
    var safetyGen = viewGen;
    setTimeout(function () { flushPendingDones(safetyGen); }, 8000);
    // Hard-cancel streaming leftovers from the previous chat: a pending rAF
    // flush or live-markdown timer would otherwise insert a node into the new
    // chat's log (old text bleeding through, and it used to defeat the replay
    // guard).
    if (rafPending) { cancelAnimationFrame(rafPending); rafPending = 0; }
    pendingDelta = '';
    if (mdTimer) { clearTimeout(mdTimer); mdTimer = 0; }
    hideWaiting();   // the placeholder belonged to the old chat's run
    state.assistant = null;
    lastFinal = null;
    log.textContent = '';
    resetLogCap();
    // the jump pill and its unseen counters belong to the OLD chat's log —
    // a fresh view starts at the bottom with nothing unseen (see the scroll
    // handler in core.js for the same reset on a normal scroll-to-bottom)
    held = false;
    stick = true;
    chatPos = null;
    // the worker strip starts over too: no toggle of the old chat's carries over
    wsUserSet = false;
    wsWasAlive = true;
    showJump(false);
    resetUnseen();
    emptyEl = null;
    showEmpty();
    state.openTools = {};
    state.readGroup = null;
    // swarm batch lines belonged to the OLD chat's log (their nodes lived in
    // group heads / the strip): drop them; /api/state resyncs this chat's
    // running fan-outs on the next refreshState
    if (typeof batchesClear === 'function') { batchesClear(); }
    lastFinal = null;
    state.plan = [];
    renderPlan();
    // agent ids collide across chats (every chat has its own #main/#1…) —
    // never carry the previous chat's graph into the new view
    state.agents = {};
    renderAgents();
    renderWorkers();   // strip belongs to the old chat: hide until this one reports
    // jobs are per-chat too (ids collide across chats): wipe and let the new
    // chat's connect() → fetchJobs() re-seed them
    state.jobs = {};
    state.jobOut = {};
    jobOpen = false;
    jobPanel.classList.add('collapsed');
    jobChev.textContent = '▾';
    renderJobs();
    // the board feed + graph are per-chat too: wipe them (ids and rows collide
    // across chats); opening the Board tab re-fetches this chat's board
    if (typeof bdList !== 'undefined') {
      clear(bdList);
      bdList.appendChild(bdEmpty);   // cleared != broken: keep the hint
      clear(bdGraph);
      // hand-off links belong to the chats we just left: ghost main nodes and
      // lanes for them must not survive into the new chat's graph
      bdLinks = {};
    }
    closeTranscript(); // the drawer + its 2s poll belong to the old chat: a
                       // switch must not keep polling #3 under a new chat
    if (state.pending.length) {
      // staged images were picked for the OLD chat's next message
      state.pending = [];
      renderChips();
    }
  }
  function dropQueue() {
    // the dropped texts never go out — drop the dashed "waiting" look so the
    // bubbles don't sit there looking like they're still pending
    state.queue.forEach(function (b) {
      if (b && b.bubble && b.bubble.classList) { b.bubble.classList.remove('queued'); }
    });
    if (state.queue.length) { line(state.queue.length + ' queued message(s) dropped', 'info'); }
    state.queue = [];
    state.queueHeld = false;
    renderQueue();
  }
  function postJson(p, body) {
    return post(p, body).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) { return { ok: r.ok, d: d || {} }; });
    });
  }

  clearBtn.addEventListener('click', resetChatView);

  compactBtn.addEventListener('click', function () {
    // busy is fine now: the server parks the request and the worker folds the
    // history at its next step boundary (the answer arrives as an info line)
    compactBtn.disabled = true;
    compactBtn.textContent = '✂…';
    // announce before the request: the summarizer call can take a while and
    // the server's own 'info' line only arrives once compaction starts
    toast(state.busy ? 'compact queued — it folds the history at the next step of the run'
      : 'compacting… summarizing the middle of the history', 'info');
    cons('compact requested' + (state.busy ? ' (mid-run)' : ''), 'info');
    post('/api/run', { text: '/compact', session: state.chat }).then(function (r) {
      if (r.status === 409) { toast('server busy', 'info'); return; }   // older server
      // the answer (compacted: N → M messages) arrives as info + done events;
      // poll the chip a few times — the ctx number only moves after the run
      [400, 1500, 3000].forEach(function (ms) { setTimeout(function () { refreshState(); }, ms); });
    }).catch(function () { toast('cannot reach the server'); })
      .finally(function () { compactBtn.disabled = false; compactBtn.textContent = '✂'; });
  });

  newSessBtn.addEventListener('click', function () {
    if (state.busy) { toast('stop the run first — New session needs a quiet server', 'info'); return; }
    postJson('/api/session/new', { session: state.chat }).then(function (x) {
      if (!x.ok) {
        toast('new session failed: ' + (x.d.error || 'server too old?'));
        return;
      }
      resetChatView();
      dropQueue();
      setCtx(0);
      refreshState();
      toast('new session started' + (x.d.archived ? ' — the previous one is in History' : ''), 'good');
      cons('new session' + (x.d.archived ? ' — archived ' + x.d.archived : ''), 'info');
    }).catch(function () { toast('cannot reach the server'); });
  });
