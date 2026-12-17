/* GodGPT2 chat webview — ragtab.js. RAG page skeleton + RAG tab (sources, rebuild, test query).
 * Plain classic script (no build step): top-level vars/functions are globals
 * shared with the other webview/*.js files, loaded in order after md.js. */
'use strict';

  // ---- rag page skeleton (built once, filled from /api/rag) ----
  function ragSection(title) {
    var s = el('div', 'ragsec');
    s.appendChild(el('div', 'ragtitle', title));
    ragPage.appendChild(s);
    return s;
  }
  var ragStats = ragSection('status');
  var ragStatsBody = el('div', 'ragbody');
  ragStats.appendChild(ragStatsBody);

  var ragSrc = ragSection('sources — what the agent may retrieve');
  var ragSrcBody = el('div', 'ragbody');
  ragSrc.appendChild(ragSrcBody);
  var addRow = el('div', 'ragadd');
  var srcPath = el('input'); srcPath.placeholder = 'path relative to project root, e.g. docs or api/openapi.yaml';
  var srcGlob = el('input'); srcGlob.placeholder = '*.md (optional)'; srcGlob.style.width = '90px';
  var addBtn = el('button', 'hbtn', 'add & index');
  addRow.appendChild(srcPath); addRow.appendChild(srcGlob); addRow.appendChild(addBtn);
  ragSrc.appendChild(addRow);

  var ragEmb = ragSection('embedding model — finds text by meaning, not only by words');
  var embInfo = el('div', 'ragmeta'); embInfo.style.whiteSpace = 'normal';
  ragEmb.appendChild(embInfo);
  var embSrv = el('div', 'ragadd');
  var embUrl = el('input'); embUrl.placeholder = 'embeddings server (empty: find Ollama, else the chat server)';
  var embKey = el('input'); embKey.type = 'password'; embKey.placeholder = 'API key (if needed)'; embKey.autocomplete = 'off';
  var embList = el('button', 'hbtn', 'list models');
  embSrv.appendChild(embUrl); embSrv.appendChild(embKey); embSrv.appendChild(embList);
  ragEmb.appendChild(embSrv);
  var embPick = el('div', 'ragadd');
  var embSel = el('select', 'setin');
  var embName = el('input'); embName.placeholder = 'model id';
  var embUse = el('button', 'hbtn', 'use');
  embPick.appendChild(embSel); embPick.appendChild(embName); embPick.appendChild(embUse);
  ragEmb.appendChild(embPick);
  embUrl.setAttribute('aria-label', 'embeddings server');
  embSel.setAttribute('aria-label', 'embedding model');

  var ragRun = el('div', 'ragsec');
  var rebuildBtn = el('button', 'hbtn', 'rebuild index');
  var ragRunLine = el('span', 'ragrun', '');
  ragRun.appendChild(rebuildBtn); ragRun.appendChild(ragRunLine);
  ragPage.appendChild(ragRun);

  var ragTest = ragSection('search test');
  var tRow = el('div', 'ragadd');
  var tQ = el('input'); tQ.placeholder = 'what to retrieve…';
  var tBtn = el('button', 'hbtn', 'search');
  tRow.appendChild(tQ); tRow.appendChild(tBtn);
  ragTest.appendChild(tRow);
  var tOut = el('div', 'ragbody');
  ragTest.appendChild(tOut);

  // ---------- RAG tab ----------
  function ragFetch() {
    clear(ragStatsBody);
    ragStatsBody.appendChild(el('span', 'dim', 'loading index status…'));
    fetch(API + '/api/rag').then(function (r) {
      if (!r.ok) { throw new Error('HTTP ' + r.status); }
      return r.json();
    }).then(function (s) { state.rag = s; renderRag(); })
      .catch(function () {
        clear(ragStatsBody);
        ragStatsBody.appendChild(el('span', 'dim', 'this server has no /api/rag (old server? restart it)'));
      });
  }
  function renderRag() {
    var s = state.rag || {};
    clear(ragStatsBody);
    ragStatsBody.appendChild(el('span', undefined,
      (s.chunks || 0) + ' chunks · ' + (s.files || 0) + ' files · rank: ' +
      (s.embed ? 'BM25 + embeddings' : 'BM25 (FTS5)')));
    renderEmbed(s);
    if (s.embed_error) { ragStatsBody.appendChild(el('span', 'ragwarn', ' · ' + s.embed_error)); }
    clear(ragSrcBody);
    if (!(s.sources || []).length) {
      ragSrcBody.appendChild(el('div', 'dim', 'nothing indexed yet — add a folder of docs/notes/code below'));
    }
    (s.sources || []).forEach(function (src) {
      var r = el('div', 'ragsrc');
      r.appendChild(el('span', 'ragpath', src.path + (src.glob ? '  (' + src.glob + ')' : '')));
      r.appendChild(el('span', 'ragmeta', src.files + ' files · ' + src.chunks + ' chunks' +
        (src.exists ? '' : ' · MISSING')));
      var rm = el('button', 'hbtn', 'remove');
      rm.addEventListener('click', function () { ragAction('remove', { path: src.path }); });
      r.appendChild(rm);
      ragSrcBody.appendChild(r);
    });
  }
  // ---- embedding model picker ----
  var EMB_OTHER = '\u0000other';      // "type a name": no server has a model called this
  var EMB_IN = '\u0000in:', EMB_GET = '\u0000get:';     // built-in model / Ollama can download it
  var embModels = null;               // last answer of embed_models
  var embTimer = 0;
  function embOptions(want) {
    clear(embSel);
    function opt(parent, value, text) {
      var o = el('option', undefined, text); o.value = value; parent.appendChild(o);
    }
    function group(label) { var g = el('optgroup'); g.label = label; embSel.appendChild(g); return g; }
    opt(embSel, '', 'off (BM25 only)');
    var own = (state.rag && state.rag.embed_builtin) || [];
    if (own.length) {
      var og = group('built in, no server needed');
      own.forEach(function (m) {
        opt(og, EMB_IN + m.name, m.name + ' — ' + m.about + (m.ready ? '' : ' (download ' + m.mb + ' MB)'));
      });
    }
    var all = (embModels && embModels.models) || [];
    var likely = (embModels && embModels.likely) || [];
    if (want && want.charAt(0) !== '\u0000' && all.indexOf(want) < 0) { opt(embSel, want, want); }
    [['embedding models', likely],
     ['other models on this server', all.filter(function (m) { return likely.indexOf(m) < 0; })]
    ].forEach(function (g) {
      if (!g[1].length) { return; }
      var og = group(g[0]);
      g[1].forEach(function (m) { opt(og, m, m); });
    });
    var miss = (embModels && embModels.missing) || [];
    if (miss.length) {
      var mg = group('download with Ollama');
      miss.forEach(function (m) { opt(mg, EMB_GET + m.name, m.name + ' (' + m.mb + ' MB)'); });
    }
    opt(embSel, EMB_OTHER, 'type a name…');
    embSel.value = want || '';
    if (embSel.selectedIndex < 0) { embSel.value = ''; }      // e.g. just downloaded
    embPicked();
  }
  // what the dropdown means: {model, base_url, get: it has to be downloaded first}
  function embChoice() {
    var v = embSel.value;
    if (v.indexOf(EMB_IN) === 0) {
      var name = v.slice(EMB_IN.length);
      return { model: name, base_url: 'builtin', get: ((state.rag && state.rag.embed_builtin) || [])
        .some(function (m) { return m.name === name && !m.ready; }) };
    }
    var get = v.indexOf(EMB_GET) === 0;
    return { model: get ? v.slice(EMB_GET.length) : v === EMB_OTHER ? embName.value.trim() : v,
      base_url: embUrl.value.trim(), get: get };
  }
  function embPicked() {
    embName.style.display = embSel.value === EMB_OTHER ? '' : 'none';
    embUse.textContent = embChoice().get ? 'download & use' : 'use';
  }
  var embSeen = null;                 // the saved choice the fields were filled from
  function renderEmbed(s) {
    embInfo.textContent = !s.embed ? 'off' :
      s.embed_model + ' · ' + (s.vectors || 0) + '/' + (s.chunks || 0) + ' chunks embedded' +
      (s.cells ? ' · ' + s.cells + ' e-means cells' : '') + (s.embedding ? ' · working…' : '');
    var dl = s.embed_download || {};
    if (dl.active) {
      embInfo.textContent += ' · downloading ' + dl.model + (dl.total ?
        ' ' + Math.floor(100 * dl.done / dl.total) + '% of ' + Math.round(dl.total / 1e6) + ' MB' : '…');
    } else {
      if (dl.error) { embInfo.textContent += ' · download failed: ' + dl.error; }
      if (dl.model && ragRunLine.textContent === 'downloading ' + dl.model) { ragRunLine.textContent = ''; }
    }
    var inside = s.embed_base_url === 'builtin';
    var now = (s.embed_base_url || '') + '\n' + (s.embed_model || '') + '\n' + JSON.stringify(s.embed_builtin || []);
    if (now !== embSeen) {            // a progress refresh must not undo what is being typed
      embSeen = now;
      if (s.embed_base_url && !inside) { embUrl.value = s.embed_base_url; }
      embOptions(s.embed_model ? (inside ? EMB_IN : '') + s.embed_model : '');
    }
    clearTimeout(embTimer);
    if (s.embedding || dl.active) {
      // progress poll: on failure mark the panel stale (never leave the old
      // figures looking live) and keep retrying; on success renderRag repaints
      var poll = function (delay) {
        embTimer = setTimeout(function () {
          if (!ragPage.offsetParent) { return; }      // tab left: opening it fetches again
          fetch(API + '/api/rag').then(function (r) {
            if (!r.ok) { throw new Error('HTTP ' + r.status); }
            return r.json();
          })
            .then(function (d) { state.rag = d; renderRag(); })
            .catch(function (e) {
              embInfo.textContent = 'status poll failed (' + ((e && e.message) || e) +
                ') — the numbers above may be stale';
              poll(4000);
            });
        }, delay);
      };
      poll(2000);
    }
  }
  embSel.addEventListener('change', function () {
    embPicked();
    if (embSel.value === EMB_OTHER) { embName.focus(); }
  });
  embList.addEventListener('click', function () {
    embList.disabled = true;
    ragRunLine.textContent = 'asking the server for its models…';
    post('/api/rag', { action: 'embed_models', base_url: embUrl.value.trim() })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        embModels = d.ok ? d : null;
        if (d.base_url) { embUrl.value = d.base_url; }
        var keep = embSel.value;
        if (d.ok && !keep && (d.likely || []).length) { keep = d.likely[0]; }
        embOptions(d.ok ? keep : EMB_OTHER);      // no list: the name can still be typed
        ragRunLine.textContent = !d.ok ? 'no model list (' + (d.error || '?') + ') — type the model id' :
          d.models.length + ' models' + (d.likely.length ? '' : ', none looks like an embedding model');
      })
      .catch(function (e) { ragRunLine.textContent = 'error: ' + e; })
      .then(function () { embList.disabled = false; });
  });
  embUse.addEventListener('click', function () {
    var c = embChoice(), m = c.model;
    if (embSel.value === EMB_OTHER && !m) { embName.focus(); return; }
    ragAction(c.get ? 'embed_download' : 'embed', { model: m, base_url: c.base_url, api_key: embKey.value }, function (d) {
      if (!d.ok) { return; }
      embKey.value = '';
      clearTimeout(embTimer);         // the background run may not have started yet
      if (m) { embTimer = setTimeout(ragFetch, 1000); }
    });
  });

  // One rag mutation at a time: Enter in srcPath/tQ re-fires .click(), so
  // without this guard two add/rebuild POSTs run concurrently — expensive,
  // and the second ragRunLine clobbers the first. Counter + disabled buttons
  // until the response lands (cleared in both then and catch).
  var ragBusy = 0;
  function ragBusyEnd() {
    ragBusy = Math.max(0, ragBusy - 1);
    addBtn.disabled = rebuildBtn.disabled = embUse.disabled = ragBusy > 0;
  }
  function ragAction(action, extra, done) {
    if (ragBusy) { return false; }   // also covers the per-row remove buttons
    ragBusy++;
    addBtn.disabled = rebuildBtn.disabled = embUse.disabled = true;
    var body = Object.assign({ action: action }, extra || {});
    clear(ragRunLine);
    ragRunLine.textContent = action + '…';
    post('/api/rag', body).then(function (r) { return r.json(); })
      .then(function (d) {
        ragBusyEnd();
        ragRunLine.textContent = d.ok ? (d.result || 'ok') : ('error: ' + (d.error || '?'));
        if (d.status) { state.rag = d.status; renderRag(); } else { ragFetch(); }
        if (done) { done(d); }
      })
      .catch(function (e) { ragBusyEnd(); ragRunLine.textContent = 'error: ' + e; });
    return true;
  }
  addBtn.addEventListener('click', function () {
    var p = srcPath.value.trim();
    if (!p) { return; }
    // only wipe the inputs if the action actually started (busy = dropped)
    if (ragAction('add', { path: p, glob: srcGlob.value.trim() })) {
      srcPath.value = ''; srcGlob.value = '';
    }
  });
  srcPath.addEventListener('keydown', function (e) { if (e.key === 'Enter') { addBtn.click(); } });
  rebuildBtn.addEventListener('click', function () { ragAction('rebuild', {}); });
  tBtn.addEventListener('click', function () {
    if (ragBusy) { return; }   // a mutation is in flight; don't stack a search on it
    var q = tQ.value.trim();
    if (!q) { return; }
    clear(tOut);
    tOut.appendChild(el('div', 'dim', 'searching…'));
    post('/api/rag', { action: 'search', query: q, k: 6 }).then(function (r) { return r.json(); })
      .then(function (d) {
        clear(tOut);
        var hits = d.hits || [];
        if (!hits.length) { tOut.appendChild(el('div', 'dim', 'no hits')); return; }
        hits.forEach(function (h) {
          var e = el('div', 'raghit');
          e.appendChild(el('div', 'raghitp', h.path + ':' + h.start + '-' + h.end +
            '  [' + (h.how || '') + ' ' + h.score + ']'));
          e.appendChild(el('div', 'raghits', h.snippet || ''));
          tOut.appendChild(e);
        });
      })
      .catch(function (e) { clear(tOut); tOut.appendChild(el('div', 'dim', 'error: ' + e)); });
  });
  tQ.addEventListener('keydown', function (e) { if (e.key === 'Enter') { tBtn.click(); } });
