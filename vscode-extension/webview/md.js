/* Tiny safe markdown renderer for the GodGPT2 webview.
 * No innerHTML anywhere: builds DOM nodes only, so the VS Code CSP
 * (script-src = webview cspSource, no unsafe-inline) is never violated.
 * Blocks: fenced code (``` / ~~~), ATX + "===" setext headings, paragraphs
 * (single newlines become <br> — chat text is written line by line),
 * recursive blockquotes, nested bullet/ordered/task lists, GFM pipe
 * tables with alignment, horizontal rules.
 * Inline: `code` (1-3 backticks), **bold**, *italic*, ***both***,
 * ~~strike~~, [text](url), ![alt](https-img), <autolinks>, bare URLs,
 * backslash escapes. Links are http/https/mailto only; images follow the
 * webview CSP (https: + data:image only, otherwise shown as a link).
 * Exposes window.mdRender(text, container, noRemote) which replaces the
 * content. noRemote: a remote image becomes a link, so nothing loads by itself. */
(function () {
  'use strict';

  function n(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) { e.className = cls; }
    if (text !== undefined && text !== null) { e.textContent = String(text); }
    return e;
  }

  function safeHref(u) {
    return /^(https?:|mailto:|#|\/)/i.test(String(u || '').trim());
  }

  function linkNode(text, href) {
    var a = document.createElement('a');
    a.href = String(href);
    a.target = '_blank';
    a.rel = 'noopener';
    a.className = 'mdlink';
    // autolink text == the url itself: plain text, or inline() would re-link it forever
    if (String(text) === String(href)) { a.textContent = String(text); }
    else { inline(a, text); }
    return a;
  }

  // CSP is "img-src data: https:" — an http image would be blocked, so a
  // non-https/data source degrades to a plain link instead of a broken icon.
  var noRemoteImg = false;   // set by render() for the whole pass, nested inline too
  function imgNode(alt, src) {
    src = String(src || '').trim();
    if ((!noRemoteImg && /^https:\/\//i.test(src)) || /^data:image\//i.test(src)) {
      var im = document.createElement('img');
      im.src = src;
      im.alt = alt || '';
      im.className = 'mdimg';
      im.setAttribute('loading', 'lazy');
      im.addEventListener('click', function () { im.classList.toggle('zoom'); });
      return im;
    }
    return linkNode(alt || src, safeHref(src) ? src : '#');
  }

  // ---------- inline pass ----------
  // One scan regex jumps between candidate positions and every token regex
  // is sticky (/y) against the full string, so long paragraphs (streaming
  // bubbles can be 10k+ chars) stay linear — no per-token slicing.
  var SCAN = /[`!<[*_~\\\n]|https?:\/\//g;
  // opening run must be maximal ((?!`)): a stray ``` with no matching closer
  // stays literal text, like CommonMark, instead of a degenerate `+` span
  var T_CODE = /(`{1,3})(?!`)\s*([^\n]+?)\s*\1(?!`)/y;
  var T_IMG = /!\[([^\]]*)\]\(\s*([^)\s]+)(?:\s+"[^"]*")?\s*\)/y;
  var T_LINK = /\[([^\]]*)\]\(\s*([^)\s]+)(?:\s+"[^"]*")?\s*\)/y;
  var T_AUTO = /<((?:https?|mailto):[^>\s]+)>/y;
  var T_URL = /https?:\/\/[^\s<>"')\]]+/y;
  var T_DEL = /~~(?=\S)([\s\S]*?\S)~~/y;
  var T_B3 = /\*\*\*(?=\S)([\s\S]*?\S)\*\*\*/y;
  var T_B2 = /\*\*(?=\S)([\s\S]*?\S)\*\*/y;
  var T_I1 = /\*(?=\S)([^*\n]*?\S)\*/y;
  var T_U2 = /__(?=\S)([\s\S]*?\S)__(?!\w)/y;
  var T_U1 = /(?<![A-Za-z0-9_])_(?=\S)([^_\n]*?\S)_(?!\w)/y;

  function inline(parent, s) {
    s = String(s == null ? '' : s);
    var i = 0, buf = '', m;
    function flush() { if (buf) { parent.appendChild(document.createTextNode(buf)); buf = ''; } }
    function at(p) { T_CODE.lastIndex = T_IMG.lastIndex = T_LINK.lastIndex = T_AUTO.lastIndex =
      T_URL.lastIndex = T_DEL.lastIndex = T_B3.lastIndex = T_B2.lastIndex = T_I1.lastIndex =
      T_U2.lastIndex = T_U1.lastIndex = p; }
    while (i < s.length) {
      SCAN.lastIndex = i;
      m = SCAN.exec(s);
      var p = m ? m.index : s.length;
      buf += s.slice(i, p);
      if (p === s.length) { break; }
      at(p);
      var ch = s.charAt(p);
      var used = 0;

      if (ch === '\n') {                       // chat-style hard break
        flush(); parent.appendChild(n('br', 'mdbr')); used = 1;
      } else if (ch === '\\' && /[\\`*_{}[\]()#+\-.!|~>]/.test(s.charAt(p + 1) || '')) {
        buf += s.charAt(p + 1); used = 2;      // backslash escape
      } else if (ch === '`' && (m = T_CODE.exec(s))) {          // `code` / ``code``
        flush(); parent.appendChild(n('code', 'mdcode', m[2])); used = m[0].length;
      } else if (ch === '!' && (m = T_IMG.exec(s))) {           // ![alt](url)
        flush(); parent.appendChild(imgNode(m[1], m[2])); used = m[0].length;
      } else if (ch === '[' && (m = T_LINK.exec(s))) {          // [text](url)
        flush();
        var href = m[2];
        parent.appendChild(safeHref(href) ? linkNode(m[1], href) : n('span', null, m[0]));
        used = m[0].length;
      } else if (ch === '<' && (m = T_AUTO.exec(s))) {          // <https://autolink>
        flush(); parent.appendChild(linkNode(m[1], m[1])); used = m[0].length;
      } else if ((ch === 'h' || ch === 'H') && (m = T_URL.exec(s))) {   // bare url
        var url = m[0].replace(/[.,;:!?]+$/, '');               // trailing punct isn't part of it
        flush(); parent.appendChild(linkNode(url, url)); used = url.length;
      } else if (ch === '~' && (m = T_DEL.exec(s))) {           // ~~strike~~
        flush(); var de = n('del', 'mddel'); inline(de, m[1]); parent.appendChild(de); used = m[0].length;
      } else if (ch === '*' && ((m = T_B3.exec(s)) || (m = T_B2.exec(s)) || (m = T_I1.exec(s)))) {
        flush();
        var node = (m[0].indexOf('***') === 0) ? n('strong', null) :
               (m[0].indexOf('**') === 0) ? n('strong', null) : n('em', null);
        if (m[0].indexOf('***') === 0) { node.appendChild(n('em', null, m[1])); }
        else { inline(node, m[1]); }           // nested emphasis inside bold/italic
        parent.appendChild(node);
        used = m[0].length;
      } else if (ch === '_' && ((m = T_U2.exec(s)) || (m = T_U1.exec(s)))) {
        flush();
        var node2 = m[0].indexOf('__') === 0 ? n('strong', null) : n('em', null);
        inline(node2, m[1]);
        parent.appendChild(node2);
        used = m[0].length;
      }

      if (!used) { buf += ch; i = p + 1; } else { i = p + used; }
    }
    flush();
  }

  // ---------- fenced code ----------
  function codeBlock(lang, lines) {
    var wrap = n('div', 'mdcode-wrap');
    var head = n('div', 'mdcode-head');
    head.appendChild(n('span', 'mdcode-lang', lang || 'code'));
    var copy = n('button', 'mdcode-copy', 'copy');
    var pre = n('pre', 'mdcode-pre');
    var code = n('code', null, lines.join('\n'));
    pre.appendChild(code);
    copy.addEventListener('click', function () {
      var done = function () { copy.textContent = 'copied'; setTimeout(function () { copy.textContent = 'copy'; }, 1200); };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(lines.join('\n')).then(done, function () {
          // md.js loads before core.js: toast exists only as a global by the
          // time a click runs, so guard the reference
          if (typeof toast === 'function') { toast('copy failed \u2014 select and copy manually', 'bad'); }
        });
      }
    });
    head.appendChild(copy);
    wrap.appendChild(head);
    wrap.appendChild(pre);
    return wrap;
  }

  // ---------- block helpers ----------
  var RE_FENCE = /^\s{0,3}(`{3,}|~{3,})[ \t]*([^\s`~]*)[^\n]*$/;
  var RE_HEAD = /^\s{0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$/;
  var RE_HR = /^\s{0,3}((\*\s*){3,}|(-\s*){3,}|(_\s*){3,})$/;
  var RE_QUOTE = /^\s{0,3}>/;
  var RE_ITEM = /^([ \t]*)([-*+]|\d{1,9}[.)])[ \t]+(.*)$/;

  function indentOf(ln) {
    var m = /^([ \t]*)/.exec(ln);
    return (m ? m[1] : '').replace(/\t/g, '    ').length;
  }
  function itemAt(ln) { return RE_ITEM.test(ln) ? RE_ITEM.exec(ln) : null; }
  function isBlockStart(ln) {
    return !ln.trim() || RE_FENCE.test(ln) || RE_HEAD.test(ln) || RE_HR.test(ln) ||
           RE_QUOTE.test(ln) || (itemAt(ln) && indentOf(ln) < 4);
  }

  // GFM pipe table: header row + |---|:--:| delimiter row + body rows.
  function splitRow(ln) {
    var s = ln.trim().replace(/^\|/, '').replace(/\|$/, '');
    var out = [], cur = '';
    for (var k = 0; k < s.length; k++) {
      if (s.charAt(k) === '\\' && s.charAt(k + 1) === '|') { cur += '|'; k++; }
      else if (s.charAt(k) === '|') { out.push(cur); cur = ''; }
      else { cur += s.charAt(k); }
    }
    out.push(cur);
    return out;
  }
  function tableAt(lines, i) {
    if (i + 1 >= lines.length || lines[i].indexOf('|') < 0) { return null; }
    var delim = splitRow(lines[i + 1]);
    if (!delim.length) { return null; }
    var aligns = [];
    for (var k = 0; k < delim.length; k++) {
      var c = delim[k].trim();
      if (!/^:?-{1,}:?$/.test(c)) { return null; }
      aligns.push(c.charAt(0) === ':' && c.charAt(c.length - 1) === ':' ? 'center' :
                  c.charAt(c.length - 1) === ':' ? 'right' :
                  c.charAt(0) === ':' ? 'left' : '');
    }
    var head = splitRow(lines[i]);
    var rows = [], j = i + 2;
    while (j < lines.length && lines[j].trim() && lines[j].indexOf('|') >= 0 &&
           !RE_FENCE.test(lines[j])) { rows.push(splitRow(lines[j])); j++; }

    var wrap = n('div', 'mdtable-wrap');
    var tbl = n('table', 'mdtable');
    var thead = n('thead');
    var htr = n('tr');
    for (k = 0; k < aligns.length; k++) {
      var th = n('th');
      if (aligns[k]) { th.style.textAlign = aligns[k]; }
      inline(th, (head[k] || '').trim());
      htr.appendChild(th);
    }
    thead.appendChild(htr);
    tbl.appendChild(thead);
    var tbody = n('tbody');
    for (var r = 0; r < rows.length; r++) {
      var tr = n('tr');
      for (k = 0; k < aligns.length; k++) {
        var td = n('td');
        if (aligns[k]) { td.style.textAlign = aligns[k]; }
        inline(td, (rows[r][k] || '').trim());
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }
    tbl.appendChild(tbody);
    wrap.appendChild(tbl);
    return { node: wrap, next: j };
  }

  // Nested list: consumes lines at `indent` plus deeper-indented blocks that
  // belong to the last item (recursively, so ul-in-ol-in-ul all work).
  function readList(lines, i, indent, box) {
    var first = itemAt(lines[i]);
    var ordered = /^\d/.test(first[2]);
    var list = n(ordered ? 'ol' : 'ul', 'mdlist');
    if (ordered) {
      var num = parseInt(first[2], 10);
      if (num && num !== 1) { list.setAttribute('start', String(num)); }
    }
    var lastLi = null;
    while (i < lines.length) {
      var ln = lines[i];
      if (!ln.trim()) {
        // blank line: the list survives only if a sibling item or a deeper
        // continuation follows (a "loose" list); otherwise it ends here.
        var j = i + 1;
        while (j < lines.length && !lines[j].trim()) { j++; }
        if (j < lines.length) {
          var nind = indentOf(lines[j]);
          if ((itemAt(lines[j]) && nind >= indent) || (lastLi && nind >= indent + 2)) { i = j; continue; }
        }
        break;
      }
      var m = itemAt(ln);
      var ind = indentOf(ln);
      if (m && ind < indent) { break; }                       // dedent: parent's turn
      if (m && ind <= indent + 1) {                           // sibling item
        if (/^\d/.test(m[2]) !== ordered) { break; }          // bullets <-> numbers: a new list
        lastLi = n('li', 'mdli');
        var body = m[3];
        var task = /^\[([ xX])\][ \t]+/.exec(body);
        if (task) {
          lastLi.className = 'mdli mdtask';
          var cb = document.createElement('input');
          cb.type = 'checkbox';
          cb.className = 'mdcheck';
          cb.checked = task[1] !== ' ';
          cb.disabled = true;                                 // display only
          lastLi.appendChild(cb);
          body = body.slice(task[0].length);
        }
        inline(lastLi, body);
        list.appendChild(lastLi);
        i++;
      } else if (lastLi && (ind > indent || (m && ind > indent + 1))) {
        // deeper block owned by the last item: gather, dedent one level, re-parse there
        var sub = [];
        var dedent = -1;                       // indent of the first sub line = one level
        while (i < lines.length) {
          var s2 = lines[i];
          if (!s2.trim()) {
            var k = i + 1;
            while (k < lines.length && !lines[k].trim()) { k++; }
            if (k < lines.length && indentOf(lines[k]) > indent) { sub.push(''); i++; continue; }
            break;
          }
          var s2ind = indentOf(s2);
          if (s2ind <= indent) { break; }
          if (dedent < 0) { dedent = s2ind; }
          var lead = /^[ \t]*/.exec(s2)[0].length;
          sub.push(s2.slice(Math.min(dedent, lead)));         // one level off
          i++;
        }
        parseBlocks(sub, lastLi);
      } else {
        break;                                                // unrelated line
      }
    }
    box.appendChild(list);
    return i;
  }

  // ---------- block pass ----------
  function parseBlocks(lines, box) {
    var i = 0;
    while (i < lines.length) {
      var ln = lines[i];

      // fenced code block (``` or ~~~); an unclosed fence (mid-stream) still renders
      var f = RE_FENCE.exec(ln);
      if (f) {
        var fence = f[1].charAt(0), body = [];
        // the closing fence must be at least as long as the opening one, so a
        // 4-backtick block can hold a 3-backtick block without closing early
        var closeRe = new RegExp('^\\s{0,3}' + (fence === '`' ? '`' : '~') + '{' + f[1].length + ',}\\s*$');
        var j = i + 1;
        while (j < lines.length && !closeRe.test(lines[j])) {
          body.push(lines[j]); j++;
        }
        var hasBody = false;
        for (var k = 0; k < body.length; k++) { if (body[k].trim()) { hasBody = true; break; } }
        if (j >= lines.length && !hasBody) {
          // unclosed fence with no real body: a stray ``` line is content, not
          // an empty code box — render it literally (mid-stream, the next
          // chunk's body lines turn it into a real block on the next render)
          var sp = n('p', 'mdp');
          inline(sp, ln.trim());
          box.appendChild(sp);
          i++;
          continue;
        }
        i = j + 1;  // skip closing fence (or run out)
        box.appendChild(codeBlock(f[2], body));
        continue;
      }

      // ATX heading: # .. ###### -> h3..h6 (never out-shout the UI chrome)
      var h = RE_HEAD.exec(ln);
      if (h) {
        var he = n('h' + Math.min(h[1].length + 2, 6), 'mdh');
        inline(he, h[2]);
        box.appendChild(he);
        i++;
        continue;
      }

      // "===" setext heading (--- is left to the HR rule: too ambiguous)
      if (ln.trim() && !isBlockStart(ln) && i + 1 < lines.length && /^\s{0,3}=+\s*$/.test(lines[i + 1])) {
        var he2 = n('h3', 'mdh');
        inline(he2, ln.trim());
        box.appendChild(he2);
        i += 2;
        continue;
      }

      // horizontal rule
      if (RE_HR.test(ln)) { box.appendChild(n('hr', 'mdhr')); i++; continue; }

      // table (header + |---| delimiter)
      var t = tableAt(lines, i);
      if (t) { box.appendChild(t.node); i = t.next; continue; }

      // blockquote: recursive, so lists/code/headings inside a quote work
      if (RE_QUOTE.test(ln)) {
        var q = [];
        while (i < lines.length && lines[i].trim() &&
               (RE_QUOTE.test(lines[i]) || (!isBlockStart(lines[i]) && q.length))) {
          q.push(lines[i].replace(/^\s{0,3}>\s?/, '')); i++;
        }
        var bq = n('blockquote', 'mdbq');
        parseBlocks(q, bq);
        box.appendChild(bq);
        continue;
      }

      // list (bullet or numbered, nestable, task items)
      var it = itemAt(ln);
      if (it && indentOf(ln) < 4) { i = readList(lines, i, indentOf(ln), box); continue; }

      // blank line
      if (!ln.trim()) { i++; continue; }

      // paragraph: merge soft-wrapped lines until a blank line or block start
      var para = [ln];
      i++;
      while (i < lines.length && lines[i].trim() && !isBlockStart(lines[i]) &&
             !(indentOf(lines[i]) >= 4 && para.length === 1)) {
        para.push(lines[i].replace(/^\s+/, ''));
        i++;
      }
      var p = n('p', 'mdp');
      inline(p, para.join('\n'));
      box.appendChild(p);
    }
  }

  function render(text, box, noRemote) {
    box.textContent = '';
    noRemoteImg = !!noRemote;
    try { parseBlocks(String(text == null ? '' : text).split('\n'), box); }
    finally { noRemoteImg = false; }
  }

  window.mdRender = render;
})();
