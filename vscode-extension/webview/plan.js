/* GodGPT2 chat webview — plan.js. pinned plan panel: render the live todo checklist (skeleton lives in core.js).
 * Plain classic script (no build step): top-level vars/functions are globals
 * shared with the other webview/*.js files, loaded in order after md.js. */
'use strict';

  // ---------- pinned plan panel ----------
  // A run boundary (done -> the next queued/inbox run a moment later) is not
  // the end of the work: folding there and re-opening on the next busy flip
  // made the strip jump the whole chat between every message. The plan
  // folds only once the chat has stayed idle this long.
  var PLAN_FOLD_GRACE_MS = 1500;
  var planFoldTimer = 0;

  function renderPlan() {
    var items = state.plan || [];
    if (planFoldTimer) { clearTimeout(planFoldTimer); planFoldTimer = 0; }
    clear(planBody);
    if (!items.length) {
      planPanel.classList.add('hidden');
      state.planFolded = false;
      state.planFresh = false;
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
    // a finished plan (all done, or the chat idle past the grace) folds to its
    // head line ONCE; only a CHANGED plan re-opens it, never a busy flip. A
    // click re-opens it and that choice holds until the next change.
    var idle = state.busy ? 0 : Date.now() - (state.idleAt || 0);
    var ended = done === items.length || idle >= PLAN_FOLD_GRACE_MS;
    if (ended && !state.planFolded) { state.planFolded = true; state.planOpen = false; }
    else if (!ended && state.planFolded && state.planFresh) { state.planFolded = false; state.planOpen = true; }
    state.planFresh = false;
    if (!ended && !state.busy) {
      // idle, but still inside the grace: look again once it has passed
      planFoldTimer = setTimeout(function () { planFoldTimer = 0; renderPlan(); },
        PLAN_FOLD_GRACE_MS - idle + 20);
    }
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
    var items = d.items || [];
    // an unchanged re-emit (todo called with the same plan, an SSE replay)
    // repaints nothing and must not re-open a folded strip
    if (JSON.stringify(items) === JSON.stringify(state.plan || [])) { return; }
    state.plan = items;
    state.planFresh = true;
    renderPlan();
  }
