/* GodGPT2 chat webview — shortcuts.js. global shortcuts: Alt+1..7 tabs, Ctrl/Cmd+L clears the view.
 * Plain classic script (no build step): top-level vars/functions are globals
 * shared with the other webview/*.js files, loaded in order after md.js. */
'use strict';

  // ---------- global shortcuts: Alt+1..7 tabs, Ctrl/Cmd+L clears the view ----
  document.addEventListener('keydown', function (e) {
    if (e.altKey && !e.ctrlKey && !e.metaKey && /^[1-7]$/.test(e.key)) {
      showTab(TAB_KEYS[Number(e.key) - 1]);
      e.preventDefault();
    } else if ((e.ctrlKey || e.metaKey) && (e.key === 'l' || e.key === 'L')) {
      // Ctrl+L wipes the whole log — never fire it while the user is typing
      // (same guard as the Esc/stop handler in chat.js)
      var tag = ((document.activeElement || {}).tagName || '').toLowerCase();
      if (tag === 'textarea' || tag === 'input' || tag === 'select') { return; }
      clearBtn.click();
      e.preventDefault();
    }
  });
