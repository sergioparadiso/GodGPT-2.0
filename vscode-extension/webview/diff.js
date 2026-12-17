/* GodGPT2 chat webview — diff.js. diff viewer (openDiff rows in the log).
 * Plain classic script (no build step): top-level vars/functions are globals
 * shared with the other webview/*.js files, loaded in order after md.js. */
'use strict';

  // ---------- diff viewer ----------
  // The colored diff lines, shared by the standalone diff card and the
  // review-first approval card (which used to call this missing function and
  // threw ReferenceError, silently killing every approval card).
  function diffBody(text) {
    var body = el('div', 'diffbody');
    String(text || '').split('\n').forEach(function (l) {
      var cls = 'difflat';
      if (l.charAt(0) === '+' && l.slice(0, 3) !== '+++') { cls += ' add'; }
      else if (l.charAt(0) === '-' && l.slice(0, 3) !== '---') { cls += ' del'; }
      else if (/^@@/.test(l)) { cls += ' hunk'; }
      body.appendChild(el('div', cls, l || ' '));
    });
    return body;
  }

  function diffCard(path, text) {
    var card = el('div', 'diffcard');
    var head = el('div', 'diffhead');
    var fileEl = el('span', 'difffile difflink', '✎ ' + path);
    fileEl.title = 'Open this file\u2019s diff in the editor';
    fileEl.addEventListener('click', function (ev) {
      ev.stopPropagation();
      if (vscodeApi) { vscodeApi.postMessage({ type: 'openDiff', path: String(path) }); }
      else { cons('not running inside VS Code — cannot open the diff', 'warn'); }
    });
    makeClickable(fileEl);
    head.appendChild(fileEl);
    var adds = 0, dels = 0;
    String(text || '').split('\n').forEach(function (l) {
      if (l.charAt(0) === '+' && l.slice(0, 3) !== '+++') { adds++; }
      else if (l.charAt(0) === '-' && l.slice(0, 3) !== '---') { dels++; }
    });
    head.appendChild(el('span', 'diffstat', '+' + adds + ' −' + dels));
    // cross-chat review: hand this exact diff to a fresh reviewer chat — a
    // second, independent context with a read-only kit audits it (roadmap #8)
    var revBtn = el('button', 'revbtn', '🔍 Review');
    revBtn.title = 'Open a reviewer chat (read-only) and have it audit this diff';
    revBtn.addEventListener('click', function (ev) {
      ev.stopPropagation();
      reviewDiff(String(path || ''), String(text || ''));
    });
    head.appendChild(revBtn);
    card.appendChild(head);
    var det = el('details', 'diffdet');
    var sum = el('summary', undefined, adds + ' added · ' + dels + ' removed');
    det.appendChild(sum);
    det.appendChild(diffBody(text));
    card.appendChild(det);
    push(card);
    scrollToBottom();
  }
