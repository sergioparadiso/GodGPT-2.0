/* GodGPT2 chat webview — core.js. core: helpers, state, DOM skeletons, tabs/showTab, console feed, stop, log/scroll helpers, empty state, toasts, messages, SSE transport, multi-chat tab bar.
 * Plain classic script (no build step): top-level vars/functions are globals
 * shared with the other webview/*.js files, loaded in order after md.js. */
'use strict';

  var app = document.getElementById('app');
  var PORT = Number(document.body.getAttribute('data-port')) || 8712;
  var API = 'http://127.0.0.1:' + PORT;
  // The VS Code host bridge (null when the page is opened in a plain browser).
  var vscodeApi = (typeof acquireVsCodeApi === 'function') ? acquireVsCodeApi() : null;

  // View state that must survive a panel reload (Reload Chat UI, server
  // respawn): the active chat id and per-chat composer drafts. Kept in the
  // webview state API when hosted by VS Code, mirrored to localStorage like
  // the queue copy (send.js) so a plain browser tab keeps it too.
  var VIEW_KEY = 'godgpt.view';
  function loadView() {
    var v = null;
    try { v = vscodeApi && vscodeApi.getState ? vscodeApi.getState() : null; } catch (e) { v = null; }
    if (!v || typeof v !== 'object') {
      try { v = JSON.parse(localStorage.getItem(VIEW_KEY) || 'null'); } catch (e) { v = null; }
    }
    return v && typeof v === 'object' ? v : {};
  }
  function savedChatId() {
    var c = loadView().chat;
    return typeof c === 'string' && /^[a-z0-9][a-z0-9-]{0,31}$/.test(c) ? c : '';
  }

  var state = {
    busy: false,
    sentAt: 0,
    queue: [],        // messages typed mid-run; dispatched in order when it ends
    queueHeld: false, // after Stop the queue waits for the user (Send now / Discard)
    steering: false,  // a steer is in flight: the next done hands over to it, stay busy
    lastActivity: 0,  // ms of the last SSE event — feeds the stall watchdog
    connected: false,
    pending: [],      // [{name, mime, data(base64)}]
    openTools: {},    // tool name -> [{el, done}] rows awaiting their tool_end
    assistant: null,  // current streaming assistant bubble {root, text, got}
    agents: {},       // id -> record from the hub (live graph)
    seen: {},         // id -> last status we painted (to spot transitions)
    jobs: {},         // id -> latest background job dict {id,kind,label,status,started,ended,exit,agent_ids}
    jobOut: {},       // job id -> live output tail (capped, feeds the panel's <pre>)
    openAgent: null,  // id whose transcript drawer is open (Agents tab)
    rag: null,        // last /api/rag status
    plan: [],         // live todo checklist from the main agent
    planOpen: true,   // pinned plan panel expanded?
    mem: [],          // memory entries (Memory tab)
    readGroup: null,  // open group of consecutive read-only tool rows
    runTools: null,   // this run's tool calls [{name, ok}] -> the "Worked for" summary
    runStart: 0,      // ms the current run began (feeds the pill's duration)
    gears: (function () {
      try { return localStorage.getItem('godgpt.gears') === '1'; } catch (e) { return false; }
    })(),             // show internal gears (persisted; storage may be blocked)
    showThinking: (function () {
      try { return localStorage.getItem('godgpt.thinking') !== '0'; } catch (e) { return true; }
    })(),             // show the model's reasoning stream (persisted, default on)
    chat: document.body.getAttribute('data-chat') || savedChatId() || 'main',   // active chat id (restored after a reload; a gone one falls back to main in refreshState) (a chat window opens on its own chat) (the server's default chat is "main")
    chats: null,      // [{id, busy, title, messages}] from /api/state (null until first state)
    unseen: { rows: 0, critical: 0 },  // rows / rows-needing-you that arrived while scrolled up (jump badge)
    tab: 'chat'
  };

  // Replay generation: bumped by resetChatView on every view reset. loadHistory
  // claims the current gen (replayedGen) so es.onopen replays history exactly
  // once per view generation — a stray late node can't make the old
  // logHasContent() guard skip the replay, and an EventSource auto-reconnect
  // (same gen) never double-replays.
  var viewGen = 0, replayedGen = -1;

  // ---------- tiny DOM helpers ----------
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) { e.className = cls; }
    if (text !== undefined && text !== null) { e.textContent = String(text); }
    return e;
  }
  function clear(node) { node.textContent = ''; }
  // A span/div with a click handler is mouse-only: give it the button semantics
  // (tab focus + Enter/Space activation) keyboard users need. Call after the
  // click listener is attached; returns the element so it chains into append.
  function makeClickable(e) {
    e.tabIndex = 0;
    e.setAttribute('role', 'button');
    e.addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter' || ev.key === ' ') {
        ev.preventDefault();
        e.click();
      }
    });
    return e;
  }
  function fmtTok(n) {
    n = Number(n || 0);
    if (n >= 1e6) { return (n / 1e6).toFixed(n >= 1e8 ? 0 : 1) + 'M'; }
    if (n >= 1000) { return (n / 1000).toFixed(n >= 1e5 ? 0 : 1) + 'k'; }
    return String(n);
  }
  function fmtAgo(sec) {
    var d = Date.now() / 1000 - Number(sec || 0);
    if (d < 60) { return 'just now'; }
    if (d < 3600) { return Math.round(d / 60) + ' min ago'; }
    if (d < 86400) { return Math.round(d / 3600) + ' h ago'; }
    var t = new Date(sec * 1000);
    return t.toLocaleDateString() + ' ' + t.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }

  // ---------- layout: one header bar, three zones ----------
  // left = brand + live status · middle = the six tabs · right = context
  // chips + action icons. The attach button moved to the composer, next to
  // the message it attaches to. Zones wrap instead of squashing.
  var hdr = el('div', 'hdr');
  var hdrLeft = el('div', 'hdr-left');
  var hdrMid = el('div', 'hdr-mid');
  var hdrRight = el('div', 'hdr-right');
  // brand wordmark: a real <a target="_blank"> — the webview intercepts those
  // and opens the external browser (same mechanism md.js linkNode uses).
  var brand = document.createElement('a');
  brand.className = 'brand';
  brand.href = 'https://github.com/sergioparadiso/GodGPT-2.0';
  brand.target = '_blank';
  brand.rel = 'noopener';
  brand.title = 'GodGPT2 on GitHub';
  brand.appendChild(document.createTextNode('\u276F '));   // ❯ terminal prompt, not a sparkle
  var brandTxt = el('span', 'brandtxt', 'GodGPT2');
  brand.appendChild(brandTxt);
  var modelChip = el('span', 'chip modelchip', '—');
  // click: pick the model of THIS chat (openModelMenu); the dot = it has its own
  modelChip.setAttribute('aria-haspopup', 'dialog');
  modelChip.setAttribute('aria-expanded', 'false');
  modelChip.addEventListener('click', function () {
    if (modelMenu) { closeModelMenu(); } else { openModelMenu(); }
  });
  makeClickable(modelChip);
  // thinking level of THIS chat (GET/POST /api/chat/<id>/think; openThinkMenu).
  // Hidden until /api/state carries `think`: an older server has no endpoint.
  // style.display, not [hidden]: the .chip display rule would beat it.
  var THINK_LEVELS = [['auto', 'auto'], ['off', 'off'], ['low', 'low'],
                      ['medium', 'mid'], ['high', 'high'], ['max', 'max']];
  function thinkLabel(v) {
    for (var i = 0; i < THINK_LEVELS.length; i++) {
      if (THINK_LEVELS[i][0] === v) { return THINK_LEVELS[i][1]; }
    }
    return v || '?';
  }
  var thinkChip = el('span', 'chip thinkchip', '\uD83D\uDCAD \u2026');
  thinkChip.style.display = 'none';
  thinkChip.setAttribute('aria-haspopup', 'menu');
  thinkChip.setAttribute('aria-expanded', 'false');
  thinkChip.setAttribute('aria-label', 'Thinking level');
  thinkChip.addEventListener('click', function () {
    if (thinkMenu) { closeThinkMenu(); } else { openThinkMenu(); }
  });
  makeClickable(thinkChip);
  var thinkDefault = null;   // project default, from the last GET/POST reply
  // level undefined = this server knows no thinking levels: hide the chip
  function paintThink(level, eff, def) {
    if (def !== undefined) { thinkDefault = def || 'auto'; }
    if (level === undefined) {
      thinkChip.style.display = 'none';
      closeThinkMenu();
      return;
    }
    level = level || 'auto';
    var lab = thinkLabel(level);
    thinkChip.style.display = '';
    thinkChip.textContent = '\uD83D\uDCAD ' + lab;
    var t = 'thinking level of this chat: ' + lab;
    if (level === 'auto') { t += eff ? ' (effective now: ' + thinkLabel(eff) + ')' : ' (the model decides)'; }
    else if (eff && eff !== level) { t += ' (effective: ' + thinkLabel(eff) + ')'; }
    if (thinkDefault) { t += '\nproject default: ' + thinkLabel(thinkDefault); }
    thinkChip.title = t + '\nclick to change \u2014 applies from the next model call';
    thinkChip.setAttribute('aria-label', 'Thinking level: ' + lab +
      (level === 'auto' && eff ? ', effective ' + thinkLabel(eff) : ''));
  }
  // root/safety chips carry an icon + a text span: narrow widths hide the
  // text (CSS) and the title tooltip keeps the full value reachable.
  var rootChip = el('span', 'chip dim iconchip', '');
  var rootIco = el('span', 'chipico', '\uD83D\uDCC1');
  var rootTxt = el('span', 'chiptxt', '');
  rootChip.appendChild(rootIco);
  rootChip.appendChild(rootTxt);
  var safetyChip = el('span', 'chip iconchip', '');
  var safetyIco = el('span', 'chipico', '\uD83D\uDEE1');
  var safetyTxt = el('span', 'chiptxt', '');
  safetyChip.appendChild(safetyIco);
  safetyChip.appendChild(safetyTxt);
  var planChip = el('span', 'chip planchip', 'PLAN');
  planChip.title = 'plan mode is ON — the agent is read-only; type /plan to turn it off';
  planChip.style.display = 'none';
  planChip.style.cursor = 'pointer';
  planChip.addEventListener('click', function () {
    // toggle without touching the composer draft; the server answers /plan itself
    if (state.busy) { return; }
    post('/api/run', { text: '/plan', session: state.chat }).then(function () { refreshState(); })
      .catch(function () {
        // the toggle never reached the server: without this the chip keeps
        // its old state and the user believes plan mode flipped
        toast('cannot reach the server — plan mode unchanged');
        refreshState();
      });
  });
  makeClickable(planChip);
  var tokChip = el('span', 'chip dim tokchip', 'ctx —');
  var tokFill = el('span', 'tokfill');
  tokChip.title = 'context in use / context window — click for the Console';
  tokChip.style.cursor = 'pointer';
  tokChip.addEventListener('click', function () { showTab('console'); });
  makeClickable(tokChip);
  var dot = el('span', 'dot');
  var statusEl = el('span', 'status', 'connecting…');
  statusEl.setAttribute('role', 'status');   // connection changes are announced
  var gearsBtn = el('button', 'hbtn icon gearsbtn', '⚙');
  gearsBtn.title = 'Gears: show the machine — every tool call, diff, argument and internal line. Off = a calm transcript where each summary still expands.';
  gearsBtn.addEventListener('click', function () {
    keepView(function () { setGears(!state.gears); });   // the rows being read stay put
  });
  var thinkBtn = el('button', 'hbtn icon thinkbtn', '💭');
  thinkBtn.title = 'Thinking: show the model\u2019s thinking stream (reasoning models) in a collapsible block above each answer';
  thinkBtn.addEventListener('click', function () { setThinking(!state.showThinking); });
  var attachBtn = el('button', 'hbtn icon attachbtn');
  // drawn in the text colour: the 📎 emoji is dark grey, unreadable on dark themes
  (function () {
    var ns = 'http://www.w3.org/2000/svg';
    var svg = document.createElementNS(ns, 'svg'), p = document.createElementNS(ns, 'path');
    [['viewBox', '0 0 16 16'], ['width', '16'], ['height', '16'], ['aria-hidden', 'true']].forEach(function (a) { svg.setAttribute(a[0], a[1]); });
    [['d', 'M11.5 4.5v6a3.5 3.5 0 0 1-7 0V4a2.25 2.25 0 0 1 4.5 0v6.25a1 1 0 0 1-2 0V5'], ['fill', 'none'],
     ['stroke', 'currentColor'], ['stroke-width', '1.2'], ['stroke-linecap', 'round']].forEach(function (a) { p.setAttribute(a[0], a[1]); });
    svg.appendChild(p);
    attachBtn.appendChild(svg);
  }());
  attachBtn.title = 'Attach image(s)/video to your next message — or just paste one anywhere in the panel';
  var compactBtn = el('button', 'hbtn icon', '✂');
  compactBtn.textContent = '✂';
  compactBtn.title = 'Compact: summarize the conversation now — frees context without losing the thread; works during a run too (folds at the next step) (same as /compact)';
  var clearBtn = el('button', 'hbtn icon', '🧹');
  clearBtn.title = 'Clear this view (the conversation keeps running)';
  var histBtn = el('button', 'hbtn icon', '🕘');
  histBtn.title = 'History: past conversations — open one to continue it';
  var newSessBtn = el('button', 'hbtn icon', '✨');
  newSessBtn.title = 'New session: start fresh — the current conversation is archived (reopen it from History) and the agent starts empty';
  // icon-only buttons: the emoji is their accessible name unless we give one
  [[gearsBtn, 'Gears'], [thinkBtn, 'Thinking stream'], [attachBtn, 'Attach image'],
   [compactBtn, 'Compact conversation'], [clearBtn, 'Clear view'],
   [histBtn, 'History'], [newSessBtn, 'New session']].forEach(function (p) {
    p[0].setAttribute('aria-label', p[1]);
  });
  hdrLeft.appendChild(brand);
  hdrLeft.appendChild(dot);
  hdrLeft.appendChild(statusEl);
  // the status chips read left-to-right right after the tabs (user: this bar
  // belongs on the left); only the action buttons stay right-aligned
  var chipBar = el('span', 'chipbar');
  [modelChip, thinkChip, rootChip, safetyChip, planChip, tokChip].forEach(function (x) { chipBar.appendChild(x); });
  hdrMid.appendChild(chipBar);
  [gearsBtn, thinkBtn, compactBtn, clearBtn, histBtn, newSessBtn].forEach(function (x) { hdrRight.appendChild(x); });
  hdr.appendChild(hdrLeft);
  hdr.appendChild(hdrMid);
  hdr.appendChild(hdrRight);

  var tabs = el('div', 'tabs');
  var tabBtns = {};
  var TAB_LABELS = { chat: 'Chat', board: 'Board', agents: 'Agents', memory: 'Memory', rag: 'RAG', console: 'Console', settings: 'Settings' };
  var TAB_KEYS = Object.keys(TAB_LABELS);
  tabs.setAttribute('role', 'tablist');
  TAB_KEYS.forEach(function (t) {
    var b = el('button', 'tab', TAB_LABELS[t]);
    b.setAttribute('role', 'tab');
    b.setAttribute('aria-selected', 'false');
    b.tabIndex = -1;  // roving focus: Alt+1..7 or the arrow keys move it
    b.addEventListener('click', function () { showTab(t); });
    tabs.appendChild(b);
    tabBtns[t] = b;
  });
  tabs.addEventListener('keydown', function (e) {
    if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') { return; }
    var i = TAB_KEYS.indexOf(state.tab);
    showTab(TAB_KEYS[(i + (e.key === 'ArrowRight' ? 1 : TAB_KEYS.length - 1)) % TAB_KEYS.length]);
    tabBtns[state.tab].focus();
    e.preventDefault();
  });
  // narrow panel: the strip scrolls sideways (no visible scrollbar); a soft
  // edge fade says more tabs hide on that side, and showTab keeps the active
  // tab in view
  function tabsEdges() {
    var max = tabs.scrollWidth - tabs.clientWidth;
    tabs.classList.toggle('more-l', max > 1 && tabs.scrollLeft > 1);
    tabs.classList.toggle('more-r', max > 1 && tabs.scrollLeft < max - 1);
    if (tabMore) { tabMore.hidden = !(max > 1); }
  }
  function tabIntoView(t) {
    var b = tabBtns[t];
    if (!b || tabs.scrollWidth <= tabs.clientWidth + 1) { tabsEdges(); return; }
    var pad = 32, l = b.offsetLeft, r = l + b.offsetWidth;   // clear of the 28px fade
    if (l - pad < tabs.scrollLeft) { tabs.scrollLeft = Math.max(0, l - pad); }
    else if (r + pad > tabs.scrollLeft + tabs.clientWidth) { tabs.scrollLeft = r + pad - tabs.clientWidth; }
    tabsEdges();
  }
  tabs.addEventListener('scroll', tabsEdges, { passive: true });
  // overflow affordance: the edge fade alone hid Settings (unreachable at
  // 360px, clipped at 800px) — a '⋯' button lists the tabs not fully in view
  var tabMore = el('button', 'hbtn icon tabmore', '⋯');
  tabMore.title = 'More tabs';
  tabMore.setAttribute('aria-label', 'More tabs');
  tabMore.setAttribute('aria-haspopup', 'menu');
  tabMore.setAttribute('aria-expanded', 'false');
  tabMore.hidden = true;
  var tabMenu = null;
  function closeTabMenu() {
    if (tabMenu && tabMenu.parentNode) { tabMenu.parentNode.removeChild(tabMenu); }
    tabMenu = null;
    tabMore.setAttribute('aria-expanded', 'false');
  }
  tabMore.addEventListener('click', function (ev) {
    ev.stopPropagation();
    if (tabMenu) { closeTabMenu(); return; }
    var sl = tabs.scrollLeft, sw = tabs.clientWidth;
    var keys = TAB_KEYS.filter(function (k) {
      var b = tabBtns[k], l = b.offsetLeft, r = l + b.offsetWidth;
      return (sl > 1 && l < sl + 12) || r > sl + sw - 12;   // clipped or under the fade
    });
    if (!keys.length) { keys = TAB_KEYS.slice(); }
    tabMenu = el('div', 'tabmenu');
    tabMenu.setAttribute('role', 'menu');
    keys.forEach(function (k) {
      var it = el('button', 'tabmenuit' + (k === state.tab ? ' on' : ''), TAB_LABELS[k]);
      it.setAttribute('role', 'menuitem');
      it.addEventListener('click', function () {
        closeTabMenu(); showTab(k);
        if (tabBtns[k]) { tabBtns[k].focus(); }   // not body: keyboard users stay in the bar
      });
      tabMenu.appendChild(it);
    });
    tabMenu.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') { e.stopPropagation(); e.preventDefault(); closeTabMenu(); tabMore.focus(); return; }
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp' || e.key === 'Home' || e.key === 'End') {
        e.preventDefault();
        var its = Array.prototype.slice.call(tabMenu.querySelectorAll('button'));
        var at = its.indexOf(document.activeElement), n = its.length;
        var to = e.key === 'Home' ? 0 : e.key === 'End' ? n - 1
          : (at + (e.key === 'ArrowDown' ? 1 : n - 1)) % n;
        if (its[to]) { its[to].focus(); }
      }
    });
    var rc = tabMore.getBoundingClientRect();
    tabMenu.style.top = Math.round(rc.bottom + 2) + 'px';
    tabMenu.style.right = Math.max(4, Math.round(window.innerWidth - rc.right)) + 'px';
    document.body.appendChild(tabMenu);
    tabMore.setAttribute('aria-expanded', 'true');
    var first = tabMenu.querySelector('button');
    if (first) { first.focus(); }
  });
  document.addEventListener('click', function (ev) {
    if (tabMenu && !tabMenu.contains(ev.target)) { closeTabMenu(); }
  });
  if (window.ResizeObserver) {
    new ResizeObserver(function () { tabIntoView(state.tab); }).observe(tabs);
  } else {
    window.addEventListener('resize', function () { tabIntoView(state.tab); });
  }

  // ---------- per-chat model picker (header model chip) ----------
  // Everything here goes to /api/chat/<id>/model. Never POST /api/profiles
  // action=use from this menu: that switches the whole project.
  var modelMenu = null;
  function closeModelMenu(refocus) {
    if (modelMenu && modelMenu.parentNode) { modelMenu.parentNode.removeChild(modelMenu); }
    modelMenu = null;
    modelChip.setAttribute('aria-expanded', 'false');
    if (refocus) { modelChip.focus(); }
  }
  function placeModelMenu() {
    if (!modelMenu) { return; }
    var rc = modelChip.getBoundingClientRect();
    var top = Math.round(rc.bottom + 2);
    modelMenu.style.top = top + 'px';
    modelMenu.style.maxHeight = Math.max(120, window.innerHeight - top - 8) + 'px';
    modelMenu.style.left = Math.max(4, Math.min(Math.round(rc.left),
      window.innerWidth - modelMenu.offsetWidth - 4)) + 'px';
  }
  // Response -> payload, or a throw carrying text fit for the menu
  function modelReply(r) {
    return r.json().catch(function () { return {}; }).then(function (d) {
      if (r.ok && d && d.ok !== false) { return d; }
      var why = (d && d.error) || ('HTTP ' + r.status);
      if (r.status === 409) { why = 'chat is running — wait or stop it'; }
      else if (r.status === 404) { why += ' (chat closed, or server too old: restart it)'; }
      throw new Error(why);
    });
  }
  function modelErrText(e) {
    var t = String((e && e.message) || e);
    return /failed to fetch|networkerror/i.test(t) ? 'cannot reach the server' : t;
  }
  // provider aliases the server accepts (serve_cmds.py _PROVIDER_ALIASES)
  function modelProv(p) {
    var a = { 'openai-compatible': 'openai', vllm: 'openai', lmstudio: 'openai', llamacpp: 'openai',
              claude: 'claude-cli', 'claude-code': 'claude-cli' };
    return a[p] || p || '';
  }
  function sameModelServer(a, b) {
    var p = modelProv(a.provider);
    function url(x) { return String(x.base_url || '').trim().replace(/\/+$/, ''); }
    if (p !== modelProv(b.provider)) { return false; }
    return (p !== 'ollama' && p !== 'openai') || url(a) === url(b);   // the others have no URL
  }
  function openModelMenu() {
    closeModelMenu();
    // the chat this menu is about: every request below uses it, never
    // state.chat, which may have moved on by the time a reply lands
    var id = state.chat;
    var url = '/api/chat/' + encodeURIComponent(id) + '/model';
    var sending = false, conf = null;   // conf: the /api/config reply, to repaint
    var m = el('div', 'tabmenu modelmenu');
    modelMenu = m;
    m.setAttribute('role', 'dialog');
    m.setAttribute('aria-label', 'Model for this chat');
    m.tabIndex = -1;
    var list = el('div', 'modelmenulist');
    list.appendChild(el('div', 'modelmenunote', 'loading…'));
    var note = el('div', 'modelmenunote modelmenumsg');
    note.setAttribute('role', 'alert');
    note.hidden = true;
    m.appendChild(list);
    m.appendChild(note);
    m.appendChild(el('div', 'modelmenunote modelmenufoot',
                     'Applies to this chat only, from its next message'));
    function alive() { return modelMenu === m; }
    function say(t, bad) {
      note.textContent = t || '';
      note.hidden = !t;
      note.classList.toggle('bad', !!bad);
      if (bad && !m.contains(document.activeElement)) { m.focus(); }
    }
    function apply(body) {
      if (sending) { return; }
      sending = true;
      m.classList.add('sending');
      say('applying…');
      post(url, body).then(modelReply).then(function (d) {
        sending = false;
        m.classList.remove('sending');
        if (d.note && alive()) { say(d.note); paint(d, conf); }   // stay open: the note is about this pick
        else if (d.note) { toast('chat ' + id + ': ' + d.note, 'info'); }
        else if (alive()) { closeModelMenu(true); }
        if (state.chat === id) { refreshState(); }
      }).catch(function (e) {
        sending = false;
        m.classList.remove('sending');
        if (alive()) { say(modelErrText(e), true); }
        else { toast('model of chat ' + id + ' not changed: ' + modelErrText(e)); }
      });
    }
    function item(label, on, title, go) {
      var it = el('button', 'tabmenuit' + (on ? ' on' : ''), (on ? '✓ ' : '') + label);
      it.title = title || '';
      if (on) { it.setAttribute('aria-current', 'true'); }
      it.addEventListener('click', go);
      list.appendChild(it);
      return it;
    }
    function paint(d, cfg) {
      var def = d['default'] || {};
      var profs = cfg.profiles || [];
      var noClaude = cfg.claude_enabled === false;
      var claudeOff = 'claude-cli is disabled in Settings';
      clear(list);
      item('Project default (' + (def.model || 'auto') + ')', !d.override,
           (def.provider || '?') + ' · ' + (def.base_url || ''), function () { apply({ reset: true }); });
      // a profile with another model counts as custom
      var own = profs.filter(function (p) { return p.name === d.profile; })[0];
      var custom = !!d.override && (!d.profile || (!!own && (own.model || '') !== (d.model || '')));
      profs.forEach(function (p) {
        var it = item(p.name + (p.model ? ' · ' + p.model : ''), !!d.override && !custom && d.profile === p.name,
                      (p.provider || '?') + ' · ' + (p.base_url || ''), function () { apply({ profile: p.name }); });
        if (noClaude && p.provider === 'claude-cli') { it.disabled = true; it.title = claudeOff; }
      });
      var form = el('div', 'modelmenuform');
      form.hidden = !custom;
      var more = item('Custom…', custom, 'another provider, server or model', function () {
        form.hidden = !form.hidden;
        more.setAttribute('aria-expanded', String(!form.hidden));
        placeModelMenu();
        if (!form.hidden) { mIn.focus(); }
      });
      more.setAttribute('aria-expanded', String(custom));
      function row(label, w) {
        var l = el('label', 'modelmenurow');
        l.appendChild(el('span', '', label));
        l.appendChild(w);
        form.appendChild(l);
        return l;
      }
      var provs = [['ollama', 'ollama'], ['openai', 'openai (vLLM, …)'],
                   ['claude-cli', noClaude ? 'claude-cli (disabled)' : 'claude-cli'], ['free', 'free']];
      // an alias (vllm, lmstudio, …): without its option the select would be empty
      if (d.provider && !provs.some(function (o) { return o[0] === d.provider; })) {
        provs.push([d.provider, d.provider]);
      }
      var pSel = mkSel(provs);
      Array.prototype.forEach.call(pSel.options, function (o) {
        if (modelProv(o.value) === 'claude-cli' && noClaude) { o.disabled = true; o.title = claudeOff; }
      });
      pSel.value = d.provider || 'ollama';
      row('provider', pSel);
      var uIn = el('input', 'setin');
      uIn.placeholder = 'http://127.0.0.1:11434';
      uIn.value = d.base_url || '';
      var uRow = row('server URL', uIn);
      var mIn = el('input', 'setin');
      mIn.value = d.model || '';
      var dl = document.createElement('datalist');
      dl.id = 'chat-model-list';
      mIn.setAttribute('list', dl.id);
      row('model', mIn);
      form.appendChild(dl);
      function hasUrl() { return /^(ollama|openai)$/.test(modelProv(pSel.value)); }
      function endpoint() {
        var b = { provider: pSel.value };
        if (hasUrl() && uIn.value.trim()) { b.base_url = uIn.value.trim(); }
        return b;
      }
      // the URL belongs to the provider it was loaded with: do not carry it over
      pSel.addEventListener('change', function () {
        if (pSel.value !== d.provider && uIn.value === (d.base_url || '')) { uIn.value = ''; }
        else if (pSel.value === d.provider && !uIn.value) { uIn.value = d.base_url || ''; }
        uRow.hidden = !hasUrl();
        clear(dl);
      });
      uRow.hidden = !hasUrl();
      // the profile these fields describe (the chat's own first): the server
      // needs its name to list models with that profile's key
      function profileOf(b) {
        if (d.override && d.profile && sameModelServer(b, d)) { return d.profile; }
        if (sameModelServer(b, def)) { return ''; }
        var hit = profs.filter(function (p) { return sameModelServer(b, p); });
        return hit.length ? hit[0].name : '';
      }
      var listed = '';   // the profile 'list models' used last
      // the profile whose key Apply must keep: the chat's own or the listed
      // one, as long as the form still names that profile's server
      function keyProfile(b) {
        if (d.override && d.profile && sameModelServer(b, d)) { return d.profile; }
        return profs.some(function (p) { return p.name === listed && sameModelServer(b, p); }) ? listed : '';
      }
      var acts = el('div', 'modelmenuacts');
      var lb = el('button', 'hbtn', 'list models');
      var ab = el('button', 'hbtn', 'Apply');
      acts.appendChild(lb);
      acts.appendChild(ab);
      form.appendChild(acts);
      lb.addEventListener('click', function () {
        var b = endpoint(), prof = profileOf(b);
        if (prof) { b.profile = prof; }
        listed = prof;
        lb.disabled = true;
        say('asking the server…');
        post('/api/models', b).then(modelReply).then(function (x) {
          lb.disabled = false;
          if (!alive()) { return; }
          clear(dl);
          (x.models || []).forEach(function (k) {   // plain ids, or {id, ready, reason}
            var obj = !!k && typeof k === 'object';
            var mid = obj ? String(k.id || k.name || '') : String(k || '');
            if (!mid) { return; }
            var op = document.createElement('option');
            op.value = mid;
            if (obj && k.ready === false) { op.label = 'not ready' + (k.reason ? ': ' + k.reason : ''); }
            dl.appendChild(op);
          });
          say(dl.childNodes.length + ' models: pick or type');
          mIn.focus();
        }).catch(function (e) {
          lb.disabled = false;
          if (alive()) { say('models: ' + modelErrText(e), true); }
        });
      });
      function applyCustom() {
        var b = endpoint(), prof = keyProfile(b), name = mIn.value.trim();
        if (!name) { say('type a model name', true); return; }
        if (prof) { b = { profile: prof }; }   // the server adds its URL and key
        b.model = name;
        apply(b);
      }
      ab.addEventListener('click', applyCustom);
      [uIn, mIn].forEach(function (i) {
        i.autocomplete = 'off';
        i.spellcheck = false;
        i.addEventListener('keydown', function (e) {
          if (e.key === 'Enter') { e.preventDefault(); applyCustom(); }
        });
      });
      list.appendChild(form);
      placeModelMenu();
      var first = list.querySelector('.tabmenuit.on') || list.querySelector('.tabmenuit');
      if (first) { first.focus(); }
    }
    m.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') { e.stopPropagation(); e.preventDefault(); closeModelMenu(true); return; }
      if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') { return; }
      // only between menu rows: the select and the datalist need their arrows
      var its = Array.prototype.slice.call(list.querySelectorAll('.tabmenuit:not(:disabled)'));
      var at = its.indexOf(document.activeElement), n = its.length;
      if (at < 0) { return; }
      e.preventDefault();
      its[(at + (e.key === 'ArrowDown' ? 1 : n - 1)) % n].focus();
    });
    document.body.appendChild(m);   // not in the chip bar: it clips overflow
    modelChip.setAttribute('aria-expanded', 'true');
    placeModelMenu();
    m.focus();
    Promise.all([
      fetch(API + url).then(modelReply),
      fetch(API + '/api/config').then(modelReply)
    ]).then(function (a) {
      if (!alive()) { return; }
      conf = a[1];
      say(a[0].note);
      paint(a[0], conf);
    }).catch(function (e) {
      if (!alive()) { return; }
      clear(list);
      say('cannot show the models: ' + modelErrText(e), true);
    });
  }
  // capture phase: handlers that stop propagation (the '⋯' tab menu) still close it
  document.addEventListener('click', function (ev) {
    if (modelMenu && !modelMenu.contains(ev.target) && !modelChip.contains(ev.target)) { closeModelMenu(); }
  }, true);
  window.addEventListener('resize', placeModelMenu);

  // ---------- per-chat thinking level (header 💭 chip) ----------
  // /api/chat/<id>/think: never 409 (applies to the next model call, even
  // mid-run); 404 = an older server, so the chip hides instead of erroring.
  var thinkMenu = null;
  function closeThinkMenu(refocus) {
    if (thinkMenu && thinkMenu.parentNode) { thinkMenu.parentNode.removeChild(thinkMenu); }
    thinkMenu = null;
    thinkChip.setAttribute('aria-expanded', 'false');
    if (refocus) { thinkChip.focus(); }
  }
  function placeThinkMenu() {
    if (!thinkMenu) { return; }
    var rc = thinkChip.getBoundingClientRect();
    thinkMenu.style.top = Math.round(rc.bottom + 2) + 'px';
    thinkMenu.style.left = Math.max(4, Math.min(Math.round(rc.left),
      window.innerWidth - thinkMenu.offsetWidth - 4)) + 'px';
  }
  function thinkReply(r) {
    return r.json().catch(function () { return {}; }).then(function (d) {
      if (r.ok && d && d.ok !== false) { return d; }
      var e = new Error((d && d.error) || ('HTTP ' + r.status));
      e.status = r.status;
      throw e;
    });
  }
  function openThinkMenu() {
    closeThinkMenu();
    var id = state.chat;   // replies about another chat must not paint this one
    var url = '/api/chat/' + encodeURIComponent(id) + '/think';
    var sending = false;
    var m = el('div', 'tabmenu modelmenu thinkmenu');
    thinkMenu = m;
    m.setAttribute('role', 'menu');
    m.setAttribute('aria-label', 'Thinking level for this chat');
    m.tabIndex = -1;
    var list = el('div', 'modelmenulist');
    list.appendChild(el('div', 'modelmenunote', 'loading\u2026'));
    var note = el('div', 'modelmenunote modelmenumsg');
    note.setAttribute('role', 'alert');
    note.hidden = true;
    var foot = el('div', 'modelmenunote modelmenufoot',
                  'This chat only \u2014 applies from the next model call, also mid-run');
    m.appendChild(list);
    m.appendChild(note);
    m.appendChild(foot);
    function alive() { return thinkMenu === m; }
    function say(t, bad) {
      note.textContent = t || '';
      note.hidden = !t;
      note.classList.toggle('bad', !!bad);
      if (bad && !m.contains(document.activeElement)) { m.focus(); }
    }
    // 404: the server has no thinking levels (older build) or the chat is gone
    function gone() {
      if (alive()) { closeThinkMenu(); }
      if (state.chat === id) { paintThink(undefined); }
      toast('thinking level: this server does not support it (update/restart it)', 'info');
    }
    function apply(level) {
      if (sending) { return; }
      sending = true;
      m.classList.add('sending');
      say('applying\u2026');
      post(url, { level: level }).then(thinkReply).then(function (d) {
        sending = false;
        m.classList.remove('sending');
        if (state.chat === id) { paintThink(d.level, d.effective, d['default']); }
        if (alive()) { closeThinkMenu(true); }
        if (state.chat === id) { refreshState(); }
      }).catch(function (e) {
        sending = false;
        m.classList.remove('sending');
        if (e && e.status === 404) { gone(); return; }
        if (alive()) { say(modelErrText(e), true); }
        else { toast('thinking level of chat ' + id + ' not changed: ' + modelErrText(e)); }
      });
    }
    function paint(d) {
      clear(list);
      THINK_LEVELS.forEach(function (lv) {
        var on = (d.level || 'auto') === lv[0];
        var txt = lv[1];
        if (lv[0] === 'auto' && on && d.effective) { txt += ' \u00B7 now ' + thinkLabel(d.effective); }
        var it = el('button', 'tabmenuit' + (on ? ' on' : ''), (on ? '\u2713 ' : '') + txt);
        it.setAttribute('role', 'menuitemradio');
        it.setAttribute('aria-checked', on ? 'true' : 'false');
        it.title = lv[0] === 'auto' ? 'let the model/server pick' : lv[0] === 'off' ? 'no thinking'
          : 'thinking effort: ' + lv[0];
        it.addEventListener('click', function () { apply(lv[0]); });
        list.appendChild(it);
      });
      if (d['default'] !== undefined) {
        foot.textContent = 'This chat only \u2014 applies from the next model call, also mid-run. Project default: ' +
          thinkLabel(d['default'] || 'auto') + ' (Settings)';
      }
      placeThinkMenu();
      var first = list.querySelector('.tabmenuit.on') || list.querySelector('.tabmenuit');
      if (first) { first.focus(); }
    }
    m.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' || e.key === 'Tab') {
        if (e.key === 'Escape') { e.stopPropagation(); e.preventDefault(); }
        closeThinkMenu(e.key === 'Escape');
        return;
      }
      if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') { return; }
      var its = Array.prototype.slice.call(list.querySelectorAll('.tabmenuit:not(:disabled)'));
      var at = its.indexOf(document.activeElement), n = its.length;
      if (!n) { return; }
      e.preventDefault();
      its[at < 0 ? 0 : (at + (e.key === 'ArrowDown' ? 1 : n - 1)) % n].focus();
    });
    document.body.appendChild(m);   // not in the chip bar: it clips overflow
    thinkChip.setAttribute('aria-expanded', 'true');
    placeThinkMenu();
    m.focus();
    fetch(API + url).then(thinkReply).then(function (d) {
      if (!alive()) { return; }
      if (state.chat === id) { paintThink(d.level, d.effective, d['default']); }
      paint(d);
    }).catch(function (e) {
      if (e && e.status === 404) { gone(); return; }
      if (!alive()) { return; }
      clear(list);
      say('cannot read the thinking level: ' + modelErrText(e), true);
    });
  }
  document.addEventListener('click', function (ev) {
    if (thinkMenu && !thinkMenu.contains(ev.target) && !thinkChip.contains(ev.target)) { closeThinkMenu(); }
  }, true);
  window.addEventListener('resize', placeThinkMenu);

  var chatPage = el('div', 'page chat');
  var boardPage = el('div', 'page board');
  var agentsPage = el('div', 'page agents');
  var memoryPage = el('div', 'page memory');
  var ragPage = el('div', 'page rag');
  var consolePage = el('div', 'page console');
  var settingsPage = el('div', 'page settings');

  var log = el('div', 'log');

  // ---- "new content below" pill: appears when the stream runs away upward ----
  var jumpBtn = el('button', 'jumpbtn', '↓ bottom');
  jumpBtn.title = 'Jump to the latest message';
  jumpBtn.style.display = 'none';
  jumpBtn.addEventListener('click', function () { scrollToBottom(true); });

  // ---- pinned live plan panel: the agent's todo checklist, always visible ----
  var planPanel = el('div', 'planpanel hidden');
  var planHead = el('button', 'planhead');
  var planChev = el('span', 'planchev', '▾');
  var planTitle = el('span', 'plantitle', 'plan');
  var planCount = el('span', 'plancount', '');
  var planSum = el('span', 'plansum', '');   // folded: one-line summary (plan.js)
  planHead.appendChild(planChev);
  planHead.appendChild(planTitle);
  planHead.appendChild(planSum);
  planHead.appendChild(planCount);
  var planBody = el('div', 'planbody');
  planPanel.appendChild(planHead);
  planPanel.appendChild(planBody);
  planHead.addEventListener('click', function () {
    state.planOpen = !state.planOpen;
    renderPlan();   // repaints chevron, collapsed class and the summary line
  });

  // ---- pinned live worker strip: parallel subagents, visible while you sit
  // on the Chat tab (without it a task fan-out looks like a frozen UI) ----
  var workerPanel = el('div', 'workerstrip hidden');
  var wsHead = el('button', 'wshead');
  var wsChev = el('span', 'wschev', '▾');
  var wsTitle = el('span', 'wstitle', '🤖 workers');
  var wsCount = el('span', 'wscount', '');
  wsHead.appendChild(wsChev);
  wsHead.appendChild(wsTitle);
  wsHead.appendChild(wsCount);
  var wsBody = el('div', 'wsbody');
  workerPanel.appendChild(wsHead);
  workerPanel.appendChild(wsBody);
  var wsOpen = true;
  // renderWorkers (strip.js) folds the strip when a run ends and unfolds it when
  // one starts, on that transition only. wsUserSet: the user toggled it during
  // this run, so their choice stands. wsWasAlive starts true: an idle chat with
  // finished workers loads folded.
  var wsUserSet = false, wsWasAlive = true;
  function setWsOpen(open) {
    wsOpen = !!open;
    workerPanel.classList.toggle('collapsed', !wsOpen);
    wsChev.textContent = wsOpen ? '▾' : '▸';
    wsHead.setAttribute('aria-expanded', wsOpen ? 'true' : 'false');
  }
  wsHead.setAttribute('aria-expanded', 'true');
  wsHead.addEventListener('click', function () {
    wsUserSet = true;
    setWsOpen(!wsOpen);
  });
  wsHead.title = 'parallel workers of this chat — click a row to jump to its card in the chat';

  // ---- background jobs strip: shell/task jobs the server runs detached.
  // A badge next to the status label counts them; clicking it toggles a
  // compact panel (same look as the worker strip) with each job's tail. ----
  var jobBadge = el('button', 'chip jobbadge', '');
  jobBadge.style.display = 'none';
  jobBadge.style.cursor = 'pointer';
  jobBadge.title = 'background jobs of this chat — click for the list';
  var jobPanel = el('div', 'workerstrip jobstrip hidden');
  var jobHead = el('button', 'wshead');
  var jobChev = el('span', 'wschev', '▾');
  var jobTitle = el('span', 'wstitle', '⧉ background jobs');
  var jobCount = el('span', 'wscount', '');
  jobHead.appendChild(jobChev);
  jobHead.appendChild(jobTitle);
  jobHead.appendChild(jobCount);
  var jobBody = el('div', 'wsbody');
  jobPanel.appendChild(jobHead);
  jobPanel.appendChild(jobBody);
  var jobOpen = false;
  function toggleJobs() {
    jobOpen = !jobOpen;
    jobPanel.classList.toggle('collapsed', !jobOpen);
    jobChev.textContent = jobOpen ? '▾' : '▸';
    renderJobs();
  }
  jobBadge.addEventListener('click', toggleJobs);
  jobHead.addEventListener('click', toggleJobs);
  hdrLeft.appendChild(jobBadge);

  var composer = el('div', 'composer');
  var chips = el('div', 'chips');
  var row = el('div', 'row');
  var ta = document.createElement('textarea');
  // the full hint wraps and clips in a narrow composer: short one below ~520px
  var TA_PH_FULL = 'Ask GodGPT2… (Enter to send, Shift+Enter newline, Tab completes /commands)';
  var TA_PH_SHORT = 'Ask GodGPT2…';
  ta.placeholder = TA_PH_FULL;
  ta.setAttribute('aria-label', 'Message GodGPT2 (Enter to send, Shift+Enter newline, Tab completes /commands)');
  function taPlaceholder() {
    var w = composer.clientWidth || window.innerWidth || 0;
    var p = w > 0 && w < 520 ? TA_PH_SHORT : TA_PH_FULL;
    if (ta.placeholder !== p) { ta.placeholder = p; }
  }
  if (window.ResizeObserver) { new ResizeObserver(taPlaceholder).observe(composer); }
  else { window.addEventListener('resize', taPlaceholder); }
  taPlaceholder();
  ta.rows = 2;
  // slash-command discoverability: Tab completes /cmd in the composer.
  // The list mirrors /help (serve.py); custom .godgpt/commands are not
  // known here, so a miss just leaves the text untouched.
  var SLASH_CMDS = ['plan', 'compact', 'undo', 'rewind', 'capture', 'clear',
    'context', 'model', 'yes', 'tools', 'allow', 'vision', 'init', 'note',
    'plugins', 'profile', 'trust', 'commands', 'memory', 'jobs', 'help'];
  ta.addEventListener('keydown', function (ev) {
    if (ev.key !== 'Tab' || ev.shiftKey) { return; }
    var m = /^\/([a-z]*)$/.exec(ta.value);
    if (!m) { return; }          // only complete a bare /word
    ev.preventDefault();
    var q = m[1];
    var hits = SLASH_CMDS.filter(function (c) { return c.indexOf(q) === 0; });
    if (!hits.length) { toast('no such command — /help lists them'); return; }
    if (hits.length === 1) {
      ta.value = '/' + hits[0] + ' ';
    } else {
      // longest common prefix, then show the candidates
      var p = hits[0];
      hits.forEach(function (c) {
        while (c.indexOf(p) !== 0) { p = p.slice(0, -1); }
      });
      ta.value = '/' + p;
      toast('Tab again: ' + hits.slice(0, 8).map(function (c) { return '/' + c; }).join('  '));
    }
  });
  var stopBtn = el('button', 'send stop', 'Stop');
  stopBtn.title = 'Interrupt the run: streams stop mid-token, workers included (Esc also works)';
  stopBtn.disabled = true;
  stopBtn.hidden = true;   // only while a run is live (setBusy)
  var unatt = el('input'); unatt.type = 'checkbox';
  // the autopilot choice survives panel reloads/server restarts (like Gears);
  // refreshState additionally adopts the server's truth after a resumed run
  try { unatt.checked = localStorage.getItem('godgpt.unatt') === '1'; } catch (e) { /* storage off */ }
  unatt.addEventListener('change', function () {
    try { localStorage.setItem('godgpt.unatt', unatt.checked ? '1' : '0'); } catch (e) { }
  });
  var unattLbl = el('label', 'unatt', 'unattended');
  unattLbl.title = 'Keep going while you are away: the agent answers its own questions and never waits for you';
  unattLbl.insertBefore(unatt, unattLbl.firstChild);
  var swarmChk = el('input'); swarmChk.type = 'checkbox';
  // same story as the autopilot box: the choice survives panel reloads, and
  // refreshState additionally adopts the server's truth after a resumed run
  try { swarmChk.checked = localStorage.getItem('godgpt.swarm') === '1'; } catch (e) { /* storage off */ }
  swarmChk.addEventListener('change', function () {
    try { localStorage.setItem('godgpt.swarm', swarmChk.checked ? '1' : '0'); } catch (e) { }
    // Persist on the server NOW, per chat. Without this the choice only
    // rode the next /api/run, so switching chats (or reloading) before
    // sending re-read the stale server truth and unchecked the box.
    post('/api/swarm', { session: state.chat, swarm: swarmChk.checked })
      .then(function (r) { if (!r.ok) { throw new Error(String(r.status)); } })
      .catch(function () { toast('could not save the swarm choice on the server', 'warn'); });
  });
  var swarmLbl = el('label', 'unatt swarmpill', '⚡ Swarm');
  swarmLbl.title = 'Persistent fan-out mode: the agent delegates to parallel workers by default — researchers, builders, testers — and reconciles their reports (the xQc move: swarm it hard)';
  // the box stays the state holder (id, persistence, /api/swarm POST, send.js
  // all read swarmChk.checked); it is visually hidden inside the pill, and the
  // active look is pure CSS on :checked, so refreshState's assignments light
  // the pill up too (see .swarmpill in style.css).
  swarmChk.id = 'swarm-toggle';
  swarmChk.setAttribute('aria-label', 'swarm');   // the pill's text is a span, keep the name
  swarmLbl.appendChild(swarmChk);
  var sendBtn = el('button', 'send', 'Send');
  sendBtn.disabled = true;
  // Steer: interrupt the run now and make this message the next thing it does
  var steerBtn = el('button', 'send steer', 'Steer');
  steerBtn.title = 'Interrupt the run right now and start your message next (Ctrl+Enter). ' +
    'An unattended run stays unattended.';
  steerBtn.hidden = true;
  steerBtn.disabled = true;
  row.appendChild(attachBtn);   // attach lives next to the message it attaches to
  row.appendChild(ta);
  row.appendChild(steerBtn);
  row.appendChild(sendBtn);
  row.appendChild(stopBtn);
  // queued messages: visible, and sendable/discardable instead of firing blindly
  var queueBar = el('div', 'queuebar');
  queueBar.hidden = true;
  var queueTxt = el('span', 'queuetxt', '');
  var queueNow = el('button', 'qbtn', 'Send now');
  var queueDrop = el('button', 'qbtn', 'Discard');
  var queueList = el('div', 'queuelist');
  var qhead = el('div', 'qhead');
  qhead.appendChild(queueTxt);
  qhead.appendChild(queueNow);
  qhead.appendChild(queueDrop);
  queueBar.appendChild(qhead);
  queueBar.appendChild(queueList);
  composer.appendChild(queueBar);
  composer.appendChild(chips);
  composer.appendChild(row);
  composer.appendChild(unattLbl);
  composer.appendChild(swarmLbl);

  chatPage.appendChild(planPanel);
  chatPage.appendChild(jobPanel);
  chatPage.appendChild(workerPanel);
  // ---- multi-chat tab bar: one chip per server chat + [+] new chat ----
  var chatBar = el('div', 'chatbar');
  chatPage.appendChild(chatBar);
  var logWrap = el('div', 'logwrap');
  logWrap.appendChild(log);
  logWrap.appendChild(jumpBtn);
  // the pill gets a strip of its own under the log while it shows: floating
  // over the log it covered the end of a row (a fold, a worker's 'N tool')
  function showJump(on) {
    jumpBtn.style.display = on ? '' : 'none';
    logWrap.classList.toggle('pillon', !!on);
  }
  chatPage.appendChild(logWrap);
  chatPage.appendChild(composer);

  // ---- console page skeleton: timestamped event feed + token figures ----
  var consHead = el('div', 'aghead');
  consHead.appendChild(el('span', 'agtitle', 'console'));
  var consStats = el('div', 'consstats');
  consHead.appendChild(consStats);
  consHead.appendChild(el('span', 'spacer'));
  var consClear = el('button', 'hbtn', 'clear');
  consHead.appendChild(consClear);
  var consBody = el('div', 'consbody');
  consolePage.appendChild(consHead);
  consolePage.appendChild(consBody);
  consClear.addEventListener('click', function () { clear(consBody); });

  // ---- settings page skeleton (filled from GET /api/config) ----
  var setHead = el('div', 'aghead');
  setHead.appendChild(el('span', 'agtitle', 'settings'));
  setHead.appendChild(el('span', 'aghint', 'Save & apply works on the running server right away'));
  setHead.appendChild(el('span', 'spacer'));
  var setFile = el('span', 'aghint', '');
  setHead.appendChild(setFile);
  // extension version + update button. VS Code only: the extension host owns
  // the updater (src/updater.ts) and answers with 'updateStatus' messages.
  if (vscodeApi) {
    var extVer = document.body.getAttribute('data-extver') || '';
    var updBox = el('span', 'updbox');
    var updLab = el('span', 'aghint updlab', 'extension ' + (extVer || '?'));
    var updBtn = el('button', 'hbtn updbtn', '\u21bb Check for updates');
    updBtn.type = 'button';
    updBtn._act = 'check';
    updBtn.addEventListener('click', function () {
      if (updBtn._act === 'reload') { vscodeApi.postMessage({ type: 'reloadWindow' }); return; }
      updBtn.disabled = true;
      vscodeApi.postMessage({ type: 'checkForUpdates', install: updBtn._act === 'install' });
    });
    updBox.appendChild(updLab);
    updBox.appendChild(updBtn);
    setHead.appendChild(updBox);
    window.addEventListener('message', function (ev) {
      var m = ev.data || {};
      if (m.type !== 'updateStatus') { return; }
      var v = 'extension ' + (m.current || extVer || '?');
      updBtn.disabled = m.state === 'checking';
      updBtn.classList.toggle('updnew', m.state === 'available' || m.state === 'installed');
      updBtn.title = String(m.message || '');
      updLab.title = String(m.message || '');
      if (m.state === 'available') {
        updLab.textContent = v + ' \u00b7 ' + m.latest + ' available';
        updBtn.textContent = '\u2913 Update to ' + m.latest;
        updBtn._act = 'install';
      } else if (m.state === 'installed') {
        updLab.textContent = v + ' \u00b7 ' + m.latest + ' installed';
        updBtn.textContent = '\u21bb Reload to use ' + m.latest;
        updBtn._act = 'reload';
      } else {
        updLab.textContent = v + (m.state === 'checking' ? ' \u00b7 checking\u2026' :
          m.state === 'current' ? ' \u00b7 up to date' :
          m.state === 'error' ? ' \u00b7 check failed' : '');
        updBtn.textContent = '\u21bb Check for updates';
        updBtn._act = 'check';
      }
    });
    vscodeApi.postMessage({ type: 'updateHello' });   // the state a check already found
  }
  var setForm = el('div', 'setform');
  var setMsg = el('span', 'setmsg', '');
  var saveBtn = el('button', 'send', 'Save & apply');
  settingsPage.appendChild(setHead);
  // save-target switch (settings.js shows it only when the server reports
  // config_sources): project file vs user file, with a one-line path hint
  var setScope = el('div', 'setscope');
  setScope.style.display = 'none';
  setScope.appendChild(el('span', 'setscopelab', 'Save to:'));
  var setScopeP = el('button', 'scopesw', 'This project');
  var setScopeU = el('button', 'scopesw', 'All projects');
  setScopeP.type = setScopeU.type = 'button';
  var setScopeGrp = el('div', 'scopeswgrp');
  setScopeGrp.setAttribute('role', 'radiogroup');
  setScopeGrp.setAttribute('aria-label', 'which settings file Save writes');
  setScopeGrp.appendChild(setScopeP);
  setScopeGrp.appendChild(setScopeU);
  setScope.appendChild(setScopeGrp);
  var setScopeHint = el('div', 'setscopehint', '');
  setScope.appendChild(setScopeHint);
  settingsPage.appendChild(setScope);
  settingsPage.appendChild(setForm);

  function setRow(labelText, inputOrWrap, hint) {
    var r = el('div', 'setrow');
    var l = el('label', 'setlab', labelText);
    if (hint) { l.title = hint; }
    r.appendChild(l);
    var bx = el('div', 'setbox');
    bx.appendChild(inputOrWrap);
    if (hint) { bx.appendChild(el('div', 'sethint', hint)); }
    r.appendChild(bx);
    setForm.appendChild(r);
    return inputOrWrap;
  }
  function mkSel(opts) {
    var s = el('select', 'setin');
    opts.forEach(function (o) {
      var op = el('option', undefined, o[1]);
      op.value = o[0];
      s.appendChild(op);
    });
    return s;
  }
  function mkNum() {
    var i = el('input', 'setin');
    i.type = 'number';
    return i;
  }
  var fProvider = setRow('provider', mkSel([['ollama', 'ollama'],
    ['openai', 'openai (vLLM, …)'], ['claude-cli', 'claude-cli'],
    ['free', 'free (auto-switch across free providers)']]),
    'where the models come from \u2014 free: a router over the free hosted providers of the Free pool (no server URL, no single key; model auto or a preset id)');
  var fBaseIn = el('input', 'setin');
  fBaseIn.placeholder = 'http://127.0.0.1:11434  or  http://host:8080';
  var fBase = setRow('server URL', fBaseIn,
    'openai: a bare root (http://host:8080) gets /v1 added; a URL with a path (\u2026/openai/v1, \u2026/v1beta/openai) is used as is');
  var modelIn = el('input', 'setin');
  modelIn.placeholder = 'empty = auto (server default)';
  var modelList = document.createElement('datalist');
  modelList.id = 'model-list';
  modelIn.setAttribute('list', 'model-list');
  var modelWrap = el('div', 'setwrap');
  var listBtn = el('button', 'hbtn', 'list models');
  modelWrap.appendChild(modelIn);
  modelWrap.appendChild(listBtn);
  modelWrap.appendChild(modelList);
  setRow('model', modelWrap, 'type it, or pull the list from the server');
  var fTool = setRow('tool mode', mkSel([['auto', 'auto'],
    ['native', 'native (function calling)'], ['prompt', 'prompt (text blocks)']]),
    'auto = native, with automatic downgrade if the server rejects tool schemas');
  var visionIn = el('input', 'setcheck');
  visionIn.type = 'checkbox';
  setRow('vision', visionIn, 'off: images arrive as stubs instead of being sent to the model');
  var fThink = setRow('thinking level', mkSel([['auto', 'auto (the model decides)'], ['off', 'off'],
    ['low', 'low'], ['medium', 'mid'], ['high', 'high'], ['max', 'max']]),
    'project default for reasoning models; each chat can override it from the \uD83D\uDCAD chip in the header');
  fThink.setAttribute('aria-label', 'Thinking level, project default');
  var keyIn = el('input', 'setin');
  keyIn.type = 'password';
  keyIn.placeholder = 'not set';
  keyIn.autocomplete = 'off';
  setRow('api key', keyIn, 'only sent when you change it — blank keeps the one on the server');
  var fSafety = setRow('safety', mkSel([['ask', 'ask — approval for writes & commands'],
    ['auto', 'auto — edits run, commands run too'], ['yolo', 'yolo — nothing ever asks']]),
    'approval policy only: content is never filtered — this is the safety');
  // text + decimal keypad, not type=number: a comma locale rendered 0.2 as
  // '0,2' (and typed commas parse to NaN) — settings.js reads ',' as '.'
  var tempIn = el('input', 'setin');
  tempIn.type = 'text';
  tempIn.inputMode = 'decimal';
  tempIn.placeholder = '0.2';
  tempIn.addEventListener('change', function () { tempIn.value = tempIn.value.trim().replace(',', '.'); });
  setRow('temperature', tempIn, '0.2 suits tool-calling models');
  var ctxIn = mkNum();
  ctxIn.step = '1024'; ctxIn.min = '1024';
  setRow('context window', ctxIn, 'num_ctx: tokens the conversation may hold; history compacts below it');
  var maxTokIn = mkNum();
  maxTokIn.min = '0';
  setRow('max output tokens', maxTokIn, '0 = the server decides');
  var stepsIn = mkNum();
  stepsIn.min = '1'; stepsIn.step = '1';
  setRow('max steps', stepsIn, 'main agent: tool-call steps per message before it must write a handoff (default 50). Applies live from the next run — raise it for long unattended jobs');
  var wstepsIn = mkNum();
  wstepsIn.min = '1'; wstepsIn.step = '1';
  setRow('worker max steps', wstepsIn, 'per subagent task (default 15) — workers that hit it get retried on the orchestrator model if one is set');
  var mwIn = mkNum();
  mwIn.min = '1'; mwIn.max = '32'; mwIn.step = '1';
  setRow('max workers', mwIn, 'parallel task workers per fan-out (default 4)');
  var mddIn = mkNum();
  mddIn.min = '1'; mddIn.max = '4'; mddIn.step = '1';
  setRow('delegate depth', mddIn, 'org levels: 1 = flat (default), 2 = manager workers may staff their own team');
  var mtwIn = mkNum();
  mtwIn.min = '0'; mtwIn.step = '1';
  setRow('max total workers', mtwIn, 'live workers tree-wide at once (0 = unlimited) — caps a deep org from exploding into runaway model calls');
  var resumeIn = el('input', 'setcheck');
  resumeIn.type = 'checkbox';
  setRow('keep conversation across restarts', resumeIn, 'a restarted server reloads the full history from .godgpt/session.jsonl and continues where it stopped');
  var toIn = mkNum();
  toIn.min = '5'; toIn.max = '3600';
  setRow('request timeout (s)', toIn, 'seconds without a single token before the call is retried and then failed — raise it for big models loading from disk');
  var kaIn = el('input', 'setin');
  kaIn.placeholder = '5m';
  setRow('keep_alive', kaIn, 'ollama only: how long a loaded model stays in VRAM (0 = free it right away)');
  var ccIn = el('input', 'setin');
  ccIn.placeholder = 'claude';
  setRow('claude command', ccIn, 'claude-cli provider only: the Claude Code CLI to run through');
  var clEnIn = el('input', 'setcheck');
  clEnIn.type = 'checkbox';
  setRow('claude-cli enabled', clEnIn, 'off: the Claude Code CLI is never launched — choosing provider claude-cli is refused instead of starting it and consuming your subscription quota');
  // MCP servers are edited as raw JSON: the shape is free-form (per-server dicts),
  // so a textarea beats one widget per field. Parsed on save; a parse error aborts
  // the whole save rather than silently dropping the field.
  var mcpIn = document.createElement('textarea');
  mcpIn.className = 'mcpjson';
  mcpIn.rows = 6;
  mcpIn.spellcheck = false;
  mcpIn.placeholder = '{}';
  setRow('MCP servers', mcpIn, 'JSON: {"name": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "C:\\\\path"], "enabled": true}} — external tool servers; disabled entries are never started');
  // Live status of those servers (GET /api/mcp + SSE 'mcp'), right under the
  // JSON it describes: one row per server with a dot, tool count, call/failure
  // counters, the last error, its stderr tail and a Restart button. settings.js
  // fills it (it owns the Settings tab); this file only reserves the slot so
  // the panel sits next to the textarea instead of at the end of the form.
  var mcpPanel = el('div', 'mcpservers');
  mcpPanel.id = 'mcp-panel';
  mcpPanel.setAttribute('role', 'status');
  setRow('MCP status', mcpPanel, 'running external tool servers of this project — restart one here after you fix its config');
  var orchIn = el('input', 'setin');
  orchIn.placeholder = 'e.g. a stronger model id or profile name (blank = off)';
  setRow('orchestrator model', orchIn, 'workers that hit their step limit or crash are retried once on this stronger model — the core of the auto-escalation');
  // role models + fallback chain: prefilled from /api/config's roles / fallback_models;
  // fields not edited here (vision, tool_mode) stay in the role dict as they are
  var cfgRoles = {};
  // the server of one role: provider, URL, key and context window. All blank =
  // the main ones, except that a non-Claude model never runs on claude-cli
  function roleServer(name, role) {
    var box = el('div', 'setwrap rolesrv');
    var r = { prov: mkSel([['', 'auto'], ['ollama', 'ollama'], ['openai', 'openai (vLLM, …)'],
                           ['claude-cli', 'claude-cli'], ['free', 'free']]),
              url: el('input', 'setin'), key: el('input', 'setin'), ctx: mkNum() };
    r.prov.title = 'auto = as the main model; when that is claude-cli, a non-Claude model goes to the server URL';
    r.url.placeholder = 'server URL (blank = main)';
    r.key.type = 'password';
    r.key.autocomplete = 'off';
    r.ctx.min = '1024';
    r.ctx.placeholder = 'context (blank = main)';
    r.ctx.title = 'context window of this model, in tokens: its history compacts below it';
    [['provider', r.prov], ['server URL', r.url], ['api key', r.key], ['context window', r.ctx]]
      .forEach(function (p) {
        p[1].setAttribute('aria-label', name + ' ' + p[0]);
        box.appendChild(p[1]);
      });
    setRow(name + ' server & context', box,
      'provider, server URL, api key and context window of roles.' + role + ' — blank = the same as the main model');
    return r;
  }
  var workerIn = el('input', 'setin');
  workerIn.placeholder = 'empty = auto (server default)';
  workerIn.setAttribute('list', 'model-list');
  setRow('worker model', workerIn, 'model for task subagents (roles.worker) — blank = the main model');
  var workerSrv = roleServer('worker', 'worker');
  var summIn = el('input', 'setin');
  summIn.placeholder = 'empty = auto (server default)';
  summIn.setAttribute('list', 'model-list');
  setRow('summarizer model', summIn, 'model for compaction/summaries (roles.summarizer) — a small fast model is usually enough');
  var summSrv = roleServer('summarizer', 'summarizer');
  var fbIn = el('input', 'setin');
  fbIn.placeholder = 'model-a, model-b (blank = none)';
  fbIn.setAttribute('list', 'model-list');
  setRow('model priority (fallbacks)', fbIn, 'tried in order when the main model fails or is unreachable — comma-separated model ids');
  var siIn = el('input', 'setcheck');
  siIn.type = 'checkbox';
  setRow('auto-improve', siIn, 'after a troubled run a background agent distils lessons into project memory (.godgpt/memory.json); the top memories are injected into every prompt');
  var prIn = el('input', 'setcheck');
  prIn.type = 'checkbox';
  setRow('parallel reads', prIn, 'independent read-only tool calls run concurrently — faster exploration, same order in the transcript');
  var arIn = el('input', 'setcheck');
  arIn.type = 'checkbox';
  setRow('auto-RAG', arIn, 'no RAG sources configured yet → automatically index docs/ and README-like files in the background, so knowledge retrieval works from the first run (remove those sources in the RAG tab to opt out per project)');
  var persistIn = el('input', 'setcheck');
  persistIn.type = 'checkbox';
  persistIn.checked = true;
  setRow('write to config file', persistIn, 'merge the change into the godgpt.json this server loaded (off = live until restart only)');
  var setAct = el('div', 'setrow');
  setAct.appendChild(el('span', 'setlab', ''));
  var setActBox = el('div', 'setbox setactbox');
  setActBox.appendChild(saveBtn);
  setActBox.appendChild(setMsg);
  setAct.appendChild(setActBox);
  setForm.appendChild(setAct);

  // the tab strip lives INSIDE the header bar (middle zone) — one bar total
  hdrMid.appendChild(tabs);
  hdrMid.insertBefore(tabMore, tabs.nextSibling);   // '⋯' right after the strip
  app.appendChild(hdr);
  app.appendChild(chatPage);
  app.appendChild(boardPage);
  app.appendChild(agentsPage);
  app.appendChild(memoryPage);
  app.appendChild(ragPage);
  app.appendChild(consolePage);
  app.appendChild(settingsPage);
  app.appendChild(fileInputEl());
  function fileInputEl() {
    var f = el('input', 'hiddenfile');
    f.type = 'file'; f.accept = 'image/*,video/*'; f.multiple = true; f.style.display = 'none';
    fileInput = f; return f;
  }
  var fileInput;

  function showTab(t) {
    // a hidden log measures 0 high and its scrollTop resets: 'follow the
    // stream' stays what it was when the user left (refreshStick and the
    // scroll handler leave it alone while chat is hidden). Not re-measured
    // here: a row whose scroll is still pending would read as 'scrolled up'.
    var fromChat = state.tab === 'chat';
    // reading higher up: remember the rows on screen, to come back to them
    if (fromChat && t !== 'chat') { chatPos = stick ? null : { top: log.scrollTop, marks: logMarks() }; }
    state.tab = t;
    chatPage.classList.toggle('on', t === 'chat');
    boardPage.classList.toggle('on', t === 'board');
    agentsPage.classList.toggle('on', t === 'agents');
    memoryPage.classList.toggle('on', t === 'memory');
    ragPage.classList.toggle('on', t === 'rag');
    consolePage.classList.toggle('on', t === 'console');
    settingsPage.classList.toggle('on', t === 'settings');
    Object.keys(tabBtns).forEach(function (k) {
      tabBtns[k].classList.toggle('on', k === t);
      tabBtns[k].setAttribute('aria-selected', k === t ? 'true' : 'false');
      tabBtns[k].tabIndex = k === t ? 0 : -1;
    });
    tabIntoView(t);
    if (t === 'board') { fetchBoard(); boardGraphRefresh(); }
    if (t === 'agents') {
      fetchAgents();
      // a transcript drawer left open while on another tab: reopen it so the
      // live-poll timer re-arms (load() self-stops it while the tab is hidden)
      if (state.openAgent !== null) { openTranscript(state.openAgent, undefined, true); }
    }
    if (t === 'memory') { memFetch(); }
    if (t === 'rag') { ragFetch(); }
    if (t === 'settings') { settingsFetch(); }
    if (t === 'chat' && !fromChat) {
      if (stick) { scrollToBottom(true); }
      else if (chatPos) {
        log.scrollTop = chatPos.top;
        holdMarks(chatPos.marks);   // rows above may have grown meanwhile
        lastTop = log.scrollTop;
      }
      chatPos = null;
    }
  }

  // ---------- console feed + token figures ----------
  function cons(text, cls) {
    var t = new Date();
    function p2(n) { return ('0' + n).slice(-2); }
    var stamp = p2(t.getHours()) + ':' + p2(t.getMinutes()) + ':' + p2(t.getSeconds());
    var rowEl = el('div', 'consrow ' + (cls || ''));
    rowEl.appendChild(el('span', 'constamp', stamp));
    rowEl.appendChild(el('span', undefined, String(text)));
    consBody.appendChild(rowEl);
    while (consBody.childNodes.length > 600) { consBody.removeChild(consBody.firstChild); }
    if (state.tab === 'console') { follow(consBody); }
  }

  // The chip shows how full the context is — the number that decides when
  // history compacts. Summed prompt tokens re-count the whole history on every
  // model call (tens of millions after a long job), so they live in the tooltip.
  var tokState = { ctx: 0, num: 0, total: null };
  function paintCtx() {
    var c = tokState.ctx, n = tokState.num;
    clear(tokChip);
    tokChip.appendChild(document.createTextNode(
      'ctx ' + (c ? fmtTok(c) : '—') + (n ? ' / ' + fmtTok(n) : '')));
    var pct = n ? Math.min(100, Math.round(100 * c / n)) : 0;
    tokFill.style.width = pct + '%';
    tokChip.appendChild(tokFill);
    tokChip.classList.toggle('warn', pct >= 70 && pct < 90);
    tokChip.classList.toggle('hot', pct >= 90);
    var t = tokState.total;
    tokChip.title = 'context: ' + (c ? c.toLocaleString() : '?') + ' of ' +
      (n ? n.toLocaleString() : '?') + ' tokens' + (n ? ' (' + pct + '%) — history compacts as it fills' : '') +
      (t ? '\nsession: ' + t.runs + ' runs · ' + t.reqs + ' model calls · ' +
        fmtTok(t.in) + ' prompt tokens processed (every call re-sends the history) · ' +
        fmtTok(t.out) + ' generated · ' + t.tools + ' tool calls (' + t.fails + ' failed)' : '') +
      '\nclick for the Console';
  }
  function setCtx(used, num) {
    if (typeof used === 'number') { tokState.ctx = used; }
    if (num) { tokState.num = num; }
    paintCtx();
  }
  function paintStats(st) {
    if (!st || !st.total) { return; }
    var total = st.total;
    tokState.total = total;
    tokChip.classList.remove('dim');
    setCtx(typeof total.ctx === 'number' ? total.ctx : undefined, total.num_ctx);
    clear(consStats);
    consStats.appendChild(el('span', undefined,
      'session: ' + total.runs + ' runs · ' + total.reqs + ' model calls · ' +
      fmtTok(total.in) + ' tok processed · ' + fmtTok(total.out) + ' tok generated · ' +
      total.tools + ' tools (' + total.fails + ' failed)' +
      (total.num_ctx ? ' · context ' + fmtTok(total.ctx) + ' / ' + fmtTok(total.num_ctx) : '')));
    if (st.last && st.last.run) {
      var r = st.last.run;
      consStats.appendChild(el('span', 'dim',
        '  ·  last run: ' + r.reqs + ' calls · ' + fmtTok(r.in) + ' in · ' + fmtTok(r.out) +
        ' out · ' + r.tools + ' tools · ' + r.secs + ' s'));
    }
  }

  // ---------- stop ----------
  // The server aborts the in-flight model call and kills a running command,
  // so a stop normally lands in well under a second. The button shows
  // "Stopping…" until the run's done event; if that never comes, say so
  // plainly instead of leaving the user clicking a dead button.
  var stopTimer = 0;
  function stopUi(on) {
    stopBtn.textContent = on ? 'Stopping…' : 'Stop';
    stopBtn.classList.toggle('stopping', on);
    if (stopTimer) { clearTimeout(stopTimer); stopTimer = 0; }
  }
  function requestStop() {
    if (!state.busy) { refreshState(); return; }  // looks idle — resync instead
    // Stop means stop: queued messages wait for an explicit Send now, they
    // must not start a new run the moment this one ends.
    state.steering = false;
    if (state.queue.length) { state.queueHeld = true; renderQueue(); }
    stopBtn.disabled = true;
    stopUi(true);
    post('/api/stop', { session: state.chat }).then(function (r) {
      if (!r.ok) { throw new Error('HTTP ' + r.status); }
      return r.json().catch(function () { return {}; });
    }).then(function (d) {
      cons('stop requested', 'warn');
      if (d && d.idle) { stopUi(false); setBusy(false); return; }  // already over
      stopTimer = setTimeout(function () {
        stopTimer = 0;
        if (!state.busy) { return; }
        line('the run has not stopped after 15 s — something is blocking the interrupt. ' +
          'Click Stop again, or run "GodGPT2: Restart server" from the command palette.', 'err');
        stopUi(false);
        stopBtn.disabled = false;
      }, 15000);
    }).catch(function (e) {
      toast('stop failed: ' + (e && e.message ? e.message : 'cannot reach the server'));
      stopUi(false);
      stopBtn.disabled = false;
    });
  }
  stopBtn.addEventListener('click', requestStop);
  ta.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && state.busy && !e.defaultPrevented) { e.preventDefault(); requestStop(); }
  });

  // ---------- log helpers ----------
  // nearBottom() used to read scrollHeight on every streamed token (forced
  // reflow per delta). Now the stick flag is recomputed at most once per
  // animation frame; appendDelta just appends text and lets rAF scroll.
  var stick = true;
  var stickAt = 0;
  // ---- unseen-activity badge on the jump pill: scrolled-up users keep the
  // stickiness of the important things — the pill counts what they missed and
  // escalates when something needs them (approval card, error line, ...) ----
  var baseTitle = '';
  try { baseTitle = document.title; } catch (e) { baseTitle = 'GodGPT2'; }
  function isCriticalNode(node) {
    if (!node || !node.classList) { return false; }
    var c = node.classList;
    if (c.contains('approval') || c.contains('askcard') || c.contains('waitingline')) { return true; }
    if (c.contains('line') && c.contains('err')) { return true; }
    if (c.contains('toolrow') && c.contains('bad')) { return true; }
    try { return !!node.querySelector('.line.err, .toolrow.bad, .approval, .askcard, .waitingline'); }
    catch (e) { return false; }
  }
  function updateJumpBadge() {
    var u = state.unseen;
    jumpBtn.textContent = u.critical > 0 ? '\u2193 ' + u.critical + ' needs you'
      : u.rows > 0 ? '\u2193 ' + u.rows + ' new' : '\u2193 bottom';
    jumpBtn.classList.toggle('crit', u.critical > 0);
    // hidden tab: pull attention with the title too (webviews may block it)
    try {
      document.title = (u.critical > 0 && document.hidden)
        ? '(' + u.critical + ') GodGPT2 needs you' : baseTitle;
    } catch (e) { /* title writes can be blocked; the pill still counts */ }
  }
  document.addEventListener('visibilitychange', updateJumpBadge);
  function resetUnseen() {
    if (state.unseen.rows || state.unseen.critical) {
      state.unseen.rows = 0; state.unseen.critical = 0;
      updateJumpBadge();
    }
  }
  function nearBottom() {
    return log.scrollHeight - log.scrollTop - log.clientHeight < 80;
  }
  // Following the stream ends only when the user scrolls UP. Content that
  // grows in place (a worker group, a long tool result) moves the bottom away
  // without any scroll: measured, that read as 'scrolled up' and the next
  // approval card landed out of view.
  // held: the reader let go of the bottom on purpose (scrolled up, opened a
  // card). The 80px tolerance does not apply then: following resumes only when
  // they scroll down to the very end, press the jump pill or send a message.
  var held = false;
  var LOG_END = 8;   // px from the end that still count as 'at the end'
  function logGap() { return log.scrollHeight - log.scrollTop - log.clientHeight; }
  function releaseStick() {
    held = true;
    stick = false;
    stickAt = Date.now();
  }
  // after a layout change the user asked for: at the very end = keep following
  function settleStick() {
    if (logGap() > LOG_END) { releaseStick(); return; }
    held = false;
    stick = true;
    showJump(false);
    resetUnseen();
  }
  function refreshStick() {
    if (state.tab !== 'chat' || stick) { return stick; }   // hidden: as on leaving
    if (held) { return false; }
    var now = Date.now();
    if (now - stickAt > 120) { stickAt = now; stick = nearBottom(); }
    return stick;
  }
  var lastTop = 0;
  var barDrag = false;   // the log's own scrollbar is being dragged
  log.addEventListener('scroll', function () {
    if (state.tab !== 'chat') { return; }   // the reset of a hidden log, not the user
    var up = log.scrollTop < lastTop - 2, down = log.scrollTop > lastTop;
    lastTop = log.scrollTop;
    stickAt = Date.now();
    if (up && barDrag) { held = true; }
    if (held) {
      stick = down && logGap() <= LOG_END;
      if (stick) { held = false; }
    } else { stick = up ? nearBottom() : (stick || nearBottom()); }
    if (stick) {
      showJump(false);
      resetUnseen();   // back at the bottom (or re-affirmed it): they saw it all
    }
  }, { passive: true });
  // The gestures that let go. A shrinking scrollTop alone is no proof: removed
  // rows clamp it too.
  // a box inside the log that takes this scroll itself (dir < 0 = up)
  function innerScrolls(n, dir) {
    for (; n && n !== log && n.nodeType === 1; n = n.parentNode) {
      var max = n.scrollHeight - n.clientHeight;
      if (max > 1 && (dir < 0 ? n.scrollTop > 0 : n.scrollTop < max - 1)) {
        var o = getComputedStyle(n).overflowY;
        if (o === 'auto' || o === 'scroll') { return true; }
      }
    }
    return false;
  }
  function logScrolls() { return log.scrollHeight - log.clientHeight > 1; }
  log.addEventListener('wheel', function (e) {
    if (e.ctrlKey || !e.deltaY || !logScrolls() || innerScrolls(e.target, e.deltaY)) { return; }
    if (e.deltaY < 0) { releaseStick(); }
    // already at the end: no scroll event will come to resume following
    else if (held && logGap() <= LOG_END) { settleStick(); }
  }, { passive: true });
  var touchY = 0;
  log.addEventListener('touchstart', function (e) {
    if (e.touches.length) { touchY = e.touches[0].clientY; }
  }, { passive: true });
  log.addEventListener('touchmove', function (e) {
    if (!e.touches.length) { return; }
    var dy = e.touches[0].clientY - touchY;
    if (Math.abs(dy) < 4) { return; }
    touchY = e.touches[0].clientY;
    if (dy > 0 && logScrolls() && !innerScrolls(e.target, -1)) { releaseStick(); }
  }, { passive: true });
  log.addEventListener('mousedown', function (e) {
    barDrag = e.target === log && e.offsetX >= log.clientWidth;
  });
  window.addEventListener('mouseup', function () { barDrag = false; });
  window.addEventListener('mousemove', function (e) { if (barDrag && !e.buttons) { barDrag = false; } }, { passive: true });
  var SCROLL_UP_KEYS = { PageUp: 1, Home: 1, ArrowUp: 1 };
  document.addEventListener('keydown', function (e) {
    if (!SCROLL_UP_KEYS[e.key] || e.defaultPrevented || e.altKey || state.tab !== 'chat' || !logScrolls()) { return; }
    var ae = document.activeElement;
    if (ae && ae !== document.body && !log.contains(ae)) { return; }
    if (ae && /^(TEXTAREA|INPUT|SELECT)$/.test(ae.tagName)) { return; }
    releaseStick();
    // the key moved nothing here (another box took it): keep following
    setTimeout(function () { if (held && logGap() <= LOG_END) { settleStick(); } }, 250);
  });
  // a native <details> opened at the bottom (result, diff, thinking): stay on it
  log.addEventListener('click', function (e) {
    if (!e.target.closest || !e.target.closest('summary')) { return; }
    releaseStick();
    setTimeout(settleStick, 0);   // it toggles after this event
  }, true);

  // ---- keeping the reader's place while something changes size ----
  function moveLog(d) {
    if (Math.abs(d) >= 1) { log.scrollTop += d; }
    lastTop = log.scrollTop;   // ours, not a scroll of the user's
  }
  // run fn; node stays at the same height on screen. Measured, so it holds
  // whether or not the browser's scroll anchoring already moved the log.
  function keepPlace(node, fn) {
    var y = node.getBoundingClientRect().top;
    fn();
    if (node.isConnected && node.getClientRects().length) { moveLog(node.getBoundingClientRect().top - y); }
  }
  // the same for a toggle the user clicked: it also lets go of the bottom,
  // unless the view still ends there
  function keepAnchor(node, fn) {
    if (state.tab !== 'chat') { fn(); return; }
    keepPlace(node, fn);
    settleStick();
  }
  // the rows on screen with their offset in the log, whole ones first
  function logMarks() {
    var box = log.getBoundingClientRect(), full = [], part = [];
    for (var i = 0; i < log.children.length && full.length < 20; i++) {
      var n = log.children[i], r = n.getBoundingClientRect();
      if (!r.height || r.bottom <= box.top) { continue; }
      if (r.top >= box.bottom) { break; }
      (r.top >= box.top - 1 ? full : part).push({ n: n, y: r.top - box.top });
    }
    return full.concat(part);
  }
  // put the first of them that is still shown back where it was
  function holdMarks(marks) {
    for (var i = 0; i < marks.length; i++) {
      var n = marks[i].n;
      if (n.parentNode !== log || !n.getClientRects().length) { continue; }
      moveLog(n.getBoundingClientRect().top - log.getBoundingClientRect().top - marks[i].y);
      return;
    }
  }
  // a toggle that changes many rows at once (Gears, Ctrl+O)
  function keepView(fn) {
    if (state.tab !== 'chat') { fn(); return; }
    var marks = logMarks();
    fn();
    holdMarks(marks);
    settleStick();
  }
  var chatPos = null;   // {top, marks} while another tab is open (showTab)
  // The plan, jobs, worker strip and chat bar sit above the log: opening or
  // folding one moves the log's top edge. Move the content back by as much.
  var logTop = null;
  if (window.ResizeObserver) {
    new ResizeObserver(function () {
      if (state.tab !== 'chat' || !log.clientHeight) { logTop = null; return; }
      var y = log.getBoundingClientRect().top, d = logTop === null ? 0 : y - logTop;
      logTop = y;
      if (stick) { log.scrollTop = log.scrollHeight; lastTop = log.scrollTop; }
      else { moveLog(d); }
    }).observe(log);
  }
  // a render error must be seen: never swallowed by an 'offline' handler
  function renderFail(where, e) {
    if (window.console) { console.error(where + ' render failed:', e); }
    cons(where + ' render failed: ' + (e && e.message ? e.message : e), 'bad');
  }

  var rafPending = 0;
  function scrollToBottom(force) {
    if (force) {
      held = false;
      stick = true;
      stickAt = Date.now();
      log.scrollTop = log.scrollHeight;
      showJump(false);
      resetUnseen();
      return;
    }
    // workers' history being rebuilt: loadHistory scrolls once at its end, no
    // layout read per replayed event (see keepCard in chat.js)
    if (agReplaySlot) { return; }
    if (refreshStick()) {
      // one layout read per frame, however many rows land in it: reading
      // scrollHeight after every push forced a full layout of the log each time
      if (!scrollRaf) {
        scrollRaf = requestAnimationFrame(function () {
          scrollRaf = 0;
          if (stick) { log.scrollTop = log.scrollHeight; }
        });
      }
      resetUnseen();
    } else if (!rafPending) {
      showJump(true);
    }
  }
  var scrollRaf = 0;
  function push(node) {
    var wasStuck = refreshStick();
    // the waiting line keeps its place under the last tool row as rows arrive
    var reanchor = waitLine && waitLine.parentNode === log;
    if (reanchor) { log.removeChild(waitLine); }
    log.appendChild(node);
    if (reanchor) { anchorWaitLine(); }
    hideEmpty();
    if (wasStuck) { pruneLog(); }
    if (!wasStuck) { noteUnseen(isCriticalNode(node)); }
    scrollToBottom(wasStuck);
  }
  // something arrived while the user is reading higher up: count it on the
  // pill. Also for rows that land inside a worker card or a read group
  // (chat.js); replayed history is not news.
  function noteUnseen(critical) {
    if (agReplaySlot || refreshStick()) { return; }
    state.unseen.rows++;
    if (critical) { state.unseen.critical++; }
    updateJumpBadge();
  }
  // ---- bounded transcript ----
  // A long unattended run streams thousands of rows. Kept in the DOM, every
  // layout walked all of them and the panel froze the whole VS Code window
  // (1.1 GB, a pegged core). Past LOG_CAP rows the oldest leave the DOM for a
  // stash; a marker on top brings them back on demand. Pruning runs only while
  // the view follows the stream: removing rows above a user reading higher up
  // would move what they are reading.
  var LOG_CAP = 400, LOG_KEEP = 300, LOG_STASH_CAP = 1500, LOG_SHOW_STEP = 100;
  var logStash = [];     // detached rows, oldest first
  var logDropped = 0;    // rows past the stash cap: gone from this view
  var logMarker = null;
  // rows something still writes into or waits on stay in the DOM
  function logPinned(n) {
    if (n === logMarker || n === emptyEl || n === waitLine) { return true; }
    if (state.assistant && state.assistant.root === n) { return true; }
    if (state.readGroup && state.readGroup.wrap === n) { return true; }
    var c = n.classList;
    if (!c) { return false; }
    if (c.contains('aggroup') && !c.contains('final')) { return true; }
    if (c.contains('approval') && !c.contains('resolved')) { return true; }
    try { return !!n.querySelector('.approval:not(.resolved)'); } catch (e) { return false; }
  }
  // force: the replay's own final pass. Otherwise a replay still inserting its
  // chunks (replayGen set) holds pruning off, so the order stays intact.
  function pruneLog(force) {
    if (!force && replayGen !== -1) { return; }
    var kids = log.children;
    if (kids.length <= LOG_CAP) { return; }
    var excess = kids.length - LOG_KEEP, i = 0, moved = [];
    while (excess > 0 && i < kids.length) {
      var n = kids[i];
      if (logPinned(n)) { i++; continue; }
      log.removeChild(n);   // the live collection shifts: i stays
      moved.push(n);
      excess--;
    }
    if (!moved.length) { return; }
    Array.prototype.push.apply(logStash, moved);
    if (logStash.length > LOG_STASH_CAP) {
      var d = logStash.length - LOG_STASH_CAP;
      logStash.splice(0, d);
      logDropped += d;
    }
    paintLogMarker();
  }
  function paintLogMarker() {
    if (!logStash.length && !logDropped) {
      if (logMarker && logMarker.parentNode) { logMarker.parentNode.removeChild(logMarker); }
      return;
    }
    if (!logMarker) {
      logMarker = el('div', 'logmore');
      logMarker._txt = el('span', 'logmoretxt', '');
      logMarker._btn = el('button', 'logmorebtn', '');
      logMarker._btn.addEventListener('click', showEarlierRows);
      logMarker.appendChild(logMarker._txt);
      logMarker.appendChild(logMarker._btn);
    }
    var t = logStash.length ? logStash.length + ' earlier rows hidden to keep the window fast' : '';
    if (logDropped) { t += (t ? ' · ' : '') + logDropped + ' oldest no longer kept in this view'; }
    logMarker._txt.textContent = t;
    var k = Math.min(LOG_SHOW_STEP, logStash.length);
    logMarker._btn.textContent = 'show ' + k + ' more';
    logMarker._btn.style.display = k ? '' : 'none';
    if (log.firstChild !== logMarker) { log.insertBefore(logMarker, log.firstChild); }
  }
  function showEarlierRows() {
    if (!logStash.length || !logMarker) { return; }
    var take = logStash.splice(Math.max(0, logStash.length - LOG_SHOW_STEP));
    var frag = document.createDocumentFragment();
    take.forEach(function (n) { frag.appendChild(n); });
    // keep the row under the marker where it is on screen: measured, so it
    // holds whether or not the browser's scroll anchoring already moved it
    var ref = logMarker.nextSibling;
    var y = ref ? ref.getBoundingClientRect().top : 0;
    log.insertBefore(frag, ref);
    releaseStick();          // reading back: no pruning until the bottom again
    if (ref) { moveLog(ref.getBoundingClientRect().top - y); }
    paintLogMarker();
  }
  // resetChatView emptied the log: the stash belonged to the old chat
  function resetLogCap() {
    logStash = [];
    logDropped = 0;
    logMarker = null;
  }
  function line(text, cls) {
    var rowEl = el('div', 'line ' + cls, text);
    // internal chatter (run:/task:/self-review:/session plumbing) hides in
    // focus mode; the Console tab always keeps the full feed
    if (INTERNAL_RE.test(String(text))) { rowEl.classList.add('gearline'); }
    push(rowEl);
  }

  // ---------- empty state: a fresh chat greets you instead of showing void ----
  var emptyEl = null;
  function showEmpty() {
    if (emptyEl) { return; }
    emptyEl = el('div', 'chatempty');
    emptyEl.appendChild(el('div', 'ce-title', '👋 GodGPT2 is ready'));
    emptyEl.appendChild(el('div', undefined,
      'Ask it to change code, investigate, or delegate to workers.'));
    var hint = el('div', undefined,
      'Enter sends · Shift+Enter newline · Esc stops a run · Alt+1…7 switches tabs');
    emptyEl.appendChild(hint);
    log.appendChild(emptyEl);
  }
  function hideEmpty() {
    if (emptyEl && emptyEl.parentNode) { emptyEl.parentNode.removeChild(emptyEl); }
    emptyEl = null;
  }
  function logHasContent() { return log.childNodes.length > (emptyEl ? 1 : 0); }
  showEmpty();

  // ---------- toasts: failures surface top-right, not buried in the log ------
  var toastBox = el('div', 'toastbox');
  app.appendChild(toastBox);
  function toast(text, kind) {
    var t = el('div', 'toast ' + (kind || 'bad'), text);
    t.setAttribute('role', 'alert');
    var x = el('button', 'toastx', '×');
    x.title = 'dismiss';
    t.appendChild(x);
    toastBox.appendChild(t);
    var life = kind === 'good' ? 4000 : 9000;
    var timer = setTimeout(function () { t.classList.add('out'); setTimeout(function () {
      if (t.parentNode) { t.parentNode.removeChild(t); }
    }, 350); }, life);
    x.addEventListener('click', function () { clearTimeout(timer); t.remove(); });
    while (toastBox.childNodes.length > 4) { toastBox.removeChild(toastBox.firstChild); }
  }

  // ---------- messages ----------
  // Timestamps: live nodes stamp Date.now() (same machine as the server);
  // replayed rows carry the server's ts (epoch seconds) from session.jsonl.
  function fmtTs(ts) {
    var d = new Date(ts * 1000);
    if (isNaN(d.getTime())) { return ''; }
    var now = new Date();
    var hm = ('0' + d.getHours()).slice(-2) + ':' + ('0' + d.getMinutes()).slice(-2);
    var sameDay = d.toDateString() === now.toDateString();
    return sameDay ? hm : (d.getMonth() + 1) + '/' + d.getDate() + ' ' + hm;
  }
  function tsSpan(ts) {
    var d = new Date(ts * 1000);
    var s = el('div', 'msgts', fmtTs(ts));
    s.title = isNaN(d.getTime()) ? '' : d.toLocaleString();
    return s;
  }
  // ---------- transport ----------
  function post(p, body) {
    return fetch(API + p, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
  }

  function setStatus(t) { statusEl.textContent = t; }

  // Header status while busy: name the tools actually running, so a long
  // task fan-out or build reads as progress, not as a frozen UI.
  function busyStatus() {
    if (!state.busy) { return; }
    var act = [];
    Object.keys(state.openTools).forEach(function (n) {
      var running = (state.openTools[n] || []).filter(function (e) { return !e.done; }).length;
      if (running) { act.push(n + (running > 1 ? '×' + running : '')); }
    });
    var wk = workerRows().filter(function (r) { return r.status === 'running'; }).length;
    if (wk) { act.push(wk + ' worker' + (wk > 1 ? 's' : '')); }
    setStatus(act.length ? 'working — ' + act.join(', ') : 'working…');
  }

  function setBusy(b) {
    state.busy = b;
    if (b) {
      // new run: start the per-run tool tally behind the "Worked for" pill
      state.runTools = [];
      state.runStart = Date.now();
    }
    dot.classList.toggle('busy', b);
    sendBtn.disabled = !ta.value.trim() && !state.pending.length;
    sendBtn.textContent = b ? 'Queue' : 'Send';
    sendBtn.title = b ? 'the agent is running — this queues your message for the moment it ends (Enter)' : '';
    steerBtn.hidden = !b;
    sendBtn.classList.toggle('secondary', b);
    steerBtn.disabled = !ta.value.trim() && !state.pending.length;
    renderQueue();
    if (!b || !stopBtn.classList.contains('stopping')) { stopBtn.disabled = !b; }
    if (!b) {
      stopUi(false); state.idleAt = Date.now();
      // a stopped/failed run never sends the tool_start that replaces a draft
      if (typeof dropDrafts === 'function') { dropDrafts(); }
    }
    stopBtn.hidden = !b;   // idle: no dead red button next to Send
    if (b) { busyStatus(); } else { setStatus(state.connected ? 'ready' : 'disconnected'); }
    // log-level '…' placeholder until the first token — covers runs started in
    // other windows/API (local Send already shows it from addUser; hideWaiting
    // is a no-op when nothing is pending, and self-removes on first content)
    if (b) { if (window.showWaiting) { window.showWaiting(); } }
    else if (window.hideWaiting) { window.hideWaiting(); }
    renderWorkers();   // strip visibility follows the run
    if (typeof paintAgentStates === 'function') { paintAgentStates(); }   // card state words too
    if (typeof renderPlan === 'function') { renderPlan(); }   // run ended: fold the plan
  }

  function refreshState() {
    var asked = state.chat;
    fetch(API + '/api/state?session=' + encodeURIComponent(asked)).then(function (r) {
      if (!r.ok) { throw new Error(String(r.status)); }
      return r.json();
    }).then(function (s) {
      if (!s || typeof s !== 'object') { throw new Error('bad state payload'); }
      // a late reply about the chat we just left must not paint this one
      // (its model, busy flag, stats); switchChat already asked for this chat
      if (asked !== state.chat || (s.session && s.session !== state.chat)) { return; }
      // multi-chat: adopt the server's chat list, then keep the busy dots live
      if (s.chats) { state.chats = s.chats; }
      renderChatBar();
      modelChip.textContent = s.served_by || s.model || '?';
      // the per-bubble label of a mid-run bubble (closed when the model starts
      // calling tools) falls back to state.assistantModel; it was only set by
      // done events, so after a provider/model switch it kept the PREVIOUS
      // run's model (nemotron on a Qwen run). The server's current view wins.
      if (s.served_by || s.model) { state.assistantModel = s.served_by || s.model; }
      modelChip.title = 'provider: ' + (s.provider || '?') + ' · tool_mode: ' + (s.tool_mode || '?') +
        ' · ' + ((s.tools || []).length) + ' tools' +
        (s.served_by ? '\nlast served by: ' + s.served_by + ' (configured: ' + (s.model || '?') + ')' : '');
      var own = s.model_override === true;
      modelChip.classList.toggle('override', own);
      modelChip.title = (own ? 'this chat: ' + (s.model || '?') +
          (s.profile ? ' (profile ' + s.profile + ')' : '') + '\n' : '') +
        modelChip.title + '\nclick to choose the model of this chat';
      // thinking level: only a server that knows it sends `think` (null = auto)
      paintThink('think' in s ? (s.think || 'auto') : undefined, s.think_effective);
      rootTxt.textContent = s.root || '';
      rootChip.title = 'project root (everything is jailed to this): ' + (s.root || '?');
      safetyTxt.textContent = s.safety || '?';
      safetyChip.title = 'safety policy: ' + (s.safety || '?');
      safetyChip.classList.toggle('danger', s.safety === 'yolo');
      planChip.style.display = s.plan_mode ? '' : 'none';
      if (s.vision === false) {
        safetyChip.title += ' · vision off: images arrive as stubs';
      }
      if (s.stats) { paintStats(s.stats); }
      if (typeof s.busy === 'boolean') {
        // Adopt the server's truth: a run started in another tab or before a
        // window reload must still light up Stop. Right after a local send a
        // stale busy=false can be in flight, so hold off for 3 s there.
        if (s.busy && !state.busy) {
          setBusy(true);
        } else if (!s.busy && state.busy && Date.now() - (state.sentAt || 0) > 3000) {
          setBusy(false);
        }
      }
      if (s.unattended === true) {
        // server truth: a restart resumed the autopilot (or another tab
        // started it) — the box must match reality, and remember it
        unatt.checked = true;
        try { localStorage.setItem('godgpt.unatt', '1'); } catch (e) { }
      } else if (state.syncUnatt) {
        // just switched chats: the box is this chat's next-run choice, so it
        // must follow the NEW chat's truth — otherwise a box checked in chat A
        // silently sends unattended runs in chat B
        unatt.checked = false;
      }
      state.syncUnatt = false;
      if (s.swarm === true) {
        // server truth: a restart resumed the swarm (or another tab started
        // it) — the box must match reality, and remember it
        swarmChk.checked = true;
        try { localStorage.setItem('godgpt.swarm', '1'); } catch (e) { }
      } else if (state.syncSwarm) {
        // just switched chats: same rule as unattended above
        swarmChk.checked = false;
      }
      state.syncSwarm = false;
      // swarm fan-outs still running: rebuild their progress lines (strip.js)
      if (Array.isArray(s.batches) && typeof batchesResync === 'function') {
        try { batchesResync(s.batches); }
        catch (e) { if (window.console) { console.error('batch resync failed:', e); } }
      }
      if (state.busy) { busyStatus(); } else { setStatus(state.connected ? 'ready' : 'disconnected'); }
      updateChatPoll();
    }).catch(function (e) {
      if (asked !== state.chat) { return; }   // about the chat we left; this one has its own request
      // the server forgot this chat (restarted without it, or it was closed
      // elsewhere): fall back to main instead of staring at a dead view
      if (e && e.message === '404' && state.chat !== 'main') {
        var gone = state.chat;
        state.chats = (state.chats || []).filter(function (k) { return k.id !== gone; });
        toast('that chat no longer exists on the server — back to main', 'info');
        switchChat('main');
        return;
      }
      setStatus('offline — start "python -m godgpt --serve --port ' + PORT + '"');
    });
  }

  function parse(s) {
    try { return JSON.parse(s) || {}; } catch (e) { return { text: String(s || '') }; }
  }

  // ---------- multi-chat tab bar ----------
  function chatTitle(c) {
    var t = String((c && c.title) || (c && c.id) || '?');
    return t.length > 24 ? t.slice(0, 23) + '…' : t;
  }

  function renderChatBar() {
    var chats = state.chats || [{ id: 'main', busy: state.busy, title: 'main' }];
    // refreshState re-renders this bar on every 4 s poll; rebuilding identical
    // chips kills hover/focus mid-click. Skip when nothing changed — the sig
    // includes state.chat, so switchChat self-invalidates.
    var sig = state.chat + '|' + chats.map(function (c) {
      return c.id + ':' + (c.busy ? 1 : 0) + ':' + (c.title || '');
    }).join(',');
    if (chatBar._sig === sig) { return; }
    // sidebar loading: shimmering skeleton chips until the first /api/state lands
    if (!state.chats) {
      if (chatBar._sig !== 'skel') {
        chatBar._sig = 'skel';
        clear(chatBar);
        chatBar.appendChild(el('span', 'chatskel'));
        chatBar.appendChild(el('span', 'chatskel'));
        chatBar.appendChild(el('span', 'chatskel'));
      }
      return;
    }
    chatBar._sig = sig;
    clear(chatBar);
    // main (the orchestrator: default target of every API call, restart
    // anchor) always leads the bar, whatever order the server listed;
    // the rest keep creation order. Splitting a window never changes this —
    // the ★ follows the chat id, not the panel.
    if (chats.length > 1) {
      chats = chats.slice().sort(function (a, b) {
        return (a.id === 'main' ? -1 : 0) - (b.id === 'main' ? -1 : 0);
      });
    }
    chats.forEach(function (c) {
      var chip = el('button', 'chatchip' + (c.id === state.chat ? ' active' : ''));
      chip.title = (c.title || c.id) + (c.busy ? ' — running' : '') +
                   (c.id === 'main' ? '\nmain: the orchestrator chat (default target of every API call)' : '') +
                   '\nclick to switch chats';
      if (c.busy) { chip.appendChild(el('span', 'chatchipdot')); }
      // 'main' is structural (the default chat, restart anchor) — label it so
      // the title (first user message) never hides which chip is main.
      chip.appendChild(el('span', 'chatchiptxt',
                          (c.id === 'main' ? '★ ' : '') + chatTitle(c)));
      // detach: open this chat in its own window (same command the palette uses)
      var pop = el('span', 'chatchippop', '⧉');
      pop.title = 'open this chat in its own window';
      pop.addEventListener('click', function (ev) {
        ev.stopPropagation();
        if (vscodeApi) { vscodeApi.postMessage({ type: 'openChatWindow', chat: c.id }); }
      });
      makeClickable(pop);
      chip.appendChild(pop);
      // fork: branch this conversation into a new chat (roadmap #6) — the
      // new chat starts with exactly this chat's history; this one continues
      var fk = el('span', 'chatchippop', '⑂');
      fk.title = 'fork this chat: a new chat starts with this conversation (branch here, keep going apart)';
      fk.addEventListener('click', function (ev) {
        ev.stopPropagation();
        forkChat(c);
      });
      makeClickable(fk);
      chip.appendChild(fk);
      // a busy chat's close is refused server-side; 'main' is closable only
      // when another chat exists (server archives main's history, main starts fresh)
      if (!c.busy && (c.id !== 'main' || (state.chats || []).length > 1)) {
        var x = el('span', 'chatchipx', '✕');
        x.title = c.id === 'main' ? 'archive this chat and start main fresh' : 'close this chat';
        x.addEventListener('click', function (ev) {
          ev.stopPropagation();
          closeChat(c);
        });
        makeClickable(x);
        chip.appendChild(x);
      }
      chip.addEventListener('click', function () { switchChat(c.id); });
      chatBar.appendChild(chip);
    });
    var add = el('button', 'chatadd', '+');
    add.title = 'new chat (runs in parallel with this one)';
    add.addEventListener('click', newChat);
    chatBar.appendChild(add);
  }

  // Detach from the current chat (its run keeps going server-side) and open
  // another one. Queued messages are per-view only — switching drops them.
  // per-chat composer drafts: half-typed messages must not die on a switch
  // — nor on a panel reload (persisted with the active chat id, see loadView)
  var drafts = (function () {
    var d = loadView().drafts, out = {};
    if (d && typeof d === 'object') {
      Object.keys(d).forEach(function (k) { if (typeof d[k] === 'string' && d[k]) { out[k] = d[k]; } });
    }
    return out;
  })();
  function saveView() {
    var v = loadView();
    v.chat = state.chat;
    v.drafts = drafts;
    try { if (vscodeApi && vscodeApi.setState) { vscodeApi.setState(v); } } catch (e) { /* host gone */ }
    try { localStorage.setItem(VIEW_KEY, JSON.stringify(v)); } catch (e) { /* storage off */ }
  }
  function stashDraft() {
    if (ta.value.trim()) { drafts[state.chat] = ta.value; }
    else { delete drafts[state.chat]; }
    saveView();
  }
  // restore this chat's draft after a reload (nothing typed yet at load time)
  if (drafts[state.chat] && !ta.value) {
    ta.value = drafts[state.chat];
    sendBtn.disabled = false;
    steerBtn.disabled = false;
  }
  // keep the persisted copy current: typing, recall/completion keys, leaving
  // the box, and sends (send.js clears the composer without an input event)
  ta.addEventListener('input', stashDraft);
  ta.addEventListener('keyup', stashDraft);
  ta.addEventListener('blur', stashDraft);
  sendBtn.addEventListener('click', function () { setTimeout(stashDraft, 0); });
  steerBtn.addEventListener('click', function () { setTimeout(stashDraft, 0); });

  function switchChat(id) {
    if (!id || id === state.chat) { return; }
    closeModelMenu();        // it belongs to the chat being left
    modelChip.textContent = '…';   // until this chat's own state lands
    modelChip.classList.remove('override');
    modelChip.title = '';
    closeThinkMenu();        // same for the thinking level
    thinkChip.textContent = '\uD83D\uDCAD \u2026';
    thinkChip.title = '';
    stashDraft();
    // Drop this view's queue and clear ITS persisted copy while state.chat is
    // still the old id. Doing this after the reassign would wipe the target
    // chat's saved queue and orphan this chat's (it would resurface on a later
    // reload of the old chat and auto-send).
    state.queue = [];        // per-view queue: dropped on switch, never sent
    state.queueHeld = false;
    saveQueue();             // keyed by the OLD chat: removes its stale copy
    state.chat = id;
    restoreQueue();          // the NEW chat's persisted queue comes back — must
                             // run before anything below calls renderQueue()
                             // (its saveQueue with an empty queue would wipe it)
    ta.value = drafts[id] || '';   // restore this chat's half-typed message
    saveView();                    // a reload now comes back on THIS chat
    setBusy(false);                // after the restore: it sizes the Send button
    state.sentAt = 0;
    state.steering = false;
    state.syncUnatt = true;   // next refreshState syncs the unattended box to
                              // THIS chat's truth (a box checked in the old
                              // chat must not silently steer the new one)
    state.syncSwarm = true;   // same for the swarm box
    renderQueue();           // paints the queue restored above (and re-saves it
                             // under the new chat's key)
    resetChatView();
    // resetChatView claims the new gen (no auto-replay); this view wants the
    // server's history, so hand the replay back to connect()'s onopen
    replayedGen = -1;
    setCtx(0);
    state.connected = false;
    connect();               // closes the old EventSource, opens this chat's;
                             // its onopen replays this chat's history
    refreshState();
    renderChatBar();
  }

  function newChat() {
    postJson('/api/chat/new', {}).then(function (x) {
      if (!x.ok || !x.d.id) {
        toast('new chat failed: ' + (x.d.error || 'server too old? run "GodGPT2: Restart server"'));
        return;
      }
      state.chats = (state.chats || []).concat([{ id: x.d.id, busy: false, title: x.d.id, messages: 0 }]);
      renderChatBar();
      switchChat(x.d.id);    // fresh chat: empty log, nothing to replay
      updateChatPoll();
    }).catch(function () { toast('cannot reach the server'); });
  }

  // roadmap #8: two independent contexts on one diff is the cheapest
  // reliability multiplier the org model has. The reviewer chat is created
  // with role=reviewer: read-only kit + audit persona; it reports findings
  // ranked by severity and can never touch the workspace.
  function reviewDiff(path, diff) {
    if (state.reviewing) { return; }
    state.reviewing = true;
    postJson('/api/chat/new', { role: 'reviewer' }).then(function (x) {
      if (!x.ok || !x.d.id) {
        toast('reviewer chat failed: ' + (x.d.error || 'server too old?'));
        return;
      }
      var rid = x.d.id;
      state.chats = (state.chats || []).concat([{ id: rid, busy: true, title: 'reviewer', messages: 0 }]);
      renderChatBar();
      switchChat(rid);
      updateChatPoll();
      var ask = 'reviewer: ' + path + ' — audit this diff (from the main chat) for bugs, '
        + 'security holes and broken contracts. Findings ranked by severity, path:line '
        + 'where possible, then one verdict line: SHIP or FIX FIRST.\n\n--- ' + path + '\n' + diff;
      post('/api/run', { text: ask, session: rid }).then(function (r) {
        if (r.status >= 400) { toast('reviewer run failed: HTTP ' + r.status, 'err'); }
      }).catch(function () { toast('reviewer run failed: cannot reach the server', 'err'); });
    }).catch(function () { toast('cannot reach the server'); })
      .then(function () { state.reviewing = false; });
  }

  // roadmap #6: fork = a new chat whose session file is a copy of this
  // chat's persisted conversation; the normal history replay shows it, and
  // the first run hydrates the agent from it. The source is untouched.
  // at = { turn, key } (history.js): only up to and including that turn.
  function forkChat(c, at) {
    postJson('/api/chat/fork', Object.assign({ from: c.id }, at || {})).then(function (x) {
      if (!x.ok || !x.d.id) {
        toast('fork failed: ' + (x.d.error || 'server too old?'));
        return;
      }
      var rid = x.d.id;
      state.chats = (state.chats || []).concat([{ id: rid, busy: false, title: '⑂ ' + chatTitle(c), messages: x.d.messages || 0 }]);
      renderChatBar();
      switchChat(rid);        // its SSE onopen replays the copied history
      updateChatPoll();
      toast('forked into a new chat (' + (x.d.messages || 0) + ' messages)', 'good');
    }).catch(function () { toast('cannot reach the server'); });
  }

  function closeChat(c) {
    postJson('/api/chat/close', { id: c.id }).then(function (x) {
      if (!x.ok) { toast(x.d.error || ('cannot close "' + chatTitle(c) + '"')); refreshState(); return; }
      state.chats = (state.chats || []).filter(function (k) { return k.id !== c.id; });
      if (c.id === 'main' && state.chat === 'main') {
        // main was archived server-side but keeps its id — switchChat would
        // early-return (same id), so force a full view refresh instead;
        // connect()'s onopen replays the now-empty history.
        resetChatView();
        replayedGen = -1;    // resetChatView claims the gen; connect()'s onopen must replay the now-empty history
        state.connected = false;
        connect();
        refreshState();
        renderChatBar();
      } else if (state.chat === c.id) {
        switchChat('main');
      } else {
        renderChatBar();
      }
      updateChatPoll();
    }).catch(function () { toast('cannot reach the server'); });
  }

  // While more than one chat exists, keep the busy dots honest: a run in a
  // chat you are NOT watching emits nothing on this view's SSE stream.
  var chatPoll = 0;
  function updateChatPoll() {
    var many = (state.chats || []).length > 1;
    if (many && !chatPoll) {
      chatPoll = setInterval(refreshState, 4000);
    } else if (!many && chatPoll) {
      clearInterval(chatPoll);
      chatPoll = 0;
    }
  }

  // ---------- agent attribution ----------
  // Worker payloads carry agent {id, uid, role, label, parent}; the main agent's
  // carry none (nor does an older server) -> null = main, rendered as before.
  // key = chat/id, the same shape as agents.js agKey (state.agents keys).
  function agentOf(d) {
    var a = d && d.agent;
    if (!a || typeof a !== 'object' || a.id === undefined || a.id === null || String(a.id) === 'main') { return null; }
    var chat = String(a.chat || state.chat || '');
    return { id: a.id, uid: a.uid ? String(a.uid) : '',
             role: a.role ? String(a.role) : '', label: a.label ? String(a.label) : '',
             parent: a.parent === undefined ? null : a.parent, chat: chat, key: agKey(chat, a.id) };
  }

  // The agent-aware SSE handlers, one entry point: connect() routes the
  // stream here and the replay probe drives exactly the same path.
  // a run started outside this panel (another window, the API, an unattended
  // resume) streams into this chat while the view still says 'ready' and Stop
  // is dead: activity for THIS chat means a run is live; its done ends it.
  // 1.5 s grace after a local idle so straggler chunks do not re-arm it.
  var ACTIVITY_EV = { delta: 1, reasoning: 1, tool_start: 1, tool_output: 1, approval_req: 1, ask_req: 1,
                      tool_draft: 1, prompt_progress: 1 };
  // an approval (ask=false) / ask (ask=true) card for this request id is
  // already on screen (log or a worker group; chat.js sets card.__apId)
  function hasApCard(id, ask) {
    if (id === undefined || id === null) { return false; }
    var cs = document.querySelectorAll(ask ? '.approval.askcard' : '.approval:not(.askcard)');
    for (var i = 0; i < cs.length; i++) {
      if (cs[i].__apId !== undefined && String(cs[i].__apId) === String(id)) { return true; }
    }
    return false;
  }
  function sseEvent(n, d) {
    d = d || {};
    var ag = agentOf(d);
    var tag = agTag(ag);
    // main-agent step boundary counter: loadHistory drops its `live` snapshot
    // when a new step (tool call) began meanwhile — that step is over
    if (!ag && n === 'tool_start') { state.mainToolSeq = (state.mainToolSeq || 0) + 1; }
    if (!state.busy && ACTIVITY_EV[n] && (!ag || ag.chat === String(state.chat)) &&
        Date.now() - (state.idleAt || 0) > 1500) {
      setBusy(true);
      // a straggler from a run that already ended: the server's state says so
      setTimeout(function () { if (state.busy) { refreshState(); } }, 3000);
    }
    switch (n) {
      case 'delta':
        if (ag) { agentText(ag, d.text || '', false); } else { appendDelta(d.text || ''); }
        return;
      case 'reasoning':
        if (ag) { agentText(ag, d.text || '', true); } else { appendReasoning(d.text || ''); }
        return;
      case 'tool_draft':
        // a tool call whose arguments are still streaming (chat.js toolDraft)
        toolDraft(d, ag);
        return;
      case 'prompt_progress':
        // the model is reading the prompt: % on the waiting line (media.js)
        if (ag) {
          if (d.total) {
            var ppf = Math.max(0, (d.processed || 0) - (d.cache || 0)) / Math.max(1, d.total - (d.cache || 0));
            agActivity(ensureAgentGroup(ag), 'processing prompt ' + Math.round(Math.min(1, ppf) * 100) + '%');
          }
        } else { promptProgress(d); }
        return;
      case 'tool_start':
        toolStart(d.name, d.args, d.id || d.call_id, ag);
        cons(tag + '→ ' + d.name + ' ' + compactArgs(d.args), 'tool');
        return;
      case 'tool_end':
        toolEnd(d.name, !!d.ok, d.result, d, ag);
        cons(tag + (d.ok ? '✔ ' : '✖ ') + d.name + ': ' +
          String(d.result || '').replace(/\s+/g, ' ').slice(0, 200), d.ok ? 'ok' : 'bad');
        return;
      case 'tool_output':
        // live command output: append into the running tool's card until it
        // ends. The payload carries {stream,text}(+agent); run_command is the
        // only streaming tool, so an absent name means run_command (the old
        // lookup by d.name silently dropped every live output chunk)
        var mentry = findOpenTool(String(d.name || 'run_command'), ag ? ag.key : null);
        if (!mentry) { return; }
        var err = d.stream === 'stderr';
        var pre = null;
        Array.prototype.forEach.call(mentry.el.querySelectorAll('pre.tlive'), function (p) {
          if (!pre && p.classList.contains('err') === err) { pre = p; }
        });
        if (!pre) { pre = el('pre', err ? 'tlive err' : 'tlive', ''); mentry.el.appendChild(pre); }
        var txt = pre.textContent + String(d.text || '');
        if (txt.length > 8000) { txt = '…' + txt.slice(txt.length - 7999); }
        pre.textContent = txt;
        scrollToBottom();
        return;
      case 'media':
        // an image a tool opened for the model (read_image): thumbnail it
        // under that tool's row — the user sees what the model is seeing
        mediaShot(d, ag);
        return;
      case 'info':
        if (ag) { agentInfo(ag, d.text || '', 'info'); } else { line(d.text || '', 'info'); }
        cons(tag + (d.text || ''), 'info');
        return;
      case 'diff':
        if (ag) { agentDiff(ag, d.path || '?', d.diff || ''); } else { diffCard(d.path || '?', d.diff || ''); }
        cons(tag + 'diff: ' + (d.path || '?'), 'tool');
        return;
      case 'approval_req':
        // the server replays still-pending cards to every new subscriber
        // (reload, auto-reconnect, resync reconnect): never render one twice
        if (hasApCard(d.id, false)) { return; }
        approvalCard(d, ag);
        cons(tag + 'approval asked: ' + (d.name || '?'), 'warn');
        return;
      case 'ask_req':
        if (hasApCard(d.id, true)) { return; }
        askCard(d, ag);
        cons((ag ? tag + 'asks: ' : 'the agent asks: ') + (d.question || '?'), 'warn');
        return;
      case 'approval_closed':
        // decided (maybe in another window), timed out or stopped: resolve + disable it
        if (typeof closeApprovalCards === 'function') { closeApprovalCards(d.id, d.reason, d.decision); }
        cons(tag + 'approval closed: ' + (d.reason || '?'), 'info');
        return;
      case 'ask_closed':
        if (typeof closeAskCards === 'function') { closeAskCards(d.id, d.reason); }
        cons(tag + 'ask closed: ' + (d.reason || '?'), 'info');
        return;
      case 'agent_final':
        // a worker's closing answer: its group head, never main's bubble
        if (!ag) { return; }
        agentFinal(ag, d.text || '', d.ok !== false, d.model, d.len);
        cons(tag + (d.ok !== false ? '✔ finished: ' : '✖ failed: ') +
          String(d.text || '').replace(/\s+/g, ' ').slice(0, 200), d.ok !== false ? 'ok' : 'bad');
        return;
    }
  }

  var es = null;
  // banner for the next onopen replay; set by the 'resync' handler right
  // after its connect(), cleared by any later connect() (chat switch) so it
  // never lands in another view's history
  var resyncBanner = '';
  function connect() {
    resyncBanner = '';
    if (es) { try { es.close(); } catch (e) { } es = null; }
    es = new EventSource(API + '/api/events?session=' + encodeURIComponent(state.chat));
    // every event re-arms the stall watchdog
    ['delta', 'reasoning', 'tool_start', 'tool_end', 'tool_output', 'media', 'info', 'agents', 'agents_reset', 'board',
     'user_msg', 'approval_req', 'ask_req', 'done', 'job', 'job_output', 'plan', 'diff', 'usage', 'agent_final',
     'mcp', 'batch', 'tool_draft', 'prompt_progress']
      .forEach(function (n) {
        es.addEventListener(n, function () {
          state.lastActivity = Date.now();
          stallWarned = 0;
          // an event arrived, so the stream is up whatever the label says
          if (!state.connected) {
            state.connected = true;
            setStatus(state.busy ? 'working…' : 'ready');
          }
        });
      });
    es.onopen = function () {
      state.connected = true;
      setStatus(state.busy ? 'working…' : 'ready');
      refreshState();
      fetchAgents();
      fetchJobs();
      // Replay once per view generation (see viewGen). Not logHasContent():
      // a stray late node from the previous chat used to make it true and
      // skip the whole replay; and an EventSource auto-reconnect (same gen)
      // must not replay a second time.
      if (replayedGen !== viewGen) {
        var banner = resyncBanner;
        resyncBanner = '';
        if (banner) { loadHistory(banner); } else { loadHistory(); }
      }
      // Build marker: the console line tells user+support which webview build
      // is actually running (dup-guard fix = 2026-12-03b). If a panel shows an
      // older tag, it is a stale webview — reload the VS Code window.
      cons('connected to ' + API + ' · webview build 2026-12-04a', 'dim');
    };
    es.onerror = function (e) {
      // The server's own "error" events (they carry data) land here too —
      // onerror is just the handler for every event named "error". Those are
      // messages on a healthy stream, not a lost connection.
      if ((e && typeof e.data === 'string' && e.data) || es.readyState === EventSource.OPEN) { return; }
      // EventSource reconnects on its own; just say so. The status label is
      // CSS-hidden below 700px, so also toast — but only on the up→down
      // transition (state.connected is the guard; onopen / the first event
      // back resets it), never once per retry.
      if (state.connected) { toast('connection lost \u2014 reconnecting\u2026', 'bad'); }
      state.connected = false;
      setStatus('reconnecting…');
      cons('connection lost — reconnecting…', 'dim');
    };
    // The server lost events this view never got (the panel's queue overflowed
    // while it was slow, or a reconnect's Last-Event-ID is older than the
    // server's replay ring / from before a restart): rebuild from history.
    // A plain reconnect needs nothing: the server replays the gap itself.
    es.addEventListener('resync', function () {
      cons('missed live events \u2014 reloading the chat', 'dim');
      // resetChatView wipes the log, open approval/ask cards included; the
      // server re-sends still-pending cards only to a NEW subscriber
      // (serve.py _sse). So reconnect: the fresh EventSource carries no
      // Last-Event-ID (no second resync), and its onopen replays history
      // exactly once for this new view generation.
      resetChatView();
      replayedGen = -1;
      state.connected = false;
      connect();
      resyncBanner = '\u2014 reloaded: some live events were missed \u2014';
    });
    // agent-aware events: one dispatcher (sseEvent) — worker payloads carry
    // `agent` and render into that worker's group, never main's bubble
    ['delta', 'reasoning', 'tool_start', 'tool_end', 'tool_output', 'media', 'info', 'diff',
     'approval_req', 'ask_req', 'approval_closed', 'ask_closed', 'agent_final',
     'tool_draft', 'prompt_progress'].forEach(function (n) {
      es.addEventListener(n, function (e) { sseEvent(n, parse(e.data)); });
    });
    // background jobs: upsert the dict, paint the strip, announce terminals
    es.addEventListener('job', function (e) {
      var d = parse(e.data);
      var j = d.job;
      if (!j || j.id === undefined || j.id === null) { return; }
      var prev = state.jobs[j.id];
      state.jobs[j.id] = j;
      renderJobs();
      // announce on the running -> terminal transition (a first sighting of an
      // already-finished job comes from the /api/jobs seed, not from here)
      if (prev && prev.status === 'running' && j.status !== 'running') {
        var mark = j.status === 'done' ? '✔' : (j.status === 'error' ? '✖' : '■');
        cons(mark + ' job ' + j.id + ' ' + j.status + ' (' + (j.kind || '?') + '): ' + (j.label || ''),
          j.status === 'done' ? 'ok' : (j.status === 'error' ? 'bad' : 'dim'));
        if (j.status === 'error') { toast('background job #' + j.id + ' failed' + (j.label ? ': ' + j.label : '')); }
      }
    });
    es.addEventListener('job_output', function (e) { jobOutput(parse(e.data)); });
    // swarm fan-out progress (one task tool = one batch): the line + bar lives
    // in the delegation group head or the worker strip (strip.js)
    es.addEventListener('batch', function (e) {
      try { batchEvent(parse(e.data)); }
      catch (err) { if (window.console) { console.error('batch event failed:', err); } }
    });
    // MCP servers changed (start/stop/restart/crash): refresh the Settings panel
    es.addEventListener('mcp', function (e) {
      var d = parse(e.data);
      if (Array.isArray(d && d.servers) && typeof mcpStatusPaint === 'function') {
        mcpStatusPaint(d.servers);
      }
    });
    // worker plans arrive with worker:true and stay out of the main plan (plan.js)
    es.addEventListener('plan', function (e) { planEvent(parse(e.data)); });
    es.addEventListener('restarting', function (e) {
      var d = parse(e.data);
      setStatus('restarting…');
      toast('server restarting on the new code' + (d.reason ? ' — ' + d.reason : ''), 'info');
    });
    es.addEventListener('usage', function (e) {
      // live cost: hub totals after every model call — repaint the ctx chip
      // mid-run instead of waiting for done/poll (roadmap: cost is visible)
      var d = parse(e.data);
      var prev = tokState.total || {};
      tokState.total = Object.assign({}, prev, d, { runs: prev.runs || 0 });
      tokChip.classList.remove('dim');
      // the payload carries ctx/num_ctx (serve.py _ctx_fill) — feed them to
      // setCtx so the chip repaints mid-run, which is this handler's purpose
      if (typeof d.ctx === 'number') { setCtx(d.ctx, d.num_ctx); } else { paintCtx(); }
    });
    es.addEventListener('board', function (e) { boardRow(parse(e.data)); });
    es.addEventListener('agents', function (e) {
      var d = parse(e.data);
      // this stream only carries the current chat; in 'chat' scope a record
      // tagged with another chat is stale — drop it. In 'all' scope upsert all.
      function live(rec) {
        if (!rec) { return; }
        if (agScope === 'chat' && rec.chat && rec.chat !== state.chat) { return; }
        upsertAgent(rec);
      }
      (d.agents || []).forEach(live);
      if (d.rec) { live(d.rec); }
      // the main agent (no parent) reports its context size every step
      if (d.rec && (d.rec.parent === null || d.rec.parent === undefined) &&
          typeof d.rec.ctx_tokens === 'number' && d.rec.ctx_tokens > 0) {
        setCtx(d.rec.ctx_tokens);
      }
    });
    // B3: after /clear and New/Open the server's worker records are gone —
    // drop the strip/board for that chat and re-seed from /api/agents
    // a message of the user's entered the conversation (any window, the API,
    // a queued message): draw it here unless this window sent it itself
    es.addEventListener('user_msg', function (e) {
      var d = parse(e.data) || {};
      var text = String(d.text || '').trim();
      var own = state.ownSent || [];
      for (var i = 0; i < own.length; i++) {
        // a custom /command this window sent comes back expanded; one that
        // was answered on the spot is dropped from the list (send.js forgetOwn)
        if (own[i].text === text || (own[i].text.charAt(0) === '/' && Date.now() - own[i].at < 30000)) {
          own.splice(i, 1);
          return;
        }
      }
      if (!text && !d.media) { return; }
      addUser(text, d.media, false, true);
    });
    es.addEventListener('agents_reset', function (e) {
      var d = parse(e.data) || {};
      if (d.chat !== undefined && d.chat !== null && String(d.chat) !== String(state.chat)) { return; }
      // the chat was cut after a turn: replay the shorter history (history.js)
      if (d.reload && typeof historyReload === 'function') { historyReload(d); return; }
      // /clear, New or Open (here or in another window): the conversation on
      // screen is not the server's any more, so show what the server has now
      if (typeof historyReload === 'function') {
        historyReload({}, '— new conversation; the previous one is in History —');
        return;
      }
      state.agents = {};
      renderAgents();
      renderWorkers();
      if (typeof boardGraphRefresh === 'function') { boardGraphRefresh(); }
      fetchAgents();
    });
    es.addEventListener('queue_return', function (e) {
      // Stop means stop: the server hands back a message that was delivered to
      // the mid-run inbox but no turn consumed — put it back in the local queue
      var d = parse(e.data);
      if (!d || !d.text) { return; }
      state.queue.unshift({ text: d.text });
      // Stop means stop: hold the queue so the done handler's flushQueue does
      // not auto-send the text the user just cancelled. A manual send or
      // drop-queue clears the hold.
      state.queueHeld = true;
      renderQueue();
      line('queued message came back after the stop — send it when ready', 'info');
    });
    es.addEventListener('error', function (e) {
      // This listener also fires on connection problems; those carry no data and
      // are handled by onerror/reconnect. Only render real server "error" events.
      if (!e || typeof e.data !== 'string' || !e.data) { return; }
      var ed = parse(e.data);
      // a worker's error belongs to its group — it is not main's dead end, so
      // no toast/retry; the worker's agent_final (ok:false) closes the story
      var eag = agentOf(ed);
      if (eag) {
        agentInfo(eag, ed.text || 'worker error', 'err');
        cons(agTag(eag) + (ed.text || 'worker error'), 'bad');
        return;
      }
      line(ed.text || 'server error', 'err');
      cons(ed.text || 'server error', 'bad');
      toast(ed.text || 'server error');
      // Retry affordance: the last dispatched body is kept in send.js, so a
      // dead-ended run is one click from a re-send. The SSE error payload
      // carries no session field, so match the chat captured at dispatch.
      if (lastDispatch && lastDispatch.chat === state.chat) {
        var retryBtn = el('button', 'hbtn', '\u21bb retry');
        retryBtn.title = 'send your last message again';
        retryBtn.addEventListener('click', function () {
          if (retryLast()) { retryBtn.disabled = true; retryBtn.title = ''; }
        });
        var retryRow = el('div', 'line');
        retryRow.appendChild(makeClickable(retryBtn));
        push(retryRow);
      }
      // An error is not the end of a run: the agent often carries on (a refused
      // restart, a crashed unattended turn). Every run still ends with "done";
      // just resync busy from the server instead of guessing.
      refreshState();
    });
    es.addEventListener('done', function (e) {
      var d = parse(e.data);
      // workers end with agent_final; a done tagged with an agent must never
      // close main's bubble (old servers sent done{turn:true} per worker)
      if (agentOf(d)) { return; }
      // a chat ended somewhere in the server's view — refresh the chips once
      refreshState();
      // Mid-run reload race: the server persists the turn BEFORE broadcasting
      // done, so while a history replay is still in flight we cannot know
      // whether this done's text is already on screen. Hold the event; the
      // replay decides (see loadHistory → flushPendingDones).
      if (replayGen === viewGen) {
        pendingDones.push(d);
        cons(d.turn === true ? 'turn done held for replay' : 'done held for replay', 'dim');
        return;
      }
      processDone(d);
    });
  }

  // Everything a done event does once the dup question is decidable.
  function processDone(d) {
      if (d.turn === true) {
        // one turn of a multi-turn/unattended run closed; the run goes on.
        // Same dup guard as the final done: after a mid-run reload the replay
        // already shows this turn's answer — reprinting it duplicates it.
        if (!state.assistant && isDup(d.text)) {
          cons('turn done — run continues', 'info');
          return;
        }
        finishAssistant(d.text || '', !!d.streamed, d.model);
        cons('turn done — run continues', 'info');
        return;
      }
      // the worker's closing done repeats the last turn's answer; skip the
      // reprint when the bubble for it was already closed
      if (state.assistant || !isDup(d.text)) {
        finishAssistant(d.text || '', !!d.streamed, d.model);
      }
      if (state.steering) {
        // the interrupted run just closed; the server starts the steered
        // message immediately — stay busy, don't flush the queue into it
        state.steering = false;
        state.sentAt = Date.now();
        state.plan = [];
        renderPlan();
        stopUi(false);
        setBusy(true);
        if (d.stats) { paintStats(d.stats); }
        cons('interrupted — your steer runs now', 'info');
        return;
      }
      state.sentAt = 0;
      setBusy(false);
      if (d.stats) {
        paintStats(d.stats);
        var r = d.stats.run || {};
        cons('done — ' + r.reqs + ' model calls · ' + fmtTok(r.in) + ' tok in · ' + fmtTok(r.out) +
          ' tok out · ' + r.tools + ' tools · ' + r.secs + ' s', 'info');
      }
      workSummary((d.stats && d.stats.run && d.stats.run.secs) || null);
      flushQueue();
  }

  // Called when one replay path finishes (success, empty, stale, or error):
  // release the done events that arrived while the replay was in flight.
  function flushPendingDones(gen) {
    if (gen !== replayGen) { return; }   // a newer replay owns the queue now
    replayGen = -1;
    var q = pendingDones;
    pendingDones = [];
    q.forEach(processDone);
  }
