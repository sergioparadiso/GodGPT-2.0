/* GodGPT2 chat webview — boot.js. boot: runs LAST so every function above exists.
 * Plain classic script (no build step): top-level vars/functions are globals
 * shared with the other webview/*.js files, loaded in order after md.js. */
'use strict';

  // ---------- global error trap: a thrown error must not die silently -------
  // cons() is a core.js global by the time this file runs (load order). Each
  // handler is wrapped so the trap itself can never throw and mask the error.
  window.addEventListener('error', function (e) {
    try {
      cons('script error: ' + ((e && e.message) || 'unknown'), 'bad');
    } catch (err) { /* the trap must not throw */ }
  });
  window.addEventListener('unhandledrejection', function (e) {
    try {
      var r = e && e.reason;
      cons('unhandled: ' + ((r && r.message) || String(r || 'unknown')), 'bad');
    } catch (err) { /* the trap must not throw */ }
  });

  showTab('chat');
  restoreQueue();    // messages queued before a reload/restart come back
  renderQueue();
  renderChatBar();   // show the main chip + [+] before the first /api/state lands
  setGears(state.gears);   // restore the focus/gears preference
  setThinking(state.showThinking);   // restore the thinking-stream preference
  connect();
  refreshState();
  // a queue restored after a reload: if the server turns out to be idle (the
  // run it waited on already ended) nothing else would ever send it
  setTimeout(function () { if (state.queue.length) { flushQueue(); } }, 2500);
  // Composer focus on open: desktop only. On a touch device (VS Code for web
  // on a tablet) auto-focusing a textarea raises the soft keyboard before the
  // user ever tapped anything — and it is hard to dismiss; a tap on the
  // composer focuses it just as well.
  if (!('ontouchstart' in window)) { ta.focus(); }
