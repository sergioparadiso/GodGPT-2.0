/* GodGPT2 chat webview — settings.js. settings tab: config form filled from GET /api/config (skeleton lives in core.js).
 * Plain classic script (no build step): top-level vars/functions are globals
 * shared with the other webview/*.js files, loaded in order after md.js. */
'use strict';

  // ---------- per-project settings (layered config) ----------
  // cfgSources = the server's config_sources: which file each key comes from.
  // null on an old server: the scope switch and tags stay hidden and saves
  // behave exactly as before (no scope sent).
  var cfgSources = null;
  var cfgScope = '';
  var thinkCfgKnown = false;   // /api/config carries `think` (thinking level default)
  // field -> managed key(s) for the provenance tag; a field whose save body
  // key differs from the JSON key is mapped here
  var CFG_FIELDS = [
    ['provider', fProvider], ['base_url', fBaseIn], ['model', modelIn],
    ['tool_mode', fTool], ['vision', visionIn], ['think', fThink], ['safety', fSafety],
    ['temperature', tempIn], ['num_ctx', ctxIn], ['max_tokens', maxTokIn],
    ['max_steps', stepsIn], ['worker_max_steps', wstepsIn],
    ['max_workers', mwIn], ['max_delegate_depth', mddIn],
    ['max_total_workers', mtwIn], ['resume_session', resumeIn],
    ['request_timeout', toIn], ['keep_alive', kaIn],
    ['claude_command', ccIn], ['claude_enabled', clEnIn],
    ['mcp_servers', mcpIn], ['orchestrator_model', orchIn],
    ['roles.worker', workerIn], ['roles.summarizer', summIn],
    ['fallback_models', fbIn], ['self_improve', siIn],
    ['parallel_reads', prIn], ['auto_rag', arIn]
  ];
  function scopePref() {
    try { return sessionStorage.getItem('gg.cfgscope') || ''; } catch (e) { return ''; }
  }
  function setScopeUI() {
    // isolated: started with --config, one file is everything — nothing to choose
    if (!cfgSources || cfgSources.isolated) { setScope.style.display = 'none'; return; }
    setScope.style.display = '';
    var pf = cfgSources.project_file || 'godgpt.json';
    setScopeP.title = 'save into ' + pf + ' (only this project)';
    setScopeU.title = 'save into ' + (cfgSources.user_file || 'the user config') +
      ' (every project without its own override)';
    setScopeP.classList.toggle('on', cfgScope === 'project');
    setScopeU.classList.toggle('on', cfgScope === 'user');
    setScopeP.setAttribute('aria-checked', cfgScope === 'project' ? 'true' : 'false');
    setScopeU.setAttribute('aria-checked', cfgScope === 'user' ? 'true' : 'false');
    setScopeHint.textContent = cfgScope === 'project'
      ? pf + (cfgSources.project_exists ? '' : ' (will be created)')
      : (cfgSources.user_file || 'user config file');
  }
  function paintCfgTags() {
    var lay = (cfgSources && cfgSources.layers) || {};
    CFG_FIELDS.forEach(function (p) {
      var key = p[0], input = p[1];
      var row = input.closest ? input.closest('.setrow') : null;
      if (!row) { return; }
      var lab = row.querySelector('.setlab');
      if (!lab) { return; }
      var tag = lab.querySelector('.cfgtag');
      if (tag) { tag.remove(); }
      var link = row.querySelector('.cfgreset');
      if (link) { link.remove(); }
      if (input.__cfgLocked) {    // locked by an earlier paint: the source may have changed
        input.disabled = false;
        input.title = input.__cfgTitle || '';
        input.__cfgLocked = false;
      }
      var src = lay[key] || 'default';
      if (!cfgSources || src === 'default' || src === 'user') { return; }
      var txt = src === 'project' ? 'project' : src === 'env' ? 'env'
        : src === 'config' ? 'config file' : src === 'cli' ? 'CLI flag' : src;
      var t = el('span', 'cfgtag cfgtag-' + src, txt);
      t.title = src === 'project' ? 'set in ' + (cfgSources.project_file || 'the project file')
        : src === 'env' ? 'an environment variable overrides this'
        : src === 'cli' ? 'a command-line flag overrides this'
        : 'set in ' + (cfgSources.config_file || 'the --config file');
      lab.appendChild(t);
      if (src === 'project') {
        var b = el('button', 'cfgreset', 'use global');
        b.type = 'button';
        b.title = 'remove this key from the project file and fall back to your global value';
        b.addEventListener('click', function () { cfgReset([key]); });
        var box = row.querySelector('.setbox');
        if (box) { box.appendChild(b); }
      }
      // env/CLI values can't be beaten by any save — show the field locked
      var lock = src === 'env' || src === 'cli';
      if (lock) {
        input.__cfgLocked = true;
        input.__cfgTitle = input.title;
        input.disabled = true;
        input.title = t.title;
      }
    });
  }
  function cfgReset(keys, extraBody) {
    var body = Object.assign({ reset_keys: keys, persist: true }, extraBody || {});
    if (cfgScope) { body.scope = cfgScope; }
    setMsg.className = 'setmsg';
    setMsg.textContent = 'resetting…';
    post('/api/config', body).then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d.ok) { setMsg.className = 'setmsg bad'; setMsg.textContent = d.error || 'failed'; return; }
        cfgSources = d.config_sources || cfgSources;
        setScopeUI();
        settingsFill(d);
        setMsg.className = 'setmsg ok';
        setMsg.textContent = 'now using the global value for ' + keys.join(', ');
      })
      .catch(function (e) { setMsg.className = 'setmsg bad'; setMsg.textContent = 'error: ' + e; });
  }
  setScopeP.addEventListener('click', function () {
    cfgScope = 'project';
    try { sessionStorage.setItem('gg.cfgscope', cfgScope); } catch (e) {}
    setScopeUI();
  });
  setScopeU.addEventListener('click', function () {
    cfgScope = 'user';
    try { sessionStorage.setItem('gg.cfgscope', cfgScope); } catch (e) {}
    setScopeUI();
  });

  // what the project file was not allowed to decide (config.py _guard_project)
  var cfgWarn = el('div', 'cfgwarn');
  cfgWarn.setAttribute('role', 'status');
  cfgWarn.hidden = true;

  // ---------- settings profiles ----------
  // Named copies of this page, kept in the user's home folder (profiles.py).
  // "Use in this project" copies one into the project; what the project had is
  // replaced, so settings that no profile holds (or unsaved edits) ask first.
  // Hidden on an old server (no `profiles` in the payload).
  var profState = { profiles: [], profile: '', profile_modified: false, profile_unsaved: false };
  var profFromPage = '';     // the profile that holds exactly the unsaved edits on the page
  var profBar = el('div', 'profbar');
  profBar.style.display = 'none';
  var profLab = el('label', 'setscopelab', 'Profile:');
  var profSel = el('select', 'setin profsel');
  profSel.id = 'prof-sel';
  profLab.htmlFor = 'prof-sel';
  var profUse = el('button', 'profbtn profuse', 'Use in this project');
  var profSave = el('button', 'profbtn', 'Save as profile\u2026');
  var profDel = el('button', 'profbtn', 'Delete');
  profUse.type = profSave.type = profDel.type = 'button';
  profSave.title = 'store everything on this page, with the API key, under a name';
  var profAsk = el('div', 'profask');      // the name field, or a question
  profAsk.hidden = true;
  var profMsg = el('div', 'profmsg', '');
  profMsg.setAttribute('role', 'status');
  [profLab, profSel, profUse, profSave, profDel, profAsk, profMsg].forEach(function (n) {
    profBar.appendChild(n);
  });
  settingsPage.insertBefore(profBar, setScope);

  function profFind(name) {
    name = name.replace(/\s+/g, ' ').trim().toLowerCase();
    return profState.profiles.filter(function (p) { return p.name.toLowerCase() === name; })[0] || null;
  }
  function profNote(txt, bad) {
    profMsg.textContent = txt;
    profMsg.classList.toggle('bad', !!bad);
  }
  function profClose() { clear(profAsk); profAsk.hidden = true; }
  var PROF_OWN = ' own';      // the project's own, unnamed settings (no name starts with a space)
  function profPick() { return profSel.value === PROF_OWN ? '' : profSel.value; }
  function profButtons() {
    var v = profSel.value, st = profState;
    var inUse = v === PROF_OWN || (v ? v === st.profile && !st.profile_modified
      : (cfgSources && cfgSources.isolated) || (!st.profile && !st.profile_unsaved));
    profUse.disabled = !!inUse;
    var pk = profPick();
    var bi = !!(pk && profFind(pk) && profFind(pk).builtin);
    profDel.disabled = !pk || bi;      // built-in rows (Free auto-switch) cannot be deleted
    profDel.title = bi ? 'built-in profile: it cannot be deleted' : '';
  }
  // keep = the name to leave selected (a profile just saved, not yet in use)
  function profFill(c, keep) {
    if (!Array.isArray(c.profiles)) { profBar.style.display = 'none'; return; }
    profBar.style.display = '';
    profState = c;
    profClose();
    clear(profSel);
    var iso = cfgSources && cfgSources.isolated;
    var own = c.profile_unsaved && !c.profile;
    if (own) {
      var mine = el('option', undefined, 'Own settings, no profile (in use)');
      mine.value = PROF_OWN;
      profSel.appendChild(mine);
    }
    if (!iso) {
      var none = el('option', undefined, 'Global settings' + (!c.profile && !own ? ' (in use)' : ''));
      none.value = '';
      profSel.appendChild(none);
    }
    c.profiles.forEach(function (p) {
      var o = el('option', undefined, p.name + (p.model ? ' \u2014 ' + p.model : '') +
        (p.builtin ? ' \u00b7 built-in' : '') +
        (p.name !== c.profile ? '' : c.profile_modified ? ' (in use, changed)' : ' (in use)'));
      o.value = p.name;
      o.title = p.builtin ? 'built-in profile (' + (p.provider || '?') + '): it cannot be deleted'
        : p.provider + ' @ ' + p.base_url + ', safety ' + p.safety;
      if (p.builtin) { o.className = 'profbuiltin'; }
      profSel.appendChild(o);
    });
    profSel.value = keep && profFind(keep) ? keep : (c.profile || (own ? PROF_OWN : ''));
    profUse.textContent = iso ? 'Use' : 'Use in this project';
    // an unreadable config file is reported, never moved, by the server
    profNote(c.config_error ? 'config file problem: ' + c.config_error : '', !!c.config_error);
    profButtons();
  }
  function profPost(body, done) {
    [profUse, profSave, profDel].forEach(function (b) { b.disabled = true; });
    profNote('working\u2026');
    post('/api/profiles', body).then(function (r) { return r.json(); }).then(function (d) {
      profSave.disabled = false;
      profButtons();
      if (!d.ok) { profNote(d.error || 'failed', true); return; }
      done(d);
    }).catch(function (e) {
      profSave.disabled = false;
      profButtons();
      profNote('error: ' + e, true);
    });
  }
  function profQuestion(txt, yes, run) {
    clear(profAsk);
    profAsk.appendChild(el('span', 'profq', txt));
    var y = el('button', 'profbtn', yes), n = el('button', 'profbtn', 'Cancel');
    y.type = n.type = 'button';
    y.addEventListener('click', function () { profClose(); run(); });
    n.addEventListener('click', function () { profClose(); });
    profAsk.appendChild(y);
    profAsk.appendChild(n);
    profAsk.hidden = false;
    y.focus();
  }
  profSel.addEventListener('change', function () {
    profClose();
    profNote('');
    profButtons();
  });
  profUse.addEventListener('click', function () {
    var name = profSel.value;
    function run() {
      profPost({ action: 'use', name: name }, function (d) {
        settingsFill(d);
        profNote(name ? 'This project now uses \u201c' + name + '\u201d.'
          : 'This project now follows the global settings.');
        refreshState();
        cons('settings profile: ' + (name || 'global settings'), 'info');
      });
    }
    var lost = name && name === profFromPage ? '' : cfgDirty ? 'The unsaved edits on this page will be lost.'
      : profState.profile_unsaved
        ? 'This project\u2019s current settings are not saved in any profile and will be replaced.' : '';
    if (lost) { profQuestion(lost, 'Replace them', run); } else { run(); }
  });
  profDel.addEventListener('click', function () {
    var name = profPick();
    if (!name || (profFind(name) || {}).builtin) { return; }
    profQuestion('Delete the profile \u201c' + name + '\u201d? Projects set up from it keep their settings.',
      'Delete', function () {
        profPost({ action: 'delete', name: name }, function (d) {
          profFill(d);
          profNote('Deleted \u201c' + name + '\u201d.');
        });
      });
  });
  profSave.addEventListener('click', function () {
    clear(profAsk);
    var inp = el('input', 'setin profname');
    inp.placeholder = 'profile name';
    inp.maxLength = 60;
    inp.setAttribute('aria-label', 'profile name');
    inp.value = profPick();
    var ok = el('button', 'profbtn', ''), no = el('button', 'profbtn', 'Cancel');
    ok.type = no.type = 'button';
    function paint() {
      ok.textContent = profFind(inp.value) ? 'Replace' : 'Save';
      ok.disabled = !inp.value.trim();
    }
    function run() {
      if (!inp.value.trim()) { return; }
      var f = settingsForm();
      if (f.error) { profNote(f.error, true); return; }
      var body = { action: 'save', name: inp.value };
      if (cfgDirty) { body.values = f.body; }      // what is on the page, saved or not
      profPost(body, function (d) {
        profFromPage = body.values ? d.name : '';
        profFill(d, d.name);
        profNote('Saved \u201c' + d.name + '\u201d.' + (d.profile === d.name && !d.profile_modified ? ''
          : ' This project does not use it yet.'));
      });
    }
    inp.addEventListener('input', paint);
    inp.addEventListener('keydown', function (e) {
      if (e.isComposing || e.keyCode === 229) { return; }
      if (e.key === 'Enter') { e.preventDefault(); run(); }
      if (e.key === 'Escape') { e.stopPropagation(); profClose(); profSave.focus(); }
    });
    ok.addEventListener('click', run);
    no.addEventListener('click', function () { profClose(); });
    [inp, ok, no].forEach(function (n) { profAsk.appendChild(n); });
    profAsk.hidden = false;
    paint();
    inp.focus();
    inp.select();
  });

  // ---------- unsaved-edit guard ----------
  // Opening the Settings tab re-fetches /api/config; refilling every field
  // then would silently drop edits made before a tab switch. Any input/change
  // inside the page marks the form dirty; a fill (successful save, reset,
  // explicit Reload) clears it. While dirty the auto-refill is skipped and a
  // notice offers Reload (discard mine) / Keep mine.
  var cfgDirty = false;
  var cfgDirtyNote = el('div', 'cfgdirty');
  cfgDirtyNote.setAttribute('role', 'status');
  cfgDirtyNote.hidden = true;
  cfgDirtyNote.appendChild(el('span', 'cfgdirtytxt',
    'You have unsaved edits — the form was not reloaded from the server.'));
  var cfgDirtyReload = el('button', 'cfgreset', 'Reload');
  cfgDirtyReload.type = 'button';
  cfgDirtyReload.title = 'discard your unsaved edits and load the server\u2019s current settings';
  var cfgDirtyKeep = el('button', 'cfgreset', 'Keep mine');
  cfgDirtyKeep.type = 'button';
  cfgDirtyKeep.title = 'keep editing; nothing is saved until Save & apply';
  cfgDirtyNote.appendChild(cfgDirtyReload);
  cfgDirtyNote.appendChild(cfgDirtyKeep);
  settingsPage.insertBefore(cfgDirtyNote, setHead.nextSibling);
  settingsPage.insertBefore(cfgWarn, setHead.nextSibling);
  cfgDirtyReload.addEventListener('click', function () { settingsFetch(true); });
  cfgDirtyKeep.addEventListener('click', function () { cfgDirtyNote.hidden = true; });
  function markCfgDirty(e) {
    var t = e.target;
    // only real form fields count — not the notice's own buttons
    if (t && !cfgDirtyNote.contains(t) && !profBar.contains(t) && t !== persistIn &&
        !(t.closest && t.closest('.nodirty')) &&      // preset id/label prompt, profile-from-preset panel
        (t.tagName === 'INPUT' || t.tagName === 'SELECT' || t.tagName === 'TEXTAREA')) {
      cfgDirty = true;
      profFromPage = '';
    }
  }
  settingsPage.addEventListener('input', markCfgDirty);
  settingsPage.addEventListener('change', markCfgDirty);

  // ---------- role servers (core.js roleServer) ----------
  function roleFill(r, role) {
    role = role || {};
    r.prov.value = modelProv(String(role.provider || '').toLowerCase());
    if (r.prov.selectedIndex < 0) { r.prov.value = ''; }
    r.url.value = role.base_url || '';
    r.key.value = '';
    r.key.placeholder = role.has_api_key ? '•••••• set — blank keeps it'
      : role.has_api_key === false ? 'api key (none set)' : 'api key (blank = main)';
    r.ctx.value = Number(role.context) > 0 ? Number(role.context) : '';
  }
  // the role dict to save: what this page does not edit stays, a blank goes
  function roleBody(r, role, model) {
    var out = Object.assign({}, role || {}, { model: model });
    [['provider', r.prov.value], ['base_url', r.url.value.trim()],
     ['context', r.ctx.value.trim()], ['api_key', r.key.value]].forEach(function (p) {
      if (p[1]) { out[p[0]] = p[1]; } else { delete out[p[0]]; }
    });
    return out;
  }

  // ---------- settings tab ----------
  // fill every widget from a /api/config payload (GET and POST both return one)
  function settingsFill(c) {
      fProvider.value = c.provider || 'ollama';
      fBaseIn.value = c.base_url || '';
      modelIn.value = c.model || '';
      fTool.value = c.tool_mode || 'auto';
      visionIn.checked = !!c.vision;
      // thinking level: an older server has no `think` key — hide the row and
      // leave it out of the save body (settingsForm checks thinkCfgKnown)
      // (a partial POST reply without `provider` keeps what we knew)
      if ('think' in c) { thinkCfgKnown = true; } else if ('provider' in c) { thinkCfgKnown = false; }
      var thRow = fThink.closest ? fThink.closest('.setrow') : null;
      if (thRow) { thRow.style.display = thinkCfgKnown ? '' : 'none'; }
      if ('think' in c) {
        var thv = String(c.think || 'auto');
        fThink.value = Array.prototype.some.call(fThink.options, function (o) { return o.value === thv; })
          ? thv : 'auto';
      }
      fSafety.value = c.safety || 'ask';
      tempIn.value = c.temperature;
      ctxIn.value = c.num_ctx;
      maxTokIn.value = c.max_tokens;
      stepsIn.value = c.max_steps;
      wstepsIn.value = c.worker_max_steps;
      mwIn.value = c.max_workers != null ? c.max_workers : 4;
      mddIn.value = c.max_delegate_depth != null ? c.max_delegate_depth : 1;
      mtwIn.value = c.max_total_workers != null ? c.max_total_workers : 0;
      resumeIn.checked = c.resume_session !== false;
      toIn.value = c.request_timeout;
      kaIn.value = c.keep_alive || '';
      ccIn.value = c.claude_command || 'claude';
      clEnIn.checked = c.claude_enabled === true;
      mcpIn.value = JSON.stringify(c.mcp_servers || {}, null, 2);
      orchIn.value = c.orchestrator_model || '';
      cfgRoles = (c.roles && typeof c.roles === 'object') ? c.roles : {};
      workerIn.value = (cfgRoles.worker && cfgRoles.worker.model) || '';
      summIn.value = (cfgRoles.summarizer && cfgRoles.summarizer.model) || '';
      roleFill(workerSrv, cfgRoles.worker);
      roleFill(summSrv, cfgRoles.summarizer);
      fbIn.value = (c.fallback_models || []).join(', ');
      siIn.checked = c.self_improve !== false;
      prIn.checked = c.parallel_reads !== false;
      arIn.checked = c.auto_rag !== false;
      keyIn.value = '';
      keyIn.placeholder = c.has_api_key ? '•••••• set — blank keeps it' : 'not set';
      setFile.textContent = c.file ? 'file: ' + c.file : 'no config file (env only)';
      cfgSources = (c.config_sources && typeof c.config_sources === 'object')
        ? c.config_sources : null;
      cfgWarn.textContent = (c.warnings || []).join('\n');
      cfgWarn.hidden = !cfgWarn.textContent;
      if (cfgSources && cfgSources.isolated) {
        cfgScope = '';
      } else if (cfgSources) {
        var pref = scopePref();
        cfgScope = (pref === 'project' || pref === 'user') ? pref
          : (cfgSources.save_default || 'user');
      }
      setScopeUI();
      paintCfgTags();
      profFill(c);
      presetSync(c);
      freeFill(c);           // free pool: drops typed keys, repaints the panel
      // the form now mirrors the server: nothing unsaved any more
      cfgDirty = false;
      profFromPage = '';
      cfgDirtyNote.hidden = true;
  }
  // force=true (the notice's Reload) refills even over unsaved edits
  function settingsFetch(force) {
    presetsLoad();      // the preset list is not part of the form: always refresh it
    mcpFetch();         // same for the MCP status panel: it is not the form
    if (cfgDirty && force !== true) {
      cfgDirtyNote.hidden = false;
      return;
    }
    fetch(API + '/api/config').then(function (r) {
      if (!r.ok) { throw new Error('HTTP ' + r.status); }
      return r.json();
    }).then(settingsFill).catch(function (e) {
      setMsg.className = 'setmsg bad';
      setMsg.textContent = 'cannot read settings: ' + e;
    });
  }

  // ---------- MCP server status (GET /api/mcp, POST /api/mcp/restart, SSE 'mcp')
  // The textarea says what SHOULD run; this says what IS running: a dot per
  // server, its tool count, call/failure counters, the last error, a collapsible
  // stderr tail and a Restart button. core.js routes the SSE 'mcp' event here.
  function mcpDot(s) {
    if (!s) { return 'idle'; }
    if (s.enabled === false) { return 'idle'; }   // disabled in config -> grey
    if (s.last_error) { return 'bad'; }           // last_error -> red
    if (s.running) { return 'good'; }             // running -> green
    return 'idle';                                // else grey
  }
  function mcpStatusPaint(servers) {
    var box = document.getElementById('mcp-panel');
    if (!box) { return; }
    if (!Array.isArray(servers)) { servers = []; }
    // nothing to report (no servers configured, or an old server): hide the
    // whole Settings row, not just the box, so the form stays tight
    box.classList.toggle('empty', !servers.length);
    var hostRow = box.closest ? box.closest('.setrow') : null;
    if (hostRow) { hostRow.hidden = !servers.length; }
    clear(box);
    if (!servers.length) {
      box.appendChild(el('div', 'mcpservers-none',
        'no MCP servers reported by this server — add them above and save'));
      return;
    }
    servers.forEach(function (s) {
      if (!s || !s.name) { return; }
      var rowEl = el('div', 'mcprow st-' + mcpDot(s));
      rowEl.appendChild(el('span', 'mcpdot', mcpDot(s) === 'good' ? '●' : (mcpDot(s) === 'bad' ? '✖' : '○')));
      var nm = el('span', 'mcpname', String(s.name));
      nm.title = 'MCP server "' + s.name + '"' + (s.enabled === false ? ' — disabled in the config' : '');
      rowEl.appendChild(nm);
      var meta = [];
      if (s.enabled === false) { meta.push('disabled'); }
      meta.push(s.running ? 'running' : 'idle');
      if (s.running && s.pid) { meta.push('pid ' + s.pid); }
      meta.push((s.tools != null ? s.tools : (s.tool_names || []).length) + ' tools');
      meta.push((s.calls || 0) + ' calls');
      if (s.failures) { meta.push(s.failures + ' failed'); }
      if (s.started) { meta.push('since ' + fmtTs(s.started)); }
      rowEl.appendChild(el('span', 'mcpcnt', meta.join(' · ')));
      if ((s.tool_names || []).length) {
        rowEl.title = 'tools: ' + s.tool_names.slice(0, 30).join(', ');
      }
      if (s.last_error) {
        rowEl.appendChild(el('span', 'mcperr', String(s.last_error)));
      }
      var tail = String(s.stderr_tail || '');
      if (tail.trim()) {
        var det = el('details', 'mcptail');
        det.appendChild(el('summary', undefined, 'stderr tail'));
        det.appendChild(el('pre', undefined, tail));
        rowEl.appendChild(det);
      }
      var btn = el('button', 'hbtn mcprestart', 'Restart');
      btn.type = 'button';
      btn.title = 'stop and start "' + s.name + '" again — use it after editing its JSON, or when it died';
      btn.addEventListener('click', function () {
        btn.disabled = true;
        btn.textContent = 'restarting…';
        post('/api/mcp/restart', { name: s.name, session: state.chat }).then(function (r) {
          return r.json().catch(function () { return { ok: r.ok }; });
        }).then(function (d) {
          d = d || {};
          if (!d.ok) {
            toast('restart failed: ' + String(d.error || 'refused'), 'bad');
          } else {
            toast('restarted ' + s.name, 'good');
          }
          // the POST echoes the fresh list; refresh anyway so the SSE-less
          // case (another window restarted it) converges too
          if (Array.isArray(d.servers)) { mcpStatusPaint(d.servers); }
          mcpFetch();
        }).catch(function (e) {
          if (window.console) { console.error('mcp restart failed:', e); }
          toast('restart failed: server unreachable', 'bad');
          mcpFetch();
        });
      });
      rowEl.appendChild(btn);
      box.appendChild(rowEl);
    });
  }
  function mcpFetch() {
    var box = document.getElementById('mcp-panel');
    if (!box) { return; }
    fetch(API + '/api/mcp?session=' + encodeURIComponent(state.chat)).then(function (r) {
      if (!r.ok) { throw new Error('HTTP ' + r.status); }
      return r.json();
    }).then(function (d) {
      mcpStatusPaint((d && d.servers) || []);
    }).catch(function (e) {
      if (window.console) { console.error('mcp status fetch failed:', e); }
      var hostRow = box.closest ? box.closest('.setrow') : null;
      if (/404/.test(String(e))) {
        // an older server has no /api/mcp at all: the row would only be noise
        box.classList.add('empty');
        if (hostRow) { hostRow.hidden = true; }
        return;
      }
      // a live server that could not answer: say so, never silently
      box.classList.remove('empty');
      if (hostRow) { hostRow.hidden = false; }
      clear(box);
      box.appendChild(el('div', 'mcpservers-none', 'MCP status unavailable: ' + e));
    });
  }

  listBtn.addEventListener('click', function () {
    listBtn.disabled = true;
    setMsg.className = 'setmsg';
    setMsg.textContent = 'asking the server…';
    // POST carries the key typed on the page (never in a URL) and the picked
    // preset; an older server only has GET /api/models (404 on POST)
    // provider free: a router, no URL and no single key (the pool keys live on the server)
    var isFree = fProvider.value === 'free';
    var mb = { provider: fProvider.value, base_url: isFree ? '' : fBaseIn.value.trim() };
    if (keyIn.value && !isFree) { mb.api_key = keyIn.value; }
    if (presetCur && !isFree) { mb.preset = presetCur.id; }
    // the server fills {account_id} to match the preset origin for its env key
    if (presetCur && !isFree && presetAccIn.value.trim()) { mb.account_id = presetAccIn.value.trim(); }
    post('/api/models', mb).then(function (r) {
      if (r.status === 404 || r.status === 405) {
        var q = '?provider=' + encodeURIComponent(mb.provider) +
                '&base_url=' + encodeURIComponent(mb.base_url);
        return fetch(API + '/api/models' + q).then(function (g) { return g.json(); });
      }
      return r.json();
    })
      .then(function (d) {
        listBtn.disabled = false;
        clear(modelList);
        if (!d.ok) {
          setMsg.className = 'setmsg bad';
          setMsg.textContent = 'models: ' + (d.error || '?');
          return;
        }
        (d.models || []).forEach(function (m) {
          // the free router may send {id, ready, reason} entries: tolerate both shapes
          var obj = !!m && typeof m === 'object';
          var id = obj ? String(m.id || m.name || m.model || '') : String(m);
          if (!id) { return; }
          var op = document.createElement('option');
          op.value = id;
          if (obj && (m.ready === false || m.reason)) {
            op.label = (m.ready === false ? 'not ready' : 'ready') + (m.reason ? ': ' + m.reason : '');
          }
          modelList.appendChild(op);
        });
        setMsg.className = 'setmsg ok';
        setMsg.textContent = (d.models || []).length + ' models — pick or type';
      })
      .catch(function (e) {
        listBtn.disabled = false;
        setMsg.className = 'setmsg bad';
        setMsg.textContent = 'models: ' + e;
      });
  });

  // the page as a POST /api/config body: {body} or {error}
  function settingsForm() {
    // MCP servers first: an unparseable textarea aborts the save outright so
    // the field is never silently dropped from the body.
    var mcpTxt = mcpIn.value.trim();
    var mcpObj = {};
    try {
      mcpObj = mcpTxt ? JSON.parse(mcpTxt) : {};
    } catch (e) {
      return { error: 'MCP servers: invalid JSON — not saved' };
    }
    if (!mcpObj || typeof mcpObj !== 'object' || Array.isArray(mcpObj)) {
      return { error: 'MCP servers: invalid JSON — not saved' };
    }
    // Numeric fields: a blank input would save as Number('')===0 silently
    // (temperature 0, unlimited workers…) — require a real number first,
    // same abort-the-save pattern as the MCP-JSON guard above.
    var numFields = [
      ['temperature', tempIn], ['context', ctxIn], ['max tokens', maxTokIn],
      ['max steps', stepsIn], ['worker max steps', wstepsIn],
      ['max workers', mwIn], ['max delegate depth', mddIn],
      ['max total workers', mtwIn], ['request timeout', toIn]
    ];
    // normalize once (comma decimals) and reuse: validating the normalized
    // value while the body used the raw one sent NaN -> null for every field
    // but temperature ("32,000" passed the check, then saved as nothing)
    var numVal = {};
    for (var ni = 0; ni < numFields.length; ni++) {
      var nv = numFields[ni][1].value.trim().replace(',', '.');   // comma locales
      if (!nv || isNaN(Number(nv))) {
        return { error: numFields[ni][0] + ': enter a number — not saved' };
      }
      numVal[numFields[ni][0]] = Number(nv);
    }
    var body = {
      provider: fProvider.value,
      base_url: fBaseIn.value.trim(),
      model: modelIn.value.trim(),
      tool_mode: fTool.value,
      vision: visionIn.checked,
      safety: fSafety.value,
      temperature: numVal['temperature'],
      num_ctx: numVal['context'],
      max_tokens: numVal['max tokens'],
      max_steps: numVal['max steps'],
      worker_max_steps: numVal['worker max steps'],
      max_workers: numVal['max workers'],
      max_delegate_depth: numVal['max delegate depth'],
      max_total_workers: numVal['max total workers'],
      resume_session: resumeIn.checked,
      request_timeout: numVal['request timeout'],
      keep_alive: kaIn.value.trim() || '5m',
      claude_command: ccIn.value.trim() || 'claude',
      claude_enabled: clEnIn.checked,
      mcp_servers: mcpObj,
      orchestrator_model: orchIn.value.trim(),
      // ALL roles: the server replaces the whole map, a profile left out is deleted
      roles: Object.assign({}, cfgRoles, {
        worker: roleBody(workerSrv, cfgRoles.worker, workerIn.value.trim()),
        summarizer: roleBody(summSrv, cfgRoles.summarizer, summIn.value.trim())
      }),
      fallback_models: fbIn.value.split(',').map(function (s) { return s.trim(); })
        .filter(function (s) { return s; }),
      self_improve: siIn.checked,
      parallel_reads: prIn.checked,
      auto_rag: arIn.checked
    };
    if (thinkCfgKnown) { body.think = fThink.value; }   // 'auto' = no project default
    if (body.provider === 'free') {
      body.base_url = '';                 // unused by the router (contract: send '')
    } else if (keyIn.value) {
      body.api_key = keyIn.value;
    }
    freeBodyInto(body);                   // free_keys / free_accounts / free_exclude, only what changed
    return { body: body };
  }

  saveBtn.addEventListener('click', function () {
    var f = settingsForm();
    if (f.error) {
      setMsg.className = 'setmsg bad';
      setMsg.textContent = f.error;
      return;
    }
    var body = f.body;
    body.persist = persistIn.checked;
    if (cfgSources && cfgScope && persistIn.checked) { body.scope = cfgScope; }
    saveBtn.disabled = true;
    setMsg.className = 'setmsg';
    setMsg.textContent = 'saving…';
    post('/api/config', body).then(function (r) {
      // a 400 from an older server (provider 'free' unknown, ...) may not even be JSON
      return r.json().catch(function () { return {}; }).then(function (d) {
        d = d || {};
        if (!r.ok) { d.ok = false; }
        if (!d.ok && !d.error) { d.error = 'failed (HTTP ' + r.status + ')'; }
        d.httpStatus = r.status;
        return d;
      });
    })
      .then(function (d) {
        saveBtn.disabled = false;
        if (!d.ok) {
          setMsg.className = 'setmsg bad';
          setMsg.textContent = d.error +
            (body.provider === 'free' && d.httpStatus === 400
              ? ' \u2014 an older server may not know provider free: restart it' : '');
          return;
        }
        setMsg.className = d.persist_error ? 'setmsg bad' : 'setmsg ok';
        setMsg.textContent = 'applied: ' + (d.updated || []).join(', ') +
          (d.persist_error ? ' · NOT saved: ' + d.persist_error
           : d.scope === 'project' ? ' · saved to project (' + (d.saved_to || '') + ')'
           : d.scope === 'user' ? ' · saved for all projects (' + (d.saved_to || '') + ')'
           : (d.written ? ' · saved ' + d.written : ' · live only'));
        // the server's own caveat (e.g. 'MCP servers restart on the next run'):
        // a non-empty note must be visible, not swallowed
        if (d.note) {
          setMsg.textContent += ' · ' + d.note;
          setMsg.title = String(d.note);
        }
        if (d.redirected_secrets && d.redirected_secrets.length) {
          setMsg.textContent += ' · API keys were kept in your user file, not the project';
        }
        if (d.still_overridden && d.still_overridden.length) {
          var w = el('button', 'cfgreset', 'use global for these');
          w.type = 'button';
          w.title = 'remove ' + d.still_overridden.join(', ') +
            ' from the project file so the values you just saved take effect';
          w.addEventListener('click', function () {
            if (w.parentNode) { w.parentNode.removeChild(w); }
            cfgReset(d.still_overridden);
          });
          setMsg.appendChild(document.createTextNode(' · '));
          setMsg.appendChild(w);
          setMsg.title = 'this project still overrides: ' + d.still_overridden.join(', ');
        }
        keyIn.value = '';
        keyIn.placeholder = d.has_api_key ? '•••••• set — blank keeps it' : 'not set';
        if (d.file) { setFile.textContent = 'file: ' + d.file; }
        settingsFill(d);       // POST echoes the effective config: repaint tags
        refreshState();
        cons('settings applied: ' + (d.updated || []).join(', '), 'info');
      })
      .catch(function (e) {
        saveBtn.disabled = false;
        setMsg.className = 'setmsg bad';
        setMsg.textContent = 'error: ' + e;
      });
  });

  // ---------- free provider presets (GET /api/providers) ----------
  // Picking one only fills the provider fields (the select's own change event
  // marks the form dirty, like a manual edit); nothing is saved until Save.
  // The row stays hidden on an older server without /api/providers.
  var presetList = [];
  var PRESET_FREE = ' free';     // the 'Free (auto-switch all)' entry (no preset id starts with a space)
  var presetCur = null;          // the preset picked in the select, or null
  var presetSel = el('select', 'setin presetsel');
  presetSel.id = 'preset-sel';
  presetSel.setAttribute('aria-label', 'free provider preset');
  var presetSaveBtn = el('button', 'hbtn', 'save as my preset');
  presetSaveBtn.id = 'preset-save';
  presetSaveBtn.type = 'button';
  presetSaveBtn.title = 'keep the server URL, model, context and vision of this page as your own preset';
  var presetDelBtn = el('button', 'hbtn', 'delete preset');
  presetDelBtn.id = 'preset-del';
  presetDelBtn.type = 'button';
  presetDelBtn.style.display = 'none';
  var presetTop = el('div', 'setwrap');
  [presetSel, presetSaveBtn, presetDelBtn].forEach(function (n) { presetTop.appendChild(n); });
  var presetInfo = el('div', 'sethint presetinfo');
  presetInfo.id = 'preset-info';
  presetInfo.setAttribute('role', 'status');
  var presetAsk = el('div', 'profask nodirty');    // the id/label fields, or a question
  presetAsk.id = 'preset-ask';
  presetAsk.hidden = true;
  var presetBox = el('div', 'presetbox');
  [presetTop, presetInfo, presetAsk].forEach(function (n) { presetBox.appendChild(n); });
  setRow('free provider preset', presetBox,
    'fills provider, server URL, model, tool mode, vision and context \u2014 check them, then Save');
  var presetAccIn = el('input', 'setin');
  presetAccIn.id = 'preset-account';
  presetAccIn.placeholder = 'your account ID';
  presetAccIn.autocomplete = 'off';
  presetAccIn.spellcheck = false;
  setRow('account ID', presetAccIn, 'this preset needs it: it goes into the server URL');
  var presetRow = presetBox.closest('.setrow');
  var presetAccRow = presetAccIn.closest('.setrow');
  setForm.insertBefore(presetRow, fProvider.closest('.setrow'));
  setForm.insertBefore(presetAccRow, fProvider.closest('.setrow'));
  presetRow.style.display = 'none';        // until /api/providers answers
  presetAccRow.style.display = 'none';

  function presetById(id) {
    for (var i = 0; i < presetList.length; i++) {
      if (presetList[i].id === id) { return presetList[i]; }
    }
    return null;
  }
  function presetNeedsAcc(p) {
    return !!(p && Array.isArray(p.needs) && p.needs.indexOf('account_id') >= 0);
  }
  function presetUrl(p, acc) {
    var u = String((p && p.base_url) || '');
    var a = String(acc || '').trim();
    return a ? u.split('{account_id}').join(a) : u;
  }
  function presetLabel(p) {
    return (p.label || p.id) + (p.keyless ? ' \u00b7 no key' : '') +
      (p.has_env_key ? ' \u00b7 key in env' : '');
  }
  // the server's (non-2xx or ok:false) answer as an Error, else its JSON
  function presetJson(r) {
    return r.json().catch(function () { return {}; }).then(function (d) {
      if (!r.ok || (d && d.ok === false)) { throw new Error((d && d.error) || ('HTTP ' + r.status)); }
      return d || {};
    });
  }
  function presetErrText(e) {
    if (e && typeof e === 'object') {
      var who = e.id || e.name;
      return (who ? who + ': ' : '') + (e.error || e.message || 'failed');
    }
    return String(e);
  }
  // the info line under the select: notes, key link, env hint (or an error)
  function presetShow(errTxt) {
    var p = presetCur;
    clear(presetInfo);
    presetInfo.classList.remove('bad');
    presetDelBtn.style.display = p && p.user ? '' : 'none';
    presetAccRow.style.display = presetNeedsAcc(p) ? '' : 'none';
    if (errTxt) {
      presetInfo.classList.add('bad');
      presetInfo.textContent = errTxt;
      return;
    }
    if (!p) { return; }
    var parts = [];
    if (p.notes) { parts.push(el('span', 'presetnotes', p.notes)); }
    if (p.keyless) {
      parts.push(el('span', undefined, 'no API key needed'));
    } else {
      if (p.key_url && /^https?:\/\//i.test(String(p.key_url))) {
        var a = el('a', 'mdlink', 'Get a free key');   // target=_blank: the webview opens it outside
        a.href = String(p.key_url);
        a.target = '_blank';
        a.rel = 'noopener';
        parts.push(a);
      }
      if (p.key_env) {
        parts.push(el('span', undefined, p.has_env_key ? p.key_env + ' is set in the environment'
          : 'or set ' + p.key_env + ' in the environment'));
      }
    }
    parts.forEach(function (n, i) {
      if (i) { presetInfo.appendChild(document.createTextNode(' \u00b7 ')); }
      presetInfo.appendChild(n);
    });
  }
  function presetNote(t, bad) {
    presetInfo.appendChild(el('div', bad ? 'presetnote bad' : 'presetnote', t));
  }
  function presetPaint(selectId) {
    var keep = selectId || presetSel.value;
    clear(presetSel);
    var none = el('option', undefined, '\u2014 none (fill the fields by hand) \u2014');
    none.value = '';
    presetSel.appendChild(none);
    var fo = el('option', undefined, 'Free (auto-switch all)');
    fo.value = PRESET_FREE;
    fo.title = 'provider free: switches across the free providers of the Free pool (model auto)';
    presetSel.appendChild(fo);
    [['curated', 'Recommended'], ['more', 'More (read the caveats)'], ['user', 'My presets']].forEach(function (g) {
      var items = presetList.filter(function (p) {
        return (p.user ? 'user' : p.curated ? 'curated' : 'more') === g[0];
      });
      if (!items.length) { return; }
      var og = document.createElement('optgroup');
      og.label = g[1];
      items.forEach(function (p) {
        var o = el('option', undefined, presetLabel(p));
        o.value = p.id;
        if (p.notes) { o.title = p.notes; }
        og.appendChild(o);
      });
      presetSel.appendChild(og);
    });
    presetSel.value = keep === PRESET_FREE || presetById(keep) ? keep : '';
    presetCur = presetById(presetSel.value);
    presetShow();
    if (presetSel.value === PRESET_FREE) { presetFreeInfo(); }
  }
  var presetSeq = 0;
  function presetsLoad(selectId) {
    if (!presetRow) { return Promise.resolve(); }   // called before this file finished loading
    var seq = ++presetSeq;
    return fetch(API + '/api/providers').then(function (r) {
      if (r.status === 404) { return null; }         // older server: no presets
      if (!r.ok) { throw new Error('HTTP ' + r.status); }
      return r.json();
    }).then(function (d) {
      if (seq !== presetSeq) { return; }
      presetList = d && Array.isArray(d.presets) ? d.presets : [];
      presetRow.style.display = d ? '' : 'none';
      profPresetBtn.style.display = presetList.length ? '' : 'none';
      if (!presetList.length) { profPresetsClose(); }
      presetPaint(selectId);
      freePaint(d ? '' : 'this server has no provider presets (/api/providers) \u2014 server too old, restart it');
    }).catch(function (e) {
      if (seq !== presetSeq) { return; }
      presetRow.style.display = '';
      presetShow('cannot read the provider presets: ' + ((e && e.message) || e));
      freePaint('cannot read the provider presets: ' + ((e && e.message) || e));
    });
  }
  // after a fill from the server: keep the pick only if the form still matches it
  function presetSync(c) {
    if (!presetSel) { return; }
    if (!presetCur) {            // the 'Free (auto-switch all)' entry follows the provider
      var fr = (c.provider || '') === 'free';
      if (presetSel.value === PRESET_FREE && !fr) { presetSel.value = ''; presetShow(); }
      return;
    }
    if ((c.provider || '') !== 'openai' ||
        String(c.base_url || '') !== presetUrl(presetCur, presetAccIn.value)) {
      presetSel.value = '';
      presetCur = null;
      presetShow();
    }
  }
  function presetApply(p) {
    fProvider.value = 'openai';
    fProvider.dispatchEvent(new Event('change', { bubbles: true }));   // provider-dependent UI
    fBaseIn.value = presetUrl(p, presetAccIn.value);
    modelIn.value = p.model || '';
    clear(modelList);
    var tm = String(p.tool_mode || 'auto');
    fTool.value = Array.prototype.some.call(fTool.options, function (o) { return o.value === tm; })
      ? tm : 'auto';
    visionIn.checked = !!p.vision;
    if (p.context != null && p.context !== '' && !isNaN(Number(p.context))) {
      ctxIn.value = Number(p.context);
    }
  }
  function presetClose() { clear(presetAsk); presetAsk.hidden = true; }
  function presetQuestion(txt, yes, run) {
    clear(presetAsk);
    presetAsk.appendChild(el('span', 'profq', txt));
    var y = el('button', 'profbtn', yes), n = el('button', 'profbtn', 'Cancel');
    y.type = n.type = 'button';
    y.addEventListener('click', function () { presetClose(); run(); });
    n.addEventListener('click', function () { presetClose(); });
    presetAsk.appendChild(y);
    presetAsk.appendChild(n);
    presetAsk.hidden = false;
    y.focus();
  }
  presetSel.addEventListener('change', function () {
    presetClose();
    presetCur = presetById(presetSel.value);
    presetShow();
    if (presetCur) { presetApply(presetCur); }   // this change event already marked the form dirty
    if (presetSel.value === PRESET_FREE) { presetApplyFree(); }
  });
  presetAccIn.addEventListener('input', function () {
    if (presetNeedsAcc(presetCur)) { fBaseIn.value = presetUrl(presetCur, presetAccIn.value); }
  });
  presetSaveBtn.addEventListener('click', function () {
    presetClose();
    var base = fBaseIn.value.trim();
    if (!base) { presetShow('enter a server URL first \u2014 nothing to save'); return; }
    var src = presetCur;
    var idIn = el('input', 'setin profname');
    idIn.placeholder = 'preset id';
    idIn.maxLength = 40;
    idIn.setAttribute('aria-label', 'preset id');
    var labIn = el('input', 'setin profname');
    labIn.placeholder = 'label';
    labIn.maxLength = 60;
    labIn.setAttribute('aria-label', 'preset label');
    if (src && src.user) { idIn.value = src.id; labIn.value = src.label || ''; }
    var ok = el('button', 'profbtn', 'Save'), no = el('button', 'profbtn', 'Cancel');
    ok.type = no.type = 'button';
    function paint() {
      ok.textContent = presetById(idIn.value.trim()) ? 'Replace' : 'Save';
      ok.disabled = !idIn.value.trim() || !labIn.value.trim();
    }
    function run() {
      var id = idIn.value.trim(), label = labIn.value.trim();
      if (!id || !label) { return; }
      var ctxTxt = String(ctxIn.value).trim().replace(',', '.');
      var preset = {
        id: id, label: label, base_url: base, model: modelIn.value.trim(),
        key_url: (src && src.key_url) || '', key_env: (src && src.key_env) || '',
        context: ctxTxt && !isNaN(Number(ctxTxt)) ? Number(ctxTxt) : null,
        vision: visionIn.checked, notes: (src && src.notes) || ''
      };
      ok.disabled = true;
      post('/api/providers/custom', { preset: preset }).then(presetJson).then(function () {
        presetClose();
        return presetsLoad(id).then(function () {
          presetNote('Saved your preset \u201c' + label + '\u201d.');
        });
      }).catch(function (e) {
        paint();
        presetShow('preset not saved: ' + ((e && e.message) || e));
      });
    }
    [idIn, labIn].forEach(function (i) {
      i.addEventListener('input', paint);
      i.addEventListener('keydown', function (e) {
        if (e.isComposing || e.keyCode === 229) { return; }
        if (e.key === 'Enter') { e.preventDefault(); run(); }
        if (e.key === 'Escape') { e.stopPropagation(); presetClose(); presetSaveBtn.focus(); }
      });
    });
    ok.addEventListener('click', run);
    no.addEventListener('click', function () { presetClose(); });
    [idIn, labIn, ok, no].forEach(function (n) { presetAsk.appendChild(n); });
    presetAsk.hidden = false;
    paint();
    idIn.focus();
  });
  presetDelBtn.addEventListener('click', function () {
    var p = presetCur;
    if (!p || !p.user) { return; }
    var name = p.label || p.id;
    presetQuestion('Delete your preset \u201c' + name + '\u201d? The fields on this page stay as they are.',
      'Delete', function () {
        fetch(API + '/api/providers/custom?id=' + encodeURIComponent(p.id), { method: 'DELETE' })
          .then(presetJson).then(function () {
            presetSel.value = '';
            presetCur = null;
            return presetsLoad().then(function () { presetNote('Deleted \u201c' + name + '\u201d.'); });
          }).catch(function (e) {
            presetShow('preset not deleted: ' + ((e && e.message) || e));
          });
      });
  });

  // ---------- profiles from presets (POST /api/providers/profiles) ----------
  // Lives in the profile bar, so its inputs never mark the settings form dirty.
  // Typed keys are only sent, never shown back; closing the panel drops them.
  var profPresetBtn = el('button', 'profbtn', 'Create profiles from presets\u2026');
  profPresetBtn.id = 'prof-presets';
  profPresetBtn.type = 'button';
  profPresetBtn.title = 'one profile per preset you tick, each with its own key';
  profPresetBtn.style.display = 'none';      // until /api/providers lists something
  var profPresetPanel = el('div', 'profpresets nodirty');
  profPresetPanel.id = 'prof-presets-panel';
  profPresetPanel.hidden = true;
  profPresetPanel.style.flexBasis = '100%';
  profBar.insertBefore(profPresetBtn, profAsk);
  profBar.appendChild(profPresetPanel);
  function profPresetsClose() { profPresetPanel.hidden = true; clear(profPresetPanel); }
  // the profile list comes with /api/config: refill only the bar, not the form
  function profRefresh() {
    return fetch(API + '/api/config').then(function (r) {
      if (!r.ok) { throw new Error('HTTP ' + r.status); }
      return r.json();
    }).then(function (c) { profFill(c, profPick()); }).catch(function (e) {
      profNote('cannot refresh the profile list: ' + e, true);
    });
  }
  function profPresetsOpen() {
    clear(profPresetPanel);
    var rows = [];
    var list = el('div', 'profpresetlist');
    var go = el('button', 'profbtn', 'Create'), no = el('button', 'profbtn', 'Close');
    go.type = no.type = 'button';
    go.id = 'prof-presets-create';
    go.disabled = true;
    var out = el('div', 'profmsg');
    out.id = 'prof-presets-msg';
    out.setAttribute('role', 'status');
    presetList.forEach(function (p) {
      var row = el('div', 'profpresetrow');
      var lab = el('label', 'profpresetlab');
      var cb = el('input');
      cb.type = 'checkbox';
      lab.appendChild(cb);
      lab.appendChild(document.createTextNode(' ' + presetLabel(p)));
      if (p.notes) { lab.title = p.notes; }
      row.appendChild(lab);
      var key = null, acc = null;
      if (!p.keyless) {
        key = el('input', 'setin profkey');
        key.type = 'password';
        key.autocomplete = 'off';
        key.placeholder = p.has_env_key && p.key_env ? 'API key (blank = ' + p.key_env + ')' : 'API key (optional)';
        key.setAttribute('aria-label', 'API key for ' + (p.label || p.id));
        key.style.display = 'none';
        row.appendChild(key);
      }
      if (presetNeedsAcc(p)) {
        acc = el('input', 'setin profacc');
        acc.placeholder = 'account ID';
        acc.autocomplete = 'off';
        acc.setAttribute('aria-label', 'account ID for ' + (p.label || p.id));
        acc.style.display = 'none';
        row.appendChild(acc);
      }
      cb.addEventListener('change', function () {
        if (key) { key.style.display = cb.checked ? '' : 'none'; }
        if (acc) { acc.style.display = cb.checked ? '' : 'none'; }
        go.disabled = !rows.some(function (x) { return x.cb.checked; });
      });
      rows.push({ p: p, cb: cb, key: key, acc: acc });
      list.appendChild(row);
    });
    go.addEventListener('click', function () {
      var items = [], missing = [];
      rows.forEach(function (x) {
        if (!x.cb.checked) { return; }
        var it = { id: x.p.id };
        if (x.key && x.key.value) { it.api_key = x.key.value; }
        if (x.acc) {
          var a = x.acc.value.trim();
          if (a) { it.account_id = a; } else { missing.push(x.p.label || x.p.id); }
        }
        items.push(it);
      });
      clear(out);
      if (!items.length) { return; }
      if (missing.length) {
        out.appendChild(el('div', 'profmsg bad', 'account ID needed for: ' + missing.join(', ')));
        return;
      }
      go.disabled = true;
      out.textContent = 'creating\u2026';
      post('/api/providers/profiles', { items: items }).then(presetJson).then(function (d) {
        go.disabled = false;
        rows.forEach(function (x) { if (x.key) { x.key.value = ''; } });
        clear(out);
        var created = Array.isArray(d.created) ? d.created : [];
        var errs = Array.isArray(d.errors) ? d.errors : [];
        out.appendChild(el('div', 'profmsg', created.length
          ? 'Created: ' + created.join(', ') : 'No profile created.'));
        errs.forEach(function (e) { out.appendChild(el('div', 'profmsg bad', presetErrText(e))); });
        if (created.length) { profRefresh(); }
      }).catch(function (e) {
        go.disabled = false;
        clear(out);
        out.appendChild(el('div', 'profmsg bad', 'not created: ' + ((e && e.message) || e)));
      });
    });
    no.addEventListener('click', function () { profPresetsClose(); profPresetBtn.focus(); });
    profPresetPanel.appendChild(list);
    var btns = el('div', 'profpresetbtns');
    btns.appendChild(go);
    btns.appendChild(no);
    profPresetPanel.appendChild(btns);
    profPresetPanel.appendChild(out);
    profPresetPanel.hidden = false;
  }
  profPresetBtn.addEventListener('click', function () {
    if (!profPresetPanel.hidden) { profPresetsClose(); return; }
    profPresetsOpen();
  });

  // ---------- provider 'free': the auto-switch router's key pool ----------
  // One row per preset from /api/providers. Key inputs are password fields that
  // are only sent (free_keys), never filled back or logged; a fill after Save
  // drops them. Edits live in freeEdit so a preset-list refresh keeps them.
  // The inputs sit in the settings page, so typing marks the form dirty.
  function freeCfgFrom(c) {
    if (!c || !Array.isArray(c.free_keys_set)) { return null; }
    return {
      supported: true,
      keysSet: c.free_keys_set.slice(),
      accounts: c.free_accounts && typeof c.free_accounts === 'object' ? c.free_accounts : {},
      order: Array.isArray(c.free_order) ? c.free_order : [],
      exclude: Array.isArray(c.free_exclude) ? c.free_exclude : [],
      // null = old server without free_models: the editor stays hidden
      models: c.free_models && typeof c.free_models === 'object' ? c.free_models : null
    };
  }
  var FREE_NONE = { supported: false, keysSet: [], accounts: {}, order: [], exclude: [], models: null };
  var freeCfg = FREE_NONE;
  var freeEdit = { keys: {}, del: {}, acc: {}, inc: {}, order: null };
  var freeErr = '';                 // the last /api/providers problem, shown in the panel
  var freeOwn = Object.prototype.hasOwnProperty;
  var freeBox = el('div', 'freepool');
  freeBox.id = 'free-pool';
  freeBox.setAttribute('role', 'group');
  freeBox.setAttribute('aria-label', 'free pool');
  setRow('free pool', freeBox,
    'the router switches across the ticked, ready providers \u2014 keys are only sent on Save, never shown');
  var freeRow = freeBox.closest('.setrow');
  setForm.insertBefore(freeRow, fProvider.closest('.setrow').nextSibling);
  freeRow.style.display = 'none';
  // drag-and-drop reorder of the free pool (free_order)
  freeBox.addEventListener('dragover', function (e) {
    e.preventDefault();
    e.dataTransfer.dropEffect = 'move';
    var dragging = document.querySelector('.freerow.dragging');
    if (!dragging || dragging.parentNode !== freeBox) { return; }
    var after = getDragAfterElement(freeBox, e.clientY);
    if (after) { freeBox.insertBefore(dragging, after); }
    else { freeBox.appendChild(dragging); }
  });
  freeBox.addEventListener('drop', function (e) {
    e.preventDefault();
    var id = e.dataTransfer.getData('text/plain');
    if (!id) { return; }
    var row = document.querySelector('.freerow[data-id="' + id + '"]');
    if (!row || row.parentNode !== freeBox) { return; }
    row.classList.remove('dragging');
    // rebuild freeEdit.order from the DOM order
    freeEdit.order = Array.prototype.map.call(freeBox.querySelectorAll('.freerow'), function (r) {
      return r.getAttribute('data-id');
    });
    freeDirty();
    freePaint();
  });
  function getDragAfterElement(container, y) {
    var draggables = [...container.querySelectorAll('.freerow:not(.dragging)')];
    return draggables.reduce(function (closest, child) {
      var box = child.getBoundingClientRect();
      var offset = y - box.top - box.height / 2;
      if (offset < 0 && offset > closest.offset) { return { offset: offset, element: child }; }
      return closest;
    }, { offset: Number.NEGATIVE_INFINITY }).element;
  }

  function freeDirty() { cfgDirty = true; profFromPage = ''; }
  // provider-dependent rows: the router has no server URL and no single key
  function freeToggle(fromUser) {
    var on = fProvider.value === 'free';
    freeRow.style.display = on ? '' : 'none';
    var b = fBaseIn.closest('.setrow'), k = keyIn.closest('.setrow');
    if (b) { b.style.display = on ? 'none' : ''; }
    if (k) { k.style.display = on ? 'none' : ''; }
    modelIn.placeholder = on ? 'auto = any ready provider, or a preset id (groq, \u2026)'
      : 'empty = auto (server default)';
    var m = modelIn.value.trim();
    if (on && fromUser && m !== 'auto' && !presetById(m)) { modelIn.value = 'auto'; clear(modelList); }
  }
  fProvider.addEventListener('change', function () { freeToggle(true); });

  function freeFill(c) {
    if (!freeBox) { return; }         // called before this part of the file ran
    freeEdit = { keys: {}, del: {}, acc: {}, inc: {}, order: null };
    var nc = freeCfgFrom(c);
    if (nc) {
      freeCfg = nc;
    } else if (freeCfg.supported && c && c.ok === true) {
      freeReload();                   // a POST echo without the free fields: re-read them
    } else {
      freeCfg = FREE_NONE;
    }
    freeToggle(false);
    freePaint();
  }
  function freeReload() {
    fetch(API + '/api/config').then(function (r) {
      if (!r.ok) { throw new Error('HTTP ' + r.status); }
      return r.json();
    }).then(function (c) {
      freeCfg = freeCfgFrom(c) || FREE_NONE;
      freePaint();
    }).catch(function (e) {
      freePaint('cannot refresh the free pool: ' + ((e && e.message) || e));
    });
  }
  function freePaint(note) {
    if (!freeBox) { return; }
    if (note !== undefined) { freeErr = note || ''; }
    clear(freeBox);
    if (!freeCfg.supported) {
      freeBox.appendChild(el('div', 'freemsg bad',
        'server too old for the free pool (no free_keys_set in /api/config) \u2014 restart it'));
      return;
    }
    if (freeErr) { freeBox.appendChild(el('div', 'freemsg bad', freeErr)); }
    var order = freeEdit.order || freeCfg.order;
    // user presets join the router's pool too (free_router), so they can be keyed/excluded here
    var list = presetList.filter(function (p) { return p && p.id; });
    list.sort(function (a, b) {
      var ia = order.indexOf(a.id), ib = order.indexOf(b.id);
      return (ia < 0 ? 1e6 : ia) - (ib < 0 ? 1e6 : ib);
    });
    if (!list.length) {
      if (!freeErr) { freeBox.appendChild(el('div', 'freemsg', 'no free provider presets listed yet')); }
      return;
    }
    list.forEach(function (p) { freeBox.appendChild(freeRowEl(p)); });
  }
  function freeRowEl(p) {
    var id = p.id, name = p.label || id;
    var row = el('div', 'freerow');
    row.setAttribute('data-id', id);
    // make the whole row draggable
    row.draggable = true;
    row.dataset.dragId = id;
    row.addEventListener('dragstart', function (e) {
      freeEdit.order = freeEdit.order || [];
      // remember which row we're dragging
      freeEdit.dragFrom = id;
      // mark the row as "dragging" for CSS
      row.classList.add('dragging');
      // allow the drag to proceed
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('text/plain', id);
    });
    row.addEventListener('dragend', function (e) {
      row.classList.remove('dragging');
    });
    // also make the head clickable for include/exclude (same as before)
    var head = el('div', 'freehead');
    var inc = el('input', 'setcheck');
    inc.type = 'checkbox';
    inc.id = 'free-inc-' + id;
    inc.checked = freeOwn.call(freeEdit.inc, id) ? freeEdit.inc[id] : freeCfg.exclude.indexOf(id) < 0;
    inc.title = 'include ' + name + ' in the auto-switch (off = excluded)';
    inc.addEventListener('change', function () { freeEdit.inc[id] = inc.checked; });
    var lab = el('label', 'freelab', name);
    lab.htmlFor = inc.id;
    if (p.notes) { lab.title = p.notes; }
    head.appendChild(inc);
    head.appendChild(lab);
    if (p.free_ready === true) {
      head.appendChild(el('span', 'freebadge ok', 'ready'));
    } else if (p.free_ready === false) {
      head.appendChild(el('span', 'freebadge bad', 'not ready' + (p.free_reason ? ': ' + p.free_reason : '')));
    }
    var stored = freeCfg.keysSet.indexOf(id) >= 0 || p.has_free_key === true;
    var del = !!freeEdit.del[id];
    if (p.keyless) {
      head.appendChild(el('span', 'freetag', 'no key needed'));
    } else {
      if (stored) { head.appendChild(el('span', del ? 'freetag bad' : 'freetag', del ? 'key removed on Save' : 'key set')); }
      if (p.has_env_key) { head.appendChild(el('span', 'freetag', (p.key_env || 'env key') + ' set in env')); }
      if (p.key_url && /^https?:\/\//i.test(String(p.key_url))) {
        var a = el('a', 'mdlink', 'Get a free key');   // target=_blank: the webview opens it outside
        a.href = String(p.key_url);
        a.target = '_blank';
        a.rel = 'noopener';
        head.appendChild(a);
      }
    }
    row.appendChild(head);
    var ins = el('div', 'freeins');
    if (!p.keyless) {
      var key = el('input', 'setin freekey');
      key.type = 'password';
      key.autocomplete = 'off';
      key.spellcheck = false;
      key.id = 'free-key-' + id;
      key.placeholder = stored && !del ? 'key set \u2014 type to replace' : 'paste a key';
      key.setAttribute('aria-label', 'API key for ' + name);
      if (freeEdit.keys[id]) { key.value = freeEdit.keys[id]; }   // survives a repaint; never displayed
      key.addEventListener('input', function () {
        if (key.value) { freeEdit.keys[id] = key.value; } else { delete freeEdit.keys[id]; }
      });
      ins.appendChild(key);
      if (stored) {
        var rm = el('button', 'hbtn', del ? 'keep key' : 'remove key');
        rm.type = 'button';
        rm.id = 'free-del-' + id;
        rm.title = del ? 'undo: keep the stored key' : 'delete the stored key on Save';
        rm.addEventListener('click', function () {
          if (freeEdit.del[id]) { delete freeEdit.del[id]; } else { freeEdit.del[id] = true; }
          freeDirty();
          freePaint();
          var again = document.getElementById('free-del-' + id);
          if (again) { again.focus(); }
        });
        ins.appendChild(rm);
      }
    }
    if (presetNeedsAcc(p)) {
      var acc = el('input', 'setin freeacc');
      acc.id = 'free-acc-' + id;
      acc.placeholder = 'account ID';
      acc.autocomplete = 'off';
      acc.spellcheck = false;
      acc.setAttribute('aria-label', 'account ID for ' + name);
      acc.value = freeOwn.call(freeEdit.acc, id) ? freeEdit.acc[id] : String(freeCfg.accounts[id] || '');
      acc.addEventListener('input', function () { freeEdit.acc[id] = acc.value; });
      ins.appendChild(acc);
    }
    if (ins.childNodes.length) { row.appendChild(ins); }

    // Models priority list for READY presets (only if server supports free_models)
    if (p.free_ready === true && freeCfg.models && typeof freeCfg.models === 'object') {
      row.appendChild(freeModelsEl(id, name));
    }

    return row;
  }
  // Models priority list UI for a preset (free_models)
  function freeModelsEl(presetId, presetName) {
    var wrap = el('div', 'freemodels');
    var head = el('div', 'freemodels-head');
    var toggle = el('button', 'freemodels-toggle', '▸');
    toggle.setAttribute('aria-expanded', 'false');
    toggle.setAttribute('aria-controls', 'freemodels-list-' + presetId);
    toggle.title = 'toggle models priority list';
    var label = el('span', '', 'Models (priority order — first is tried first)');
    head.appendChild(toggle);
    head.appendChild(label);
    wrap.appendChild(head);

    var list = el('div', 'freemodels-list');
    list.id = 'freemodels-list-' + presetId;
    list.hidden = true;   // collapsed; the first expand loads it
    wrap.appendChild(list);

    var addRow = el('div', 'freemodels-add');
    var input = el('input');
    input.type = 'text';
    input.placeholder = 'model id (from live list or custom)';
    input.setAttribute('list', 'freemodels-datalist-' + presetId);
    var datalist = el('datalist');
    datalist.id = 'freemodels-datalist-' + presetId;
    var addBtn = el('button', 'hbtn', 'Add');
    addBtn.type = 'button';
    var resetBtn = el('button', 'hbtn', 'Reset to default');
    resetBtn.type = 'button';
    addRow.appendChild(input);
    addRow.appendChild(datalist);
    addRow.appendChild(addBtn);
    addRow.appendChild(resetBtn);
    addRow.hidden = true;
    wrap.appendChild(addRow);

    var note = el('div', 'freemodels-note');
    wrap.appendChild(note);

    // State for this preset's models
    var modelsState = {
      loading: true,
      ready: false,   // order reflects the server/saved list (edits are safe)
      error: null,
      live: [],       // live model ids from server
      order: [],      // effective priority order (user override or default)
      defaultOrder: [] // built-in default from server
    };

    function render() {
      clear(list);
      if (modelsState.loading) {
        list.appendChild(el('div', 'freemodels-loading', 'loading…'));
        return;
      }
      if (modelsState.error) {
        list.appendChild(el('div', 'freemodels-note bad', 'load error: ' + modelsState.error));
      }
      // Show the priority order rows
      modelsState.order.forEach(function (modelId, idx) {
        var row = el('div', 'freemodel-row');
        var inp = el('input');
        inp.type = 'text';
        inp.value = modelId;
        inp.readOnly = true;
        inp.setAttribute('list', 'freemodels-datalist-' + presetId);
        row.appendChild(inp);
        // Up button
        var upBtn = el('button', 'hbtn', '↑');
        upBtn.type = 'button';
        upBtn.disabled = idx === 0;
        upBtn.title = 'move up';
        upBtn.addEventListener('click', function () {
          if (notReady()) { return; }
          if (idx > 0) {
            var tmp = modelsState.order[idx - 1];
            modelsState.order[idx - 1] = modelsState.order[idx];
            modelsState.order[idx] = tmp;
            saveModels(modelsState.order);
          }
        });
        row.appendChild(upBtn);
        // Down button
        var downBtn = el('button', 'hbtn', '↓');
        downBtn.type = 'button';
        downBtn.disabled = idx === modelsState.order.length - 1;
        downBtn.title = 'move down';
        downBtn.addEventListener('click', function () {
          if (notReady()) { return; }
          if (idx < modelsState.order.length - 1) {
            var tmp = modelsState.order[idx + 1];
            modelsState.order[idx + 1] = modelsState.order[idx];
            modelsState.order[idx] = tmp;
            saveModels(modelsState.order);
          }
        });
        row.appendChild(downBtn);
        // Remove button
        var rmBtn = el('button', 'hbtn', '×');
        rmBtn.type = 'button';
        rmBtn.title = 'remove';
        rmBtn.addEventListener('click', function () {
          if (notReady()) { return; }
          modelsState.order.splice(idx, 1);
          saveModels(modelsState.order);
        });
        row.appendChild(rmBtn);
        list.appendChild(row);
      });
      // Update datalist with live models
      clear(datalist);
      modelsState.live.forEach(function (m) {
        var opt = el('option');
        opt.value = m;
        datalist.appendChild(opt);
      });
    }

    var noteTimer = null;
    function showNote(msg, isError) {
      note.className = 'freemodels-note' + (isError ? ' bad' : ' ok');
      note.textContent = msg;
      if (noteTimer) { clearTimeout(noteTimer); }
      noteTimer = setTimeout(function () {
        noteTimer = null;
        note.textContent = '';
        note.className = 'freemodels-note';
      }, isError ? 8000 : 3000);
    }

    // Each click saves this preset at once (never via the main Save). One POST in
    // flight; clicks meanwhile only replace `pending`, posted when it resolves.
    var loaded = false;   // fetched on the first expand only
    var saving = false;
    var pending = null;
    function saveModels(sendList) {
      pending = sendList.slice();
      render();
      if (!saving) { flushSave(); }
    }
    function flushSave() {
      if (!pending) { return; }
      var sent = pending;
      pending = null;
      saving = true;
      var body = { free_models: {} };
      body.free_models[presetId] = sent;
      post('/api/config', body).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (d) {
          d = d || {};
          if (!r.ok) { d.ok = false; }
          if (!d.ok && !d.error) { d.error = 'failed (HTTP ' + r.status + ')'; }
          return d;
        });
      }).then(function (d) {
        saving = false;
        if (!d.ok) {
          pending = null;
          showNote('failed: ' + (d.error || 'unknown'), true);
          loadModels();   // show what the server actually has
          return;
        }
        if (freeCfg.models && typeof freeCfg.models === 'object') {
          if (sent.length) { freeCfg.models[presetId] = sent.slice(); } else { delete freeCfg.models[presetId]; }
        }
        if (pending) { flushSave(); } else { showNote(sent.length ? 'saved' : 'reset to default'); }
      }).catch(function (e) {
        saving = false;
        pending = null;
        showNote('failed: ' + ((e && e.message) || e), true);
        loadModels();
      });
    }

    function loadModels() {
      modelsState.loading = true;
      modelsState.ready = false;
      modelsState.error = null;
      render();
      var saved = (freeCfg.models && Array.isArray(freeCfg.models[presetId])) ? freeCfg.models[presetId].slice() : null;
      var chatId = (typeof state !== 'undefined' && state.chat) ? state.chat : 'main';
      fetch(API + '/api/free/models?preset=' + encodeURIComponent(presetId) + '&session=' + encodeURIComponent(chatId))
        .then(function (r) { return r.json(); })
        .then(function (d) {
          d = d || {};
          modelsState.loading = false;
          modelsState.defaultOrder = Array.isArray(d.default) ? d.default.slice() : [];
          if (!d.ok) {
            modelsState.error = d.error || 'unknown error';
            // Still allow editing with whatever we have
            modelsState.live = [];
            modelsState.order = saved || modelsState.defaultOrder.slice();
            loaded = false;   // re-expanding retries after an error
          } else {
            modelsState.live = Array.isArray(d.models) ? d.models.slice() : [];
            modelsState.order = Array.isArray(d.order) ? d.order.slice() : (saved || modelsState.defaultOrder.slice());
          }
          modelsState.ready = true;   // the server answered: order/default are real
          render();
        })
        .catch(function (e) {
          modelsState.loading = false;
          modelsState.error = (e && e.message) || String(e);
          modelsState.live = [];
          modelsState.order = saved || [];
          modelsState.defaultOrder = [];
          // unreachable server: only a locally known saved list is safe to edit
          modelsState.ready = !!saved;
          loaded = false;
          render();
        });
    }

    // Until this preset's list has loaded, order/defaultOrder are [] — an edit
    // now would save [val] (or reset to an empty default) over the user's
    // saved priority. Ignore it with a short note instead.
    function notReady() {
      if (!modelsState.loading && modelsState.ready) { return false; }
      showNote(modelsState.loading ? 'loading\u2026 try again in a moment'
        : 'model list not loaded \u2014 collapse and expand to retry', true);
      return true;
    }

    // Add button handler
    addBtn.addEventListener('click', function () {
      if (notReady()) { return; }
      var val = input.value.trim();
      if (!val) { return; }
      if (modelsState.order.indexOf(val) !== -1) { showNote(val + ' is already in the list', true); return; }
      // Add to the end of the priority list
      modelsState.order.push(val);
      input.value = '';
      saveModels(modelsState.order);
    });

    // Reset to default: post [] (drops the override, pins nothing) and show the built-in order
    resetBtn.addEventListener('click', function () {
      if (notReady()) { return; }
      modelsState.order = modelsState.defaultOrder.slice();
      saveModels([]);
    });

    // Toggle collapse/expand; fetched on the first expand only (no requests on paint)
    toggle.addEventListener('click', function () {
      var open = list.hidden === true;
      list.hidden = !open;
      addRow.hidden = !open;
      toggle.textContent = open ? '▼' : '▸';
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
      if (open && !loaded) {
        loaded = true;
        loadModels();
      }
    });

    return wrap;
  }

  // only what changed goes into the Save body; an old server gets none of it
  function freeBodyInto(body) {
    if (!freeCfg.supported) { return; }
    var keys = {};
    Object.keys(freeEdit.del).forEach(function (id) { keys[id] = ''; });
    Object.keys(freeEdit.keys).forEach(function (id) {
      if (freeEdit.keys[id]) { keys[id] = freeEdit.keys[id]; }      // a new key beats a removal
    });
    if (Object.keys(keys).length) { body.free_keys = keys; }
    var accIds = Object.keys(freeEdit.acc);
    if (accIds.length) {
      var accs = {};
      Object.keys(freeCfg.accounts).forEach(function (id) { accs[id] = freeCfg.accounts[id]; });
      accIds.forEach(function (id) {
        var v = String(freeEdit.acc[id]).trim();
        if (v) { accs[id] = v; } else { delete accs[id]; }
      });
      body.free_accounts = accs;
    }
    var incIds = Object.keys(freeEdit.inc);
    if (incIds.length) {
      var ex = freeCfg.exclude.filter(function (id) { return !freeOwn.call(freeEdit.inc, id); });
      incIds.forEach(function (id) { if (!freeEdit.inc[id]) { ex.push(id); } });
      body.free_exclude = ex;
    }
    // user drag reorder becomes the effective free_order for save
    if (freeEdit.order && freeEdit.order !== null) {
      body.free_order = freeEdit.order;
    }
    // free_models is NOT sent here: the models editor saves each preset on its own
  }
  // the preset picker's 'Free (auto-switch all)' entry
  function presetFreeInfo() {
    clear(presetInfo);
    presetInfo.classList.remove('bad');
    presetInfo.textContent = 'provider free: switches across the providers ticked in the Free pool \u2014 add their keys there, then Save';
  }
  function presetApplyFree() {
    fProvider.value = 'free';
    fProvider.dispatchEvent(new Event('change', { bubbles: true }));   // shows the Free pool
    fBaseIn.value = '';
    modelIn.value = 'auto';
    clear(modelList);
    presetFreeInfo();
  }
  freeToggle(false);
