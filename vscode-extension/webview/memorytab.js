/* GodGPT2 chat webview — memorytab.js. Memory page skeleton + Memory tab (entries, self-review feed).
 * Plain classic script (no build step): top-level vars/functions are globals
 * shared with the other webview/*.js files, loaded in order after md.js. */
'use strict';

  // ---- memory page skeleton: what the agent remembers + self-review feed ----
  var memHead = el('div', 'aghead');
  memHead.appendChild(el('span', 'agtitle', 'project memory'));
  var memHint = el('span', 'aghint', 'lessons the agent keeps across sessions — the top ones are injected into every prompt');
  var memRefresh = el('button', 'hbtn', 'refresh');
  memHead.appendChild(memHint);
  memHead.appendChild(el('span', 'spacer'));
  memHead.appendChild(memRefresh);
  var memAddRow = el('div', 'ragadd');
  var memText = el('input'); memText.placeholder = 'add a memory the agent should always know…';
  var memKind = mkSelMem([['fact', 'fact'], ['lesson', 'lesson'], ['skill', 'skill'], ['pref', 'preference']]);
  var memAddBtn = el('button', 'hbtn', 'add');
  memAddRow.appendChild(memText); memAddRow.appendChild(memKind); memAddRow.appendChild(memAddBtn);
  var memInject = el('div', 'meminject');
  var memList = el('div', 'memlist');
  memoryPage.appendChild(memHead);
  memoryPage.appendChild(memAddRow);
  memoryPage.appendChild(memInject);
  memoryPage.appendChild(memList);
  function mkSelMem(opts) {
    var s = el('select', 'setin');
    s.style.width = '110px';
    opts.forEach(function (o) {
      var op = el('option', undefined, o[1]);
      op.value = o[0];
      s.appendChild(op);
    });
    return s;
  }
  memRefresh.addEventListener('click', memFetch);
  memAddBtn.addEventListener('click', function () {
    var t = memText.value.trim();
    if (!t) { return; }
    memAddBtn.disabled = true;   // one add in flight — no double-adds
    post('/api/memory', { action: 'add', text: t, kind: memKind.value }).then(function (r) { return r.json(); })
      .then(function (d) { if (d.ok) { memText.value = ''; memRender(d); } else { toast('memory add failed: ' + (d.error || '?')); } })
      .catch(function () { toast('memory add failed: server error'); })
      .finally(function () { memAddBtn.disabled = false; });
  });
  memText.addEventListener('keydown', function (e) { if (e.key === 'Enter') { memAddBtn.click(); } });

  // ---------- Memory tab ----------
  var MEM_KIND_LABEL = { lesson: 'lesson', fact: 'fact', pref: 'pref', skill: 'skill' };
  function memFetch() {
    fetch(API + '/api/memory').then(function (r) {
      return r.ok ? r.json() : null;
    }).then(function (d) {
      if (!d) {
        clear(memList);
        memList.appendChild(el('div', 'dim', 'this server has no /api/memory — restart it (python -m godgpt --serve)'));
        return;
      }
      memRender(d);
    }).catch(function () {
      clear(memList);
      memList.appendChild(el('div', 'dim', 'cannot reach the server'));
    });
  }
  function memRender(d) {
    var ents = d.entries || [];
    state.mem = ents;
    clear(memList);
    clear(memInject);
    if (d.inject) {
      var det = el('details', 'meminjectdet');
      det.appendChild(el('summary', undefined, 'currently injected into the system prompt'));
      det.appendChild(el('pre', 'meminjectpre', d.inject));
      memInject.appendChild(det);
    }
    if (!ents.length) {
      memList.appendChild(el('div', 'dim',
        'nothing remembered yet — the agent stores lessons with the remember tool, and after troubled runs the self-review reflector writes them automatically'));
      return;
    }
    var order = { lesson: 0, skill: 1, pref: 2, fact: 3 };
    ents.slice().sort(function (a, b) {
      var oa = order[a.kind]; oa = oa === undefined ? 3 : oa;
      var ob = order[b.kind]; ob = ob === undefined ? 3 : ob;
      return oa - ob || b.hits - a.hits || b.created - a.created;
    }).forEach(function (e) {
      var row = el('div', 'memrow');
      row.appendChild(el('span', 'memkind mk-' + e.kind, MEM_KIND_LABEL[e.kind] || e.kind));
      var body = el('div', 'memtext');
      body.appendChild(el('div', undefined, e.text));
      var meta = [];
      if ((e.tags || []).length) { meta.push(e.tags.join(', ')); }
      meta.push('used ' + (e.hits || 0) + '×');
      meta.push(new Date((e.created || 0) * 1000).toLocaleDateString());
      body.appendChild(el('div', 'memmeta', meta.join(' · ')));
      row.appendChild(body);
      var rm = el('button', 'hbtn', 'forget');
      rm.addEventListener('click', function () {
        rm.disabled = true;   // one request in flight per row
        post('/api/memory', { action: 'remove', id: e.id }).then(function (r) { return r.json(); })
          .then(function (d2) { if (d2.ok) { memRender(d2); cons('forgot memory #' + e.id, 'dim'); }
                                else { toast('forget failed: ' + (d2.error || '?')); } })
          .catch(function () { toast('forget failed: server error'); })
          .finally(function () { rm.disabled = false; });
      });
      row.appendChild(rm);
      memList.appendChild(row);
    });
  }
