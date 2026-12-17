/* GodGPT2 chat webview — plan.js. pinned plan panel: render the live todo checklist (skeleton lives in core.js).
 * Plain classic script (no build step): top-level vars/functions are globals
 * shared with the other webview/*.js files, loaded in order after md.js. */
'use strict';

  // ---------- pinned plan panel ----------
  function renderPlan() {
    var items = state.plan || [];
    clear(planBody);
    if (!items.length) {
      planPanel.classList.add('hidden');
      state.planFolded = false;
      return;
    }
    planPanel.classList.remove('hidden');
    var done = 0, cur = null;
    items.forEach(function (it) {
      var rowEl = el('div', 'planrow st-' + (it.status || 'pending'));
      var box = el('span', 'planbox',
        it.status === 'done' ? '✔' : it.status === 'doing' ? '▶' : it.status === 'failed' ? '✖' : '·');
      rowEl.appendChild(box);
      rowEl.appendChild(el('span', 'plantext', it.content || ''));
      planBody.appendChild(rowEl);
      if (it.status === 'done') { done++; }
      if (it.status === 'doing' && !cur) { cur = it; }
    });
    planCount.textContent = done + '/' + items.length;
    // a finished plan (all done, or the run ended) folds to its head line ONCE;
    // a click re-opens it and that choice holds until the next live plan
    var ended = done === items.length || !state.busy;
    if (ended && !state.planFolded) { state.planFolded = true; state.planOpen = false; }
    else if (!ended && state.planFolded) { state.planFolded = false; state.planOpen = true; }
    planPanel.classList.toggle('collapsed', !state.planOpen);
    planChev.textContent = state.planOpen ? '▾' : '▸';
    var sum = '';
    if (!state.planOpen) {
      sum = done === items.length ? 'all done' : (cur ? String(cur.content || '') : (items.length - done) + ' left');
    }
    planSum.textContent = sum;
    planHead.title = state.planOpen ? 'collapse the plan' : 'expand the plan';
    planHead.setAttribute('aria-expanded', state.planOpen ? 'true' : 'false');
  }

  function planEvent(d) {
    if (d.worker) { return; }   // workers' checklists belong to the Agents tab
    state.plan = d.items || [];
    renderPlan();
  }
