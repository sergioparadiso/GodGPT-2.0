/* GodGPT2 chat webview — board.js. board page: chat<->agent interaction log + the agent map graph.
 * Plain classic script (no build step): top-level vars/functions are globals
 * shared with the other webview/*.js files, loaded in order after md.js. */
'use strict';

  // ---- board page: the chat <-> agent interaction log (task dispatches,
  // worker reports, say/steer/queue hand-offs), newest last ----
  var bdHead = el('div', 'aghead');
  bdHead.appendChild(el('span', 'agtitle', 'chat \u2194 agents'));
  var BD_HINT_CHAT = 'every hand-off between this chat and its agents: dispatches, reports, say/steer/queue';
  var bdHint = el('span', 'aghint', BD_HINT_CHAT);
  bdHead.appendChild(bdHint);
  bdHead.appendChild(el('span', 'spacer'));
  // view switches: 'all chats' merges every chat's ring (GET /api/board?all=1,
  // rows carry .chat); 'graph' swaps the feed for the agent tree. Default:
  // this chat, GRAPH (the tree is the board's best view; the feed stays one
  // click away).
  var bdAll = false;
  var bdMode = 'graph';
  var bdAllBtn = el('button', 'hbtn', 'all chats');
  bdAllBtn.title = 'show the hand-offs of every chat, each tagged with its chat';
  var bdGraphBtn = el('button', 'hbtn', 'graph');
  bdGraphBtn.title = 'show the agents as a tree: who dispatched whom, colored by status';
  var bdClear = el('button', 'hbtn', 'clear view');
  bdHead.appendChild(bdAllBtn);
  bdHead.appendChild(bdGraphBtn);
  bdHead.appendChild(bdClear);
  var bdGraph = el('div', 'bdgraph');
  var bdList = el('div', 'bdlist');
  bdList.style.display = 'none';        // graph is the default view
  bdGraphBtn.classList.add('on');
  bdClear.disabled = true;
  // empty state: a blank page reads as broken, not as "nothing yet"
  var bdEmpty = el('div', 'emptyhint',
    'nothing here yet — dispatches, worker reports and steers appear as they happen');
  bdList.appendChild(bdEmpty);
  boardPage.appendChild(bdHead);
  boardPage.appendChild(bdList);
  boardPage.appendChild(bdGraph);
  var BD_ICON = { dispatch: '\u29C9', report: '\uD83D\uDCC4', say: '\uD83D\uDAC5',
                  steer: '\u27A1', queue: '\u23F8', note: '\u00B7' };
  // Follow-the-bottom, but only if the reader is already at the bottom. Every
  // live pane in this app (board, console, transcript drawer) used to pin
  // scrollTop on each arriving row, which evicted anyone reading higher up.
  function follow(node, force) {
    if (force || node.scrollHeight - node.scrollTop - node.clientHeight < 80) {
      node.scrollTop = node.scrollHeight;
    }
  }
  function boardRow(d) {
    if (bdEmpty.parentNode) { bdEmpty.parentNode.removeChild(bdEmpty); }
    bdClearFail();           // real data beats the "unavailable" note
    // chat<->chat hand-off: remember the directed link so the graph can draw
    // the arrow and label it (the feed row already shows the text itself)
    if (d.link && d.link.to) {
      var lk = String(d.link.from || state.chat || 'main') + '>' + String(d.link.to);
      bdLinks[lk] = { from: String(d.link.from || ''), to: String(d.link.to),
                      text: String(d.link.text || d.text || '') };
      if (state.tab === 'board' && bdMode === 'graph') { renderBoardGraph(); }
    }
    var rowEl = el('div', 'bdrow bd-' + (d.kind || 'note'));
    var t = new Date((d.t || 0) * 1000);
    function p2(n) { return ('0' + n).slice(-2); }
    rowEl.appendChild(el('span', 'bdtime', p2(t.getHours()) + ':' + p2(t.getMinutes()) + ':' + p2(t.getSeconds())));
    // all-chats mode: which chat the hand-off belongs to (live SSE rows are
    // this chat's own and carry no tag)
    if (bdAll) { rowEl.appendChild(el('span', 'bdchat', String(d.chat || state.chat || 'main'))); }
    rowEl.appendChild(el('span', 'bdicon', BD_ICON[d.kind] || '\u00B7'));
    rowEl.appendChild(el('span', 'bdkind', d.kind || 'note'));
    if (d.agent) { rowEl.appendChild(el('span', 'bdagent', d.agent)); }
    if (d.status) { rowEl.appendChild(el('span', 'bdstat bd-' + d.status, d.status)); }
    rowEl.appendChild(el('span', 'bdtext', d.text || ''));
    bdList.appendChild(rowEl);
    while (bdList.childNodes.length > 300) { bdList.removeChild(bdList.firstChild); }
    if (state.tab === 'board') { follow(bdList); }
  }
  // a failed load must not read as an empty board — but live SSE rows win:
  // boardRow drops the note as soon as real data arrives
  var bdNote = null;
  function bdFail(e) {
    if (!bdNote) { bdNote = el('div', 'histnote warn'); }
    bdNote.textContent = 'board unavailable: ' + (e && e.message ? e.message : e);
    if (!bdNote.parentNode) { bdList.appendChild(bdNote); }
  }
  function bdClearFail() { if (bdNote && bdNote.parentNode) { bdNote.parentNode.removeChild(bdNote); } }
  function fetchBoard(poll) {
    var sess = state.chat, all = bdAll;   // the reply must belong to THIS chat
    // and view mode: a late answer for the one we left must not render over
    // the new one (same guard as the transcript poll in agents.js)
    var q = all ? '?all=1' : '?session=' + encodeURIComponent(sess);
    fetch(API + '/api/board' + q)
      .then(function (r) { return r.ok ? r.json() : { ok: false }; })
      .then(function (x) {
        if (state.chat !== sess || bdAll !== all) { return; }
        if (x.ok && Array.isArray(x.board)) {
          // sample BEFORE clear(): it resets scrollTop to 0. A poll must not
          // throw a reader who scrolled up back to the bottom every 4s
          var atBot = bdList.scrollHeight - bdList.scrollTop - bdList.clientHeight < 80;
          var oldTop = bdList.scrollTop;
          clear(bdList);
          // the merged ring comes newest first; the feed reads oldest -> newest
          var rows = x.all ? x.board.slice().sort(function (a, b) { return (a.t || 0) - (b.t || 0); }) : x.board;
          rows.forEach(boardRow);
          // a fresh load (tab opened / view switched) lands on the newest row;
          // a poll follows only a reader who was already at the bottom
          if (!poll || atBot) { follow(bdList, true); } else { bdList.scrollTop = oldTop; }
          if (!x.board.length && !bdEmpty.parentNode) { bdList.appendChild(bdEmpty); }
        } else {
          bdFail(new Error('server returned no board'));
        }
      }).catch(function (e) { /* server too old or offline: the SSE feed still fills it */
        if (state.chat === sess && bdAll === all) { bdFail(e); } });
  }
  bdClear.addEventListener('click', function () {
    clear(bdList);
    bdList.appendChild(bdEmpty);   // cleared != broken: keep the hint
  });

  // ---- board graph: the agents as a MAP (main on top, workers in rows below
  // whoever dispatched them, bezier edges in one SVG layer). Tidy-tree layout:
  // leaves take slots, parents center over their children. In a tall pane
  // where top-down would overflow sideways (and no chat<->chat lanes are
  // drawn) the same tree runs left-to-right: depth across, siblings down.
  // The canvas and its chips PERSIST: chips are keyed by chat+id and patched
  // in place, so scroll, focus, hover and the running pulse survive every SSE
  // tick and the all-chats poll. Source: state.agents (agents SSE) for this
  // chat; in all-chats mode a /api/agents?session=all snapshot.
  var bdAllAgents = [];
  var bdAllTimer = 0;
  // chat<->chat hand-offs seen on the feed (chat tool sends), keyed "from>to":
  // both chats' say rows carry the same directed link, so the merged all-chats
  // ring dedupes to one edge per hand-off, labelled with what was transported.
  var bdLinks = {};
  // a link whose from/to chat no longer exists would draw a ghost main node
  // forever: drop it once the chat is gone from state.chats (the periodic
  // board poll calls this; resetChatView clears the whole map on a switch)
  function bdPruneLinks() {
    if (!(state.chats || []).length) { return; }   // not loaded yet: nothing is known gone
    var chats = {};
    (state.chats || []).forEach(function (c) { if (c && c.id !== undefined) { chats[String(c.id)] = true; } });
    Object.keys(bdLinks).forEach(function (k) {
      var L = bdLinks[k];
      var okFrom = !L.from || L.from === state.chat || chats[L.from];
      var okTo = !L.to || L.to === state.chat || chats[L.to];
      if (!okFrom || !okTo) { delete bdLinks[k]; }
    });
  }
  // two-line chips: status/id/role/model over current-action-or-task + steps/tokens
  var GR_W = 210, GR_H = 44, GR_GAP = 14, GR_ROW = 92, GR_PAD = 12;
  var GR_LR_COL = GR_W + 46, GR_LR_ROW = GR_H + 10;   // left-to-right pitches
  var GR_ZMIN = 0.2, GR_ZMAX = 2;
  // 'fit' never shrinks below this (11px chip text stays >= 8px); past it the
  // canvas scrolls. Manual -/Ctrl+wheel can still go down to GR_ZMIN.
  var BD_FIT_MIN = 0.75;
  var BD_FIT_TIP = 'fit the whole map into the pane, never below ' + Math.round(BD_FIT_MIN * 100) +
    '% so text stays readable (stays fitted as agents arrive, until you zoom)';
  var BD_FIT_TIP_MIN = 'fit (min ' + Math.round(BD_FIT_MIN * 100) + '%): the map is too big to fit at a readable size \u2014 scroll for the rest';
  // status vocabulary of the map: state -> glyph, class st-<state> on chip and
  // edge. Every state has its own glyph so status never rests on colour alone.
  var BD_STATUS = {
    running: { icon: '\u25CF', word: 'running' },
    idle: { icon: '\u25CC', word: 'idle' },
    done: { icon: '\u2713', word: 'done' },
    error: { icon: '\u2716', word: 'error' },
    limit: { icon: '\u26A0', word: 'hit its limit' },
    stopped: { icon: '\u25A0', word: 'stopped' },
    timeout: { icon: '\u23F1', word: 'timed out' }
  };
  function bdStatus(s) { return BD_STATUS[s] || { icon: '\u25CB', word: String(s || 'idle') }; }
  function bdK(n) {
    n = Number(n) || 0;
    if (n >= 1e6) { return (n / 1e6).toFixed(1) + 'M'; }
    return n >= 1000 ? Math.round(n / 1000) + 'k' : String(n);
  }
  function graphAgents() {
    if (bdAll) { return bdAllAgents.slice(); }
    return Object.keys(state.agents).map(function (k) { return state.agents[k]; })
      .filter(function (r) { return !r.chat || r.chat === state.chat; });
  }
  function isMainRec(r) { return r.parent === null || r.parent === undefined || r.parent === ''; }

  // ---- graph toolbar: zoom -/+ (and Ctrl+wheel), fit, locate active ----
  var bdView = { z: 1, fit: false };   // persisted across reloads
  try {
    var bdSaved = JSON.parse(localStorage.getItem('godgpt.board.view') || 'null');
    if (bdSaved && typeof bdSaved.z === 'number') {
      bdView.z = Math.min(GR_ZMAX, Math.max(GR_ZMIN, bdSaved.z));
      bdView.fit = !!bdSaved.fit;
    }
  } catch (e) { /* storage unavailable: defaults */ }
  function bdSaveView() {
    try { localStorage.setItem('godgpt.board.view', JSON.stringify(bdView)); } catch (e) { /* ignore */ }
  }
  var bdBar = el('div', 'bdbar');
  bdBar.setAttribute('role', 'toolbar');
  bdBar.setAttribute('aria-label', 'agent map view');
  function bdBarBtn(text, label, fn) {
    var b = el('button', 'hbtn', text);
    b.title = label;
    b.setAttribute('aria-label', label);
    b.addEventListener('click', fn);
    bdBar.appendChild(b);
    return b;
  }
  bdBarBtn('\u2212', 'zoom out (Ctrl+wheel)', function () { bdSetZoom(bdView.z / 1.2); });
  var bdZoomPct = bdBarBtn('100%', 'zoom 100%', function () { bdSetZoom(1); });
  bdZoomPct.classList.add('bdzoompct');
  bdZoomPct.title = 'zoom level \u2014 click for 100%';
  bdBarBtn('+', 'zoom in (Ctrl+wheel)', function () { bdSetZoom(bdView.z * 1.2); });
  var bdFitBtn = bdBarBtn('fit', BD_FIT_TIP, function () {
    bdView.fit = !bdView.fit;
    bdSaveView();
    // re-layout: fit picks the layout (top-down / left-to-right) that needs
    // the least scrolling; at the readable floor, land on the live work
    bdRenderNow();
    if (bdView.fit && bdFitClamped) { bdLocate(false); }
  });
  bdFitBtn.setAttribute('aria-label', 'fit map to pane (min ' + Math.round(BD_FIT_MIN * 100) + '%)');
  bdFitBtn.setAttribute('aria-pressed', 'false');
  bdBarBtn('\u25CE locate', 'scroll the running agent into view (press again for the next one)', function () { bdLocate(true); });
  boardPage.insertBefore(bdBar, bdGraph);
  bdGraph.setAttribute('role', 'group');
  bdGraph.setAttribute('aria-label', 'agent map: arrow keys move between agents, Enter opens a transcript');

  // persistent canvas: sizer (scroll extent = layout size x zoom) > canvas
  // (layout coordinates, scaled as a whole) > svg edges + lane labels + chips
  var NS = 'http://www.w3.org/2000/svg';
  var bdSizer = el('div', 'bdsizer');
  var bdCanvas = el('div', 'bdcanvas');
  var bdSvg = document.createElementNS(NS, 'svg');
  bdSvg.setAttribute('class', 'bdedges');
  (function () {
    var defs = document.createElementNS(NS, 'defs');
    var mk = document.createElementNS(NS, 'marker');
    mk.setAttribute('id', 'bdarrow');
    mk.setAttribute('viewBox', '0 0 8 8');
    mk.setAttribute('refX', '7'); mk.setAttribute('refY', '4');
    mk.setAttribute('markerWidth', '6'); mk.setAttribute('markerHeight', '6');
    mk.setAttribute('orient', 'auto-start-reverse');
    var tri = document.createElementNS(NS, 'path');
    tri.setAttribute('d', 'M0 0 L8 4 L0 8 Z');
    tri.setAttribute('class', 'bdarrowhead');
    mk.appendChild(tri); defs.appendChild(mk); bdSvg.appendChild(defs);
  })();
  var bdEdgeG = document.createElementNS(NS, 'g');
  bdSvg.appendChild(bdEdgeG);
  var bdLabs = el('div', 'bdlabs');
  bdCanvas.appendChild(bdSvg);
  bdCanvas.appendChild(bdLabs);
  bdSizer.appendChild(bdCanvas);
  var bdGraphEmpty = el('div', 'emptyhint',
    'no agents yet \u2014 when the model delegates with the task tool, each worker appears here wired to whoever dispatched it; click one for its transcript');
  var bdChips = {}, bdOrder = [], bdEdges = {}, bdSig = '';
  var bdW = 0, bdH = 0, bdShownZ = 1, bdFitClamped = false;
  // extra scroll room past the map's far edge that locate asked for (so a chip
  // near the end can still sit BD_LOC_M from the near edge); dropped on the
  // next zoom or layout change
  var bdSlackX = 0, bdSlackY = 0;
  var bdLocatedFor = null, bdLocIdx = 0, bdFocusKey = null, bdRaf = 0;

  // live updates arrive in bursts (SSE upserts, polls): one paint per frame
  function renderBoardGraph() {
    if (bdRaf) { return; }
    var run = function () { bdRaf = 0; bdRenderNow(); };
    bdRaf = window.requestAnimationFrame ? window.requestAnimationFrame(run) : setTimeout(run, 16);
  }
  function bdRenderNow() {
    if (bdMode !== 'graph') { return; }
    var recs = graphAgents();
    // hand-offs relevant to THIS view: in all-chats mode every pair counts;
    // in this-chat mode only the ones touching the chat we are looking at
    var links = [];
    Object.keys(bdLinks).forEach(function (k) {
      var L = bdLinks[k];
      if (bdAll || L.from === state.chat || L.to === state.chat) { links.push(L); }
    });
    if (!recs.length && !links.length) {
      if (bdSizer.parentNode) { bdSizer.parentNode.removeChild(bdSizer); }
      if (bdGraphEmpty.parentNode !== bdGraph) { clear(bdGraph); bdGraph.appendChild(bdGraphEmpty); }
      return;
    }
    if (bdSizer.parentNode !== bdGraph) {
      // first paint of this view, or media.js wiped the pane on a chat switch:
      // re-attach the canvas and allow one auto-locate again
      clear(bdGraph);
      bdGraph.appendChild(bdSizer);
      bdLocatedFor = null;
    }
    // key by chat + id: in all-chats mode two chats can both own a '#1'
    function key(chat, id) { return (bdAll ? String(chat || '') + '/' : '') + String(id); }
    var byKey = {}, kids = {}, roots = [];
    recs.forEach(function (r) { byKey[key(r.chat, r.id)] = r; });
    // chat<->chat edges attach to each chat's MAIN node; if that chat has no
    // main record in this view (never ran, or the other chat in this-chat
    // mode), add a ghost main node so the arrow has somewhere to land.
    function mainKeyFor(cid) {
      if (bdAll) { return key(cid, 'main'); }
      if (cid === state.chat) { return key('', 'main'); }
      return key(cid, 'ghost:' + cid);   // key() ignores .chat in this mode
    }
    links.forEach(function (L) {
      [L.from, L.to].forEach(function (cid) {
        var k = mainKeyFor(cid);
        if (byKey[k]) { return; }
        var g = { id: (bdAll || cid === state.chat) ? 'main' : 'ghost:' + cid,
                  chat: cid, parent: null, role: 'main', status: 'idle',
                  ghost: true, label: '' };
        byKey[k] = g; recs.push(g);
      });
    });
    recs.forEach(function (r) {
      var pk = isMainRec(r) ? null : key(r.chat, r.parent);
      if (pk !== null && byKey[pk] && pk !== key(r.chat, r.id)) { (kids[pk] = kids[pk] || []).push(r); }
      else { roots.push(r); }   // main, or an orphan whose parent we never saw
    });
    function order(a, b) {
      var am = isMainRec(a), bm = isMainRec(b);
      if (am !== bm) { return am ? -1 : 1; }
      var c = String(a.chat || '').localeCompare(String(b.chat || ''));
      return c || String(a.id).localeCompare(String(b.id), undefined, { numeric: true });
    }
    var nodes = [], seen = {}, leafCursor = 0, nodeOf = {};
    // tidy tree in slot units: a leaf takes the next slot, a parent centers
    // over its children; subtrees never overlap because slots are handed out
    // in DFS order. Returns this node's slot (null if already placed).
    function place(r, depth, parentIdx) {
      var k = key(r.chat, r.id);
      if (seen[k]) { return null; }   // bad data with a parent cycle must not hang the tab
      seen[k] = 1;
      var idx = nodes.length;
      nodeOf[k] = idx;
      var me = { r: r, k: k, depth: depth, parent: parentIdx, s: 0, x: 0, y: 0 };
      nodes.push(me);
      var ss = [];
      (kids[k] || []).sort(order).forEach(function (c) {
        var s = place(c, depth + 1, idx);
        if (s !== null) { ss.push(s); }
      });
      if (ss.length) { me.s = (ss[0] + ss[ss.length - 1]) / 2; }
      else { me.s = leafCursor; leafCursor++; }
      return me.s;
    }
    roots.sort(order).forEach(function (r) { place(r, 0, -1); });
    recs.sort(order).forEach(function (r) { place(r, 0, -1); });   // cycle members
    var maxDepth = 0;
    nodes.forEach(function (p) { if (p.depth > maxDepth) { maxDepth = p.depth; } });
    var gw = bdGraph.clientWidth, gh = bdGraph.clientHeight;
    var tbW = GR_PAD * 2 + leafCursor * (GR_W + GR_GAP) - GR_GAP;
    var lrW = GR_PAD * 2 + maxDepth * GR_LR_COL + GR_W;
    // left-to-right only when top-down overflows the pane sideways, LR is
    // really narrower, the pane is not a wide strip, and no hand-off lanes
    // (those run under a top-down tree)
    var tbH = GR_PAD * 2 + maxDepth * GR_ROW + GR_H;
    var lrH = GR_PAD * 2 + (leafCursor - 1) * GR_LR_ROW + GR_H;
    var lr = !links.length && gw > 0 && tbW > gw && lrW < tbW && gh >= gw * 0.6;
    if (bdView.fit && !links.length && gw > 0) {
      // fit: the layout that fits at the larger zoom; when both would need
      // less than the readable floor, the one that scrolls least at the floor
      var zt = bdFitZ(tbW, tbH), zl = bdFitZ(lrW, lrH);
      lr = (zt < BD_FIT_MIN && zl < BD_FIT_MIN) ? bdOver(lrW, lrH) < bdOver(tbW, tbH) : zl > zt;
    }
    var W = lr ? lrW : tbW;
    var H = lr ? lrH : tbH;
    nodes.forEach(function (p) {
      p.x = Math.round(lr ? GR_PAD + p.depth * GR_LR_COL : GR_PAD + p.s * (GR_W + GR_GAP));
      p.y = Math.round(lr ? GR_PAD + p.s * GR_LR_ROW : GR_PAD + p.depth * GR_ROW);
    });
    // edges and lanes are rebuilt only when the layout itself changed
    var sig = (lr ? 'lr' : 'tb') + W + 'x' + H + '|' +
      nodes.map(function (p) { return p.k + '@' + p.x + ',' + p.y + '<' + p.parent; }).join(';') + '|' +
      links.map(function (L) { return L.from + '>' + L.to + ':' + L.text; }).join(';');
    if (sig !== bdSig) {
      bdSig = sig;
      bdEdgeG.textContent = '';
      clear(bdLabs);
      bdEdges = {};
      nodes.forEach(function (p) {
        if (p.parent < 0) { return; }
        var pp = nodes[p.parent], d;
        if (lr) {
          // parent's right-middle across into this chip's left-middle
          var x0 = pp.x + GR_W, y0 = pp.y + GR_H / 2, x1 = p.x, y1 = p.y + GR_H / 2, mx = (x0 + x1) / 2;
          d = 'M' + x0 + ' ' + y0 + ' C' + mx + ' ' + y0 + ' ' + mx + ' ' + y1 + ' ' + x1 + ' ' + y1;
        } else {
          // parent's bottom-center down into this chip's top-center
          var tx0 = pp.x + GR_W / 2, ty0 = pp.y + GR_H, tx1 = p.x + GR_W / 2, ty1 = p.y, my = (ty0 + ty1) / 2;
          d = 'M' + tx0 + ' ' + ty0 + ' C' + tx0 + ' ' + my + ' ' + tx1 + ' ' + my + ' ' + tx1 + ' ' + ty1;
        }
        var path = document.createElementNS(NS, 'path');
        path.setAttribute('d', d);
        bdEdgeG.appendChild(path);
        bdEdges[p.k] = path;
      });
      // Every hand-off gets its OWN lane below the deepest chip row: a U-curve
      // out of the sender's bottom, flat under everything, arrow up into the
      // receiver's bottom, and its label centred under that lane. Lanes are
      // stacked bands, so labels can never touch a chip or each other.
      var lane = 0;
      var bottom = GR_PAD + maxDepth * GR_ROW + GR_H;
      links.forEach(function (L) {
        var ai = nodeOf[mainKeyFor(L.from)], bi = nodeOf[mainKeyFor(L.to)];
        if (ai === undefined || bi === undefined || ai === bi) { return; }
        var pa = nodes[ai], pb = nodes[bi];
        var bx0 = pa.x + GR_W / 2, bx1 = pb.x + GR_W / 2;
        var dip = bottom + 20 + lane * 34;
        lane++;
        var path = document.createElementNS(NS, 'path');
        path.setAttribute('d', 'M' + bx0 + ' ' + (pa.y + GR_H) +
          ' C' + bx0 + ' ' + dip + ' ' + bx1 + ' ' + dip + ' ' + bx1 + ' ' + (pb.y + GR_H - 2));
        path.setAttribute('class', 'bdedge bd-link');
        path.setAttribute('marker-end', 'url(#bdarrow)');
        bdEdgeG.appendChild(path);
        var lab = el('div', 'bdlinklab');
        var txt = String(L.text || '');
        lab.textContent = txt.length > 46 ? txt.slice(0, 46) + '\u2026' : txt;
        lab.title = L.from + ' \u2192 ' + L.to + ': ' + txt;
        lab.style.width = GR_W + 'px';
        lab.style.left = Math.round(Math.min(Math.max((bx0 + bx1) / 2 - GR_W / 2, GR_PAD),
          Math.max(GR_PAD, W - GR_W - GR_PAD))) + 'px';
        lab.style.top = Math.round(dip + 3) + 'px';
        bdLabs.appendChild(lab);
      });
      if (lane) { H = bottom + 20 + (lane - 1) * 34 + 34; }
      bdSvg.setAttribute('width', String(W));
      bdSvg.setAttribute('height', String(H));
      bdCanvas.style.width = W + 'px';
      bdCanvas.style.height = H + 'px';
      bdW = W; bdH = H;
      bdSlackX = bdSlackY = 0;
    }
    // statuses change without moving anything: recolour edges in place
    nodes.forEach(function (p) {
      var e = bdEdges[p.k];
      if (!e) { return; }
      var c = 'bdedge st-' + (p.r.status || 'idle');
      if (e.getAttribute('class') !== c) { e.setAttribute('class', c); }
    });
    // chips: reuse by key, patch in place, drop the stale ones
    var live = {};
    bdOrder = nodes.map(function (p) { return p.k; });
    nodes.forEach(function (p) {
      live[p.k] = 1;
      var n = bdChips[p.k];
      if (!n) {
        n = el('button', 'bdnode');
        n.tabIndex = -1;
        n.setAttribute('data-key', p.k);
        n.style.width = GR_W + 'px';
        n.addEventListener('click', bdChipClick);
        n.addEventListener('focus', bdChipFocus);
        bdChips[p.k] = n;
        bdCanvas.appendChild(n);
      }
      n._rec = p.r;
      n._x = p.x; n._y = p.y;
      n._pk = p.parent >= 0 ? nodes[p.parent].k : null;   // locate walks up to main
      var left = p.x + 'px', top = p.y + 'px';
      if (n.style.left !== left) { n.style.left = left; }
      if (n.style.top !== top) { n.style.top = top; }
      bdPaintChip(n, p.r);
    });
    Object.keys(bdChips).forEach(function (k) {
      if (live[k]) { return; }
      var n = bdChips[k];
      if (n.parentNode) { n.parentNode.removeChild(n); }
      delete bdChips[k];
    });
    bdRove(bdChips[bdFocusKey] || bdChips[bdOrder[0]]);
    if (bdView.fit) { bdApplyFit(); } else { bdApplyZoom(); }
    // land on the live work ONCE per view; afterwards the reader owns the scroll
    var locKey = String(state.chat) + '|' + bdAll;
    var anyRun = nodes.some(function (p) { return p.r.status === 'running'; });
    if (bdLocatedFor !== locKey && gw > 0 && (anyRun || nodes.length > 1)) {
      bdLocatedFor = locKey;
      if (!bdView.fit || bdFitClamped) { bdLocate(false); }
    }
  }
  // one chip = two lines: [status glyph] #id ROLE ...model / action-or-task ... steps·tokens
  function bdPaintChip(n, r) {
    var main = isMainRec(r), st = r.status || 'idle', S = bdStatus(st);
    var cls = 'bdnode st-' + st + (main ? ' main' : '') + (r.ghost ? ' ghost' : '') +
      (n.classList.contains('bdhit') ? ' bdhit' : '');
    if (n.className !== cls) { n.className = cls; }   // same string: the pulse keeps running
    var idTxt = main ? (r.ghost ? String(r.chat || 'chat') : 'main') : '#' + r.id;
    // chat tag: skip it when the chip already says the same thing
    var chatTag = (bdAll && r.chat && !(main && (r.ghost || String(r.chat) === 'main'))) ? String(r.chat) : '';
    // the job title (researcher, tester…) as the Agents tab and the strip show
    // it — r.role is the model slot ('worker') that every worker shares
    var role = main ? '' : String(r.job || r.role || '');
    var model = r.model ? String(r.model) : '';
    var task = String(r.label || (main && !r.ghost ? 'orchestrator' : '')).replace(/\s+/g, ' ').trim();
    var doing = r.doing && (st === 'running' || st === 'idle') ? String(r.doing).replace(/\s+/g, ' ').trim() : '';
    // not running and finished with a result (agents.js agOutcome): line 2 says how it ended
    var outc = (doing || st === 'running' || r.ghost) ? null : agOutcome(r);
    var line2 = doing || (outc ? (outc.ok ? '\u2713 ' : '\u2716 ') + outc.text : '') || task || (r.ghost ? 'chat hand-off' : '');
    var meta = [];
    if (r.steps) { meta.push(r.steps + 'st'); }
    if (r.tokens) { meta.push(bdK(r.tokens)); }
    meta = meta.join(' \u00B7 ');
    var elx = r.ghost ? null : agElapsed(r);
    var durTxt = elx && !elx.live ? fmtDur(elx.ms) : '';
    var sig = [st, idTxt, chatTag, role, model, line2, doing ? 1 : 0, meta, task, r.ghost ? 1 : 0,
      r.started, r.ended].join('\u0001');
    if (n._sig === sig) { return; }
    n._sig = sig;
    clear(n);
    var l1 = el('span', 'bdnl1');
    var ic = el('span', 'bdnic', S.icon);
    ic.setAttribute('aria-hidden', 'true');
    l1.appendChild(ic);
    l1.appendChild(el('span', 'bdnid', idTxt));
    if (chatTag) { l1.appendChild(el('span', 'bdchat', chatTag)); }
    if (role) { l1.appendChild(el('span', 'bdnrole', role)); }
    if (model) { l1.appendChild(el('span', 'bdnmodel', model)); }
    var l2 = el('span', 'bdnl2');
    // while running, line 2 is what it is doing right now; otherwise its task
    if (line2) {
      var labEl = el('span', doing ? 'bdnlab bdndoing' : (outc ? 'bdnlab bdnres ' + (outc.ok ? 'ok' : 'bad') : 'bdnlab'),
        (doing ? '\u21B3 ' : '') + line2);
      // the chip truncates with an ellipsis: the native tooltip keeps the
      // untruncated text reachable without widening the node
      labEl.title = line2;
      l2.appendChild(labEl);
    }
    // elapsed rides inside the meta span: live ticks in place (agents.js agTick)
    var els = r.ghost ? null : agElapsedSpan('bdnel', r);
    if (meta || els) {
      var ms = el('span', 'bdnmeta', meta);
      if (els) { if (meta) { ms.appendChild(document.createTextNode(' \u00B7 ')); } ms.appendChild(els); }
      l2.appendChild(ms);
    }
    n.appendChild(l1);
    n.appendChild(l2);
    var who = main ? (r.ghost ? 'chat ' + r.chat + ' (hand-off)' : 'main agent') : 'agent #' + r.id + (role ? ' ' + role : '');
    var desc = who + (chatTag ? ' in chat ' + chatTag : '') + ', ' + S.word + (durTxt ? ' in ' + durTxt : '') +
      (model ? ', model ' + model : '') + (r.steps ? ', ' + r.steps + (r.steps === 1 ? ' step' : ' steps') : '') +
      (r.tokens ? ', ' + r.tokens + ' tokens' : '') + (task ? '. Task: ' + task : '') + (doing ? '. Now: ' + doing : '') +
      (outc ? '. Result: ' + outc.text : '');
    n.setAttribute('aria-label', desc + (r.ghost ? '' : '. Enter opens its transcript'));
    n.title = desc + (r.ghost ? '' : '\n\u2014 click for its transcript');
  }
  function bdChipClick() {
    var r = this._rec;
    if (!r || r.ghost) { return; }
    showTab('agents');
    openTranscript(String(r.id), r.chat);   // ids collide across chats
  }
  // roving tabindex: the map is ONE tab stop; arrows move inside it
  function bdChipFocus() { bdFocusKey = this.getAttribute('data-key'); bdRove(this); }
  function bdRove(n) {
    if (!n) { return; }
    Object.keys(bdChips).forEach(function (k) {
      var c = bdChips[k], t = c === n ? 0 : -1;
      if (c.tabIndex !== t) { c.tabIndex = t; }
    });
  }
  bdGraph.addEventListener('keydown', function (e) {
    var cur = document.activeElement;
    if (!cur || !cur.classList || !cur.classList.contains('bdnode')) { return; }
    var dir = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[e.key];
    var next = null;
    if (dir) {
      // spatial: nearest chip in that direction, straight lines preferred
      var best = Infinity;
      Object.keys(bdChips).forEach(function (k) {
        var c = bdChips[k];
        if (c === cur) { return; }
        var dx = c._x - cur._x, dy = c._y - cur._y;
        var along = dx * dir[0] + dy * dir[1];
        if (along <= 0) { return; }
        var score = along + 2 * Math.abs(dx * dir[1] + dy * dir[0]);
        if (score < best) { best = score; next = c; }
      });
    } else if (e.key === 'Home') { next = bdChips[bdOrder[0]]; }
    else if (e.key === 'End') { next = bdChips[bdOrder[bdOrder.length - 1]]; }
    if (next) { e.preventDefault(); next.focus(); }
  });
  function bdClampZ(z) { return Math.min(GR_ZMAX, Math.max(GR_ZMIN, z)); }
  // apply bdView.z, keeping the layout point under (ax, ay) where it was
  function bdApplyZoom(ax, ay) {
    var g = bdGraph, z = bdView.z, old = bdShownZ;
    if (ax === undefined) { ax = g.clientWidth / 2; ay = g.clientHeight / 2; }
    var lx = (g.scrollLeft + ax) / old, ly = (g.scrollTop + ay) / old;
    if (old !== z) { bdSlackX = bdSlackY = 0; }
    bdCanvas.style.transform = z === 1 ? '' : 'scale(' + z + ')';
    bdSizer.style.width = (Math.ceil(bdW * z) + bdSlackX) + 'px';
    bdSizer.style.height = (Math.ceil(bdH * z) + bdSlackY) + 'px';
    bdShownZ = z;
    if (old !== z) { g.scrollLeft = lx * z - ax; g.scrollTop = ly * z - ay; }
    var pct = Math.round(z * 100) + '%';
    if (bdZoomPct.textContent !== pct) {
      bdZoomPct.textContent = pct;
      bdZoomPct.setAttribute('aria-label', 'zoom ' + pct + ', click for 100%');
    }
    bdFitBtn.classList.toggle('on', bdView.fit);
    bdFitBtn.setAttribute('aria-pressed', bdView.fit ? 'true' : 'false');
    var fitTip = bdView.fit && bdFitClamped ? BD_FIT_TIP_MIN : BD_FIT_TIP;
    if (bdFitBtn.title !== fitTip) { bdFitBtn.title = fitTip; }
  }
  function bdSetZoom(z, ax, ay) {
    bdView.fit = false;   // a manual zoom ends fit mode
    bdView.z = bdClampZ(z);
    bdSaveView();
    bdApplyZoom(ax, ay);
  }
  // zoom that fits a W x H layout into the pane (capped at 100%)
  function bdFitZ(W, H) {
    return Math.min(1, (bdGraph.clientWidth - 2) / W, (bdGraph.clientHeight - 6) / H);
  }
  // scrolling a W x H layout needs at the readable fit floor (px, both axes)
  function bdOver(W, H) {
    return Math.max(0, W * BD_FIT_MIN - (bdGraph.clientWidth - 2)) +
      Math.max(0, H * BD_FIT_MIN - (bdGraph.clientHeight - 6));
  }
  function bdApplyFit() {
    var g = bdGraph;
    if (!bdW || !g.clientWidth) { bdApplyZoom(); return; }
    var z = bdFitZ(bdW, bdH);
    bdFitClamped = z < BD_FIT_MIN;   // too big to fit readably: floor + scroll
    bdView.z = bdClampZ(Math.max(z, BD_FIT_MIN));
    bdApplyZoom(0, 0);
  }
  bdGraph.addEventListener('wheel', function (e) {
    if (!e.ctrlKey || bdMode !== 'graph') { return; }
    e.preventDefault();
    var rc = bdGraph.getBoundingClientRect();
    bdSetZoom(bdView.z * (e.deltaY < 0 ? 1.1 : 1 / 1.1), e.clientX - rc.left, e.clientY - rc.top);
  }, { passive: false });
  // One scroll axis for bdReveal. spans = [lo, hi] in scroll px: [0] the
  // target, then its parent, grandparent ... main. Whole chain fits -> target
  // as central as the chain allows; else the longest chain tail that fits
  // starts BD_LOC_M from the near edge (just the target: its incoming edge
  // shows in the margin). A chain chip straddling the near edge is shown
  // whole or pushed out when the target can stay in view.
  var BD_LOC_M = 24;
  function bdAxis(spans, view) {
    var m = BD_LOC_M, t = spans[0], lo = t[0], hi = t[1], fitN = 1, s, i;
    for (i = 1; i < spans.length; i++) {
      var nlo = Math.min(lo, spans[i][0]), nhi = Math.max(hi, spans[i][1]);
      if (nhi - nlo + 2 * m > view) { break; }
      lo = nlo; hi = nhi; fitN = i + 1;
    }
    if (fitN === spans.length) {
      s = (t[0] + t[1]) / 2 - view / 2;
      s = Math.min(Math.max(s, hi + m - view), lo - m);
    } else {
      s = lo - m;
    }
    function keeps(v) { return t[0] >= v && t[1] <= v + view; }
    for (i = fitN; i < spans.length; i++) {
      var c = spans[i];
      if (c[0] < s && c[1] > s) {
        if (keeps(c[0] - 8)) { s = c[0] - 8; } else if (keeps(c[1] + 4)) { s = c[1] + 4; }
      }
    }
    return Math.max(0, Math.round(s));
  }
  // scroll a chip (and its parent chain up to main, when it fits) into view
  function bdReveal(n) {
    var g = bdGraph, z = bdShownZ, xs = [], ys = [], c = n, guard = 0;
    var pt = parseFloat(getComputedStyle(g).paddingTop) || 0;
    while (c && guard++ < 64) {
      xs.push([c._x * z, (c._x + GR_W) * z]);
      ys.push([pt + c._y * z, pt + (c._y + GR_H) * z]);
      c = c._pk ? bdChips[c._pk] : null;
    }
    var sx = bdAxis(xs, g.clientWidth), sy = bdAxis(ys, g.clientHeight);
    // a chip near the far end may need scroll room past the map: grow the
    // sizer rather than let the browser clamp the scroll, which would leave
    // the chips on the near side half-clipped
    var wz = Math.ceil(bdW * z), hz = Math.ceil(bdH * z);
    var nx = Math.max(0, Math.ceil(sx + g.clientWidth - wz)), ny = Math.max(0, Math.ceil(sy + g.clientHeight - pt - hz));
    if (nx !== bdSlackX || ny !== bdSlackY) {
      bdSlackX = nx; bdSlackY = ny;
      bdSizer.style.width = (wz + nx) + 'px';
      bdSizer.style.height = (hz + ny) + 'px';
    }
    g.scrollLeft = sx;
    g.scrollTop = sy;
  }
  // running workers first (that is where the work is), main last; nothing
  // running -> main. A user press cycles through them.
  function bdLocate(user) {
    var run = [], mainChip = null;
    bdOrder.forEach(function (k) {
      var c = bdChips[k];
      if (!c || !c._rec || c._rec.status !== 'running') { return; }
      if (isMainRec(c._rec)) { mainChip = mainChip || c; } else { run.push(c); }
    });
    if (mainChip) { run.push(mainChip); }
    if (!run.length && bdChips[bdOrder[0]]) { run.push(bdChips[bdOrder[0]]); }
    if (!run.length) { return; }
    var n = run[user ? bdLocIdx++ % run.length : 0];
    bdReveal(n);
    if (user) {
      n.focus({ preventScroll: true });
      n.classList.add('bdhit');
      setTimeout(function () { n.classList.remove('bdhit'); }, 1200);
    }
  }
  // pane resized (sidebar drag, tab shown): re-fit / re-choose the layout
  if (window.ResizeObserver) {
    var bdSeenSize = '';
    new ResizeObserver(function () {
      var s = bdGraph.clientWidth + 'x' + bdGraph.clientHeight;
      if (s === bdSeenSize || !bdGraph.clientWidth) { return; }
      bdSeenSize = s;
      renderBoardGraph();
    }).observe(bdGraph);
  }
  function fetchGraphAll() {
    fetch(API + '/api/agents?session=all')
      .then(function (r) { return r.ok ? r.json() : { agents: [] }; })
      .then(function (d) { bdAllAgents = d.agents || []; renderBoardGraph(); })
      .catch(function () { /* offline: keep the last snapshot */ });
  }
  // agents changed (SSE upsert / fetchAgents): repaint the graph if it is up.
  // All-chats mode re-snapshots, debounced — the SSE only carries this chat.
  function boardAgentsChanged() {
    if (bdMode !== 'graph' || state.tab !== 'board') { return; }
    if (!bdAll) { renderBoardGraph(); return; }
    if (bdAllTimer) { return; }
    bdAllTimer = setTimeout(function () { bdAllTimer = 0; fetchGraphAll(); }, 1500);
  }
  function boardGraphRefresh() {
    if (bdMode !== 'graph') { return; }
    bdRenderNow();   // what we already have, at once
    if (bdAll) { fetchGraphAll(); } else { fetchAgents(); }
  }
  bdGraphBtn.addEventListener('click', function () {
    bdMode = bdMode === 'graph' ? 'feed' : 'graph';
    var g = bdMode === 'graph';
    bdGraphBtn.classList.toggle('on', g);
    bdList.style.display = g ? 'none' : '';
    bdGraph.style.display = g ? '' : 'none';
    bdBar.style.display = g ? '' : 'none';
    bdClear.disabled = g;   // the graph is live state, not a log to clear
    boardGraphRefresh();
  });
  bdAllBtn.addEventListener('click', function () {
    bdAll = !bdAll;
    bdAllBtn.classList.toggle('on', bdAll);
    bdHint.textContent = bdAll ? 'every chat\u2019s hand-offs, merged \u2014 each row tagged with its chat' : BD_HINT_CHAT;
    fetchBoard();
    boardGraphRefresh();
  });
  // No SSE covers the board reliably (the live stream is per-chat and its
  // queue can evict rows): while the Board tab is open, poll /api/board so a
  // PARALLEL chat's work shows up within a few seconds in all-mode, and rows
  // lost to eviction come back in this-chat mode too.
  setInterval(function () {
    if (state.tab !== 'board' || document.hidden) { return; }
    if (bdMode !== 'graph') { fetchBoard(true); }   // the feed list is hidden in graph view
    if (!bdAll) { bdPruneLinks(); }
    boardGraphRefresh();
  }, 4000);
