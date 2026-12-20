"""The phone chat page: GET /m on the --serve server (serve.py).

One self-contained HTML document, no build step and no external assets: it
talks to the same JSON + SSE API as the VS Code webview (/api/state,
/api/history, /api/events, /api/run, /api/stop, /api/approve, /api/ask,
/api/chats, /api/chat/new, /api/sessions, /api/session/new|open). The look
follows llama-server's web UI (neutral dark/light, plain replies, a rounded
composer card, a side drawer) and shows each model call's speed from the
'speed' event (llm.speed_of).

It lives in a .py module (not an .html file) because the extension's bundle
copies only .py/.md/.json from this package. Model and tool text reaches the
DOM only escaped (esc → md adds fixed tags) or as textContent — never raw.
"""

LOCKED_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:,">
<title>GodGPT — locked</title>
<style>body{font:16px/1.5 system-ui,sans-serif;margin:0;padding:32px 20px;
background:#0f0f0f;color:#e5e5e5}code{background:#262626;padding:2px 5px;border-radius:4px}</style>
</head><body>
<h2>GodGPT: access token needed</h2>
<p>Open the <code>/m?t=…</code> link that the server printed in its console when it
started. The link signs this browser in; after that, <code>/m</code> is enough.</p>
<p>If the token was changed (the file <code>~/.godgpt/remote_token</code> on the PC
was deleted), open the new link the server printed.</p>
</body></html>
"""

LOGIN_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0f0f0f" media="(prefers-color-scheme: dark)">
<meta name="theme-color" content="#fafafa" media="(prefers-color-scheme: light)">
<link rel="icon" href="data:,">
<title>GodGPT · sign in</title>
<style>
:root{--bg:#0f0f0f;--fg:#fafafa;--field:#212121;--line:#2b2b2b;--muted:#a3a3a3;--bad:#f87171}
@media (prefers-color-scheme: light){:root{--bg:#fafafa;--fg:#0a0a0a;--field:#fff;--line:#e5e5e5;--muted:#737373;--bad:#dc2626}}
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:var(--bg);color:var(--fg);
font:16px/1.5 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{min-height:100%;display:flex;align-items:center;justify-content:center;padding:24px}
form{width:100%;max-width:22rem}
h1{font-size:26px;margin:0 0 4px;text-align:center}
p{color:var(--muted);text-align:center;margin:0 0 22px;font-size:14px}
label{display:block;font-size:13px;color:var(--muted);margin:0 4px 4px}
input{width:100%;font:inherit;color:inherit;background:var(--field);border:1px solid var(--line);
border-radius:12px;padding:12px 14px;margin:0 0 14px;outline:none}
input:focus{border-color:var(--muted)}
button{width:100%;font:inherit;font-weight:600;padding:12px;border-radius:999px;border:0;
background:var(--fg);color:var(--bg);cursor:pointer;margin-top:6px}
button:disabled{opacity:.5}
#err{color:var(--bad);font-size:14px;text-align:center;min-height:1.5em;margin-top:12px}
</style></head>
<body><main><form id="f" autocomplete="on">
<h1>GodGPT</h1><p>sign in to the chat on your PC</p>
<label for="u">User</label>
<input id="u" name="username" autocomplete="username" autocapitalize="off" autocorrect="off" spellcheck="false" required>
<label for="pw">Password</label>
<input id="pw" name="password" type="password" autocomplete="current-password" required>
<button id="go" type="submit">Sign in</button>
<div id="err" role="alert"></div>
</form></main>
<script>
var f = document.getElementById('f'), go = document.getElementById('go'), err = document.getElementById('err');
f.addEventListener('submit', function (e) {
  e.preventDefault();
  go.disabled = true; err.textContent = '';
  fetch('/api/login', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ user: document.getElementById('u').value, password: document.getElementById('pw').value }) })
    .then(function (r) { return r.json().catch(function () { return {}; }); })
    .then(function (j) {
      if (j.ok) { location.replace('/m'); return; }
      go.disabled = false; err.textContent = j.error || 'could not sign in';
      document.getElementById('pw').value = ''; document.getElementById('pw').focus();
    })
    .catch(function () { go.disabled = false; err.textContent = 'could not reach the PC'; });
});
document.getElementById('u').focus();
</script>
</body></html>
"""

PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, interactive-widget=resizes-content">
<meta name="theme-color" content="#0f0f0f" media="(prefers-color-scheme: dark)">
<meta name="theme-color" content="#fafafa" media="(prefers-color-scheme: light)">
<link rel="icon" href="data:,">
<title>GodGPT</title>
<style>
:root{--bg:#0f0f0f;--fg:#fafafa;--card:#1a1a1a;--field:#212121;--line:#2b2b2b;--muted:#a3a3a3;
--user:#262626;--pill:#2a2a2a;--code:#171717;--ok:#4ade80;--bad:#f87171;--warn:#fbbf24;--r:.625rem}
@media (prefers-color-scheme: light){:root{--bg:#fafafa;--fg:#0a0a0a;--card:#fff;--field:#fff;
--line:#e5e5e5;--muted:#737373;--user:#f0f0f0;--pill:#f0f0f0;--code:#f5f5f5;--ok:#16a34a;--bad:#dc2626;--warn:#b45309}}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;height:100%;background:var(--bg);color:var(--fg);
font:16px/1.6 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
body{display:flex;flex-direction:column;height:100dvh}
button{font:inherit;color:inherit;border:0;cursor:pointer;background:none}
button:disabled{opacity:.4;cursor:default}
.round{width:44px;height:44px;border-radius:50%;display:grid;place-items:center;flex:none;
background:var(--card);border:1px solid var(--line)}
.round svg{width:20px;height:20px}
header{display:flex;align-items:center;gap:10px;padding:10px 12px 6px;
padding-top:max(10px,env(safe-area-inset-top))}
#title{flex:1;min-width:0;text-align:center}
#folder{font-weight:600;font-size:15px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#sub{font-size:12px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
font-variant-numeric:tabular-nums}
#dot{width:10px;height:10px;border-radius:50%;background:var(--muted);opacity:.5}
#dotwrap{width:44px;display:grid;place-items:center;flex:none}
#dot.busy{background:var(--warn);opacity:1;animation:p 1s infinite alternate}
#dot.off{background:var(--bad);opacity:1}
@keyframes p{to{opacity:.3}}
#log{flex:1;overflow-y:auto;-webkit-overflow-scrolling:touch}
#col{max-width:48rem;margin:0 auto;padding:8px 16px 12px}
#hello{text-align:center;padding:26vh 8px 0}
#hello h1{font-size:30px;font-weight:600;letter-spacing:-.02em;margin:0 0 6px}
#hello p{color:var(--muted);margin:0}
.msg{overflow-wrap:anywhere}
.msg.user{white-space:pre-wrap;background:var(--user);border-radius:18px;padding:10px 16px;margin:14px 0 14px auto;
max-width:85%;width:fit-content}
.msg.user .msgtext{white-space:pre-wrap}
.msg.user.queued{opacity:.55}
.msg.assistant{margin:10px 0 4px}
.msg pre{white-space:pre;overflow-x:auto;background:var(--code);margin:0;
padding:10px 12px;font-size:13px;line-height:1.5}
.msg code{font-family:ui-monospace,"Cascadia Code",Consolas,monospace;font-size:.86em;
background:var(--code);border:1px solid var(--line);padding:1px 5px;border-radius:5px}
.msg pre code{padding:0;background:none;border:0;font-size:inherit}
.msg.assistant p{margin:0 0 .75em}
.msg.assistant>:last-child{margin-bottom:0}
.msg ul,.msg ol{margin:.2em 0 .75em;padding-left:1.5em}
.msg li{margin:.2em 0}
.msg li>ul,.msg li>ol{margin:.2em 0}
.msg li.task{list-style:none;margin-left:-1.2em}
.msg blockquote{margin:.4em 0 .75em;padding:.1em 0 .1em .9em;border-left:3px solid var(--line);color:var(--muted)}
.msg hr{border:0;border-top:1px solid var(--line);margin:1em 0}
.msg a{color:inherit;text-decoration:underline;text-underline-offset:2px}
.msg h1,.msg h2,.msg h3,.msg h4{margin:1em 0 .45em;line-height:1.35;font-weight:650}
.msg h1{font-size:1.3em}.msg h2{font-size:1.18em}.msg h3{font-size:1.06em}.msg h4{font-size:1em}
.msg>h1:first-child,.msg>h2:first-child,.msg>h3:first-child,.msg>h4:first-child{margin-top:.2em}
.tw{overflow-x:auto;margin:.3em 0 .85em;border:1px solid var(--line);border-radius:var(--r)}
.msg table{border-collapse:collapse;font-size:14px;line-height:1.45;min-width:100%}
.msg th,.msg td{border-bottom:1px solid var(--line);padding:6px 10px;text-align:left;vertical-align:top}
.msg tr>:not(:last-child){border-right:1px solid var(--line)}
.msg tbody tr:last-child td{border-bottom:0}
.msg th{background:var(--pill);font-weight:600;white-space:nowrap}
.cb{border:1px solid var(--line);border-radius:var(--r);margin:8px 0 12px;overflow:hidden;background:var(--code)}
.cbh{display:flex;align-items:center;justify-content:space-between;font:12px ui-sans-serif,system-ui,sans-serif;
color:var(--muted);padding:3px 4px 3px 12px;border-bottom:1px solid var(--line)}
.copy{font-size:12px;color:var(--muted);padding:4px 10px;border-radius:999px;min-height:28px}
.copy:active{background:var(--pill)}
.stats button.copy{padding:2px 8px;min-height:0}
.stats.live{align-items:center}
.stats.live i{width:7px;height:7px;border-radius:50%;background:var(--ok);animation:p .7s infinite alternate}
.typing{display:flex;align-items:center;gap:10px;color:var(--muted);font-size:13px;margin:12px 2px;
font-variant-numeric:tabular-nums}
.typing{flex-wrap:wrap}
.typing .pb{flex-basis:100%;height:3px;background:var(--line);border-radius:3px;overflow:hidden;display:none;max-width:22rem}
.typing .pb u{display:block;height:100%;width:0;background:var(--fg);transition:width .3s}
.typing i{display:inline-flex;gap:4px}
.typing i b{width:7px;height:7px;border-radius:50%;background:var(--muted);animation:bl 1.2s infinite}
.typing i b:nth-child(2){animation-delay:.2s}.typing i b:nth-child(3){animation-delay:.4s}
@keyframes bl{0%,80%,100%{opacity:.25;transform:scale(.8)}40%{opacity:1;transform:scale(1)}}
.think{margin:10px 0;border-left:2px solid var(--line);padding:0 0 0 12px;color:var(--muted)}
.think summary{font-size:13px;cursor:pointer;list-style:none;font-variant-numeric:tabular-nums;padding:2px 0}
.think summary::-webkit-details-marker{display:none}
.think summary::before{content:'\25B8  '}.think[open] summary::before{content:'\25BE  '}
.think.on summary{color:var(--fg)}
.think .tb{font-size:13px;line-height:1.55;white-space:pre-wrap;overflow-wrap:anywhere;max-height:35vh;
overflow:auto;margin:4px 0 6px}
.stats{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0 14px}
.stats span{font-size:12px;color:var(--muted);background:var(--pill);border-radius:999px;
padding:2px 9px;font-variant-numeric:tabular-nums;white-space:nowrap}
.stats span b{color:var(--fg);font-weight:600}
.tool{font:12.5px/1.4 ui-monospace,"Cascadia Code",Consolas,monospace;color:var(--muted);margin:5px 0;
border:1px solid var(--line);border-radius:var(--r);background:var(--card)}
.tool summary{list-style:none;display:flex;align-items:center;gap:7px;padding:7px 10px;cursor:pointer;min-width:0}
.tool summary::-webkit-details-marker{display:none}
.tool .st{flex:none;width:1.1em;text-align:center}
.tool .nm{flex:none;color:var(--fg);font-weight:600}
.tool .ar{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tool .tm,.tool .tps{flex:none;font-variant-numeric:tabular-nums;font-size:11.5px;opacity:.85}
.tool.ok .st{color:var(--ok)}.tool.fail .st{color:var(--bad)}.tool.fail .nm{color:var(--bad)}
.tool .tail{padding:0 10px 7px 2.5em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:11.5px}
.tool.draft{padding:7px 10px}.tool.draft .dh{display:flex;gap:7px;align-items:center}
.tool.draft .st{animation:p .9s ease-in-out infinite alternate}
.tool.draft .dt{margin:5px 0 0;max-height:6.2em;overflow:hidden;white-space:pre-wrap;word-break:break-all;font-size:11.5px;opacity:.85}
.tool.draft .dt:empty{display:none}
.tool .tail:empty,.tool[open] .tail,.tool:not(.run) .tail{display:none}
.tool .bd{border-top:1px solid var(--line);padding:4px 10px 8px}
.tool .bd small{display:block;font:11px ui-sans-serif,system-ui,sans-serif;text-transform:uppercase;
letter-spacing:.06em;margin:6px 0 2px}
.tool .bd pre{margin:0;white-space:pre-wrap;overflow-wrap:anywhere;max-height:45vh;overflow:auto;font:inherit;
color:var(--fg);background:var(--code);border-radius:6px;padding:6px 8px}
.tool.diff .bd pre{white-space:pre;overflow-x:auto}
.tool .bd pre .a{color:var(--ok)}.tool .bd pre .d{color:var(--bad)}.tool .bd pre .hh{color:var(--warn)}
/* friendly tool rows: emoji + verb + object. The raw name and args never go
 away — they live in the row's body, and the gears button puts them back inline */
.tool .fh{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
font-family:ui-sans-serif,system-ui,sans-serif}
.tool .fh .sv{display:inline-block;background:var(--pill);border:1px solid var(--line);border-radius:999px;
padding:0 7px;margin:0 4px 0 2px;font-size:11px;color:var(--fg);max-width:9em;overflow:hidden;
text-overflow:ellipsis;white-space:nowrap;vertical-align:1px}
.tool .nm,.tool .ar{display:none}
body.gears .tool .fh{display:none}
body.gears .tool .nm,body.gears .tool .ar{display:block}
.tool .bd .traw{font:12px/1.45 ui-monospace,"Cascadia Code",Consolas,monospace;color:var(--muted);
margin:4px 0 0;overflow-wrap:anywhere}
#gears{width:34px;height:34px;border-radius:50%;border:1px solid var(--line);background:var(--card);
color:var(--muted);font-size:16px;line-height:1;flex:none;opacity:.55}
#gears.on{opacity:1;color:var(--warn);border-color:var(--warn)}
#wstrip summary .bt{color:var(--muted)}
#wstrip summary .bt b{color:var(--fg);font-weight:600}
#wstrip summary .bt.fin{opacity:.7}
#wstrip summary .bbar{display:none;width:52px;height:3px;margin-left:8px;border-radius:2px;
background:var(--line);overflow:hidden;vertical-align:middle}
#wstrip summary .bbar u{display:block;height:100%;width:0;background:var(--ok);transition:width .4s}
.wsr.bad{background:rgba(248,113,113,.13)}
.wsr.bad .i,.wsr.bad .n{color:var(--bad)}
.wk.to .wst{color:var(--warn)}
/* settings: MCP servers */
.mrow{display:flex;flex-wrap:wrap;align-items:flex-start;gap:8px;padding:9px 4px;border-bottom:1px solid var(--line)}
.mdot{flex:none;width:9px;height:9px;border-radius:50%;background:var(--muted);opacity:.5;margin-top:7px}
.mdot.on{background:var(--ok);opacity:1}
.mdot.bad{background:var(--bad);opacity:1}
.mrow .mn{flex:1;min-width:0;font-size:14.5px;font-weight:600;overflow-wrap:anywhere}
.mrow .mn small{display:block;font-weight:400;font-size:12px;color:var(--muted);white-space:pre-wrap;overflow-wrap:anywhere}
.mrow .mn small.e{color:var(--bad)}
.mrow .mb{flex:none;font-size:13px;padding:6px 12px;min-height:32px}
.mrow details{width:100%;margin-top:2px}
.mrow summary{font-size:12px;color:var(--muted);cursor:pointer}
.mrow pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:26vh;overflow:auto;font-size:11.5px;
background:var(--code);border-radius:6px;padding:6px 8px;margin:4px 0 0}
.spin{display:inline-block;width:11px;height:11px;border:2px solid var(--muted);border-top-color:transparent;
border-radius:50%;animation:sp .8s linear infinite;vertical-align:-1px}
@keyframes sp{to{transform:rotate(360deg)}}
.wk{margin:6px 0;border:1px solid var(--line);border-radius:12px;background:var(--card);font-size:13px}
.wk>summary{list-style:none;padding:8px 10px;cursor:pointer;display:block}
.wk>summary::-webkit-details-marker{display:none}
.wk .wt{display:flex;align-items:center;gap:7px;min-width:0}
.wk .wst{flex:none;width:1.1em;text-align:center}
.wk .wn{flex:none;font-weight:600}
.wk .wl{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:var(--muted)}
.wk .wm{flex:none;font-size:11.5px;color:var(--muted);font-variant-numeric:tabular-nums}
.wk .wd{margin:3px 0 0 1.75em;color:var(--muted);font:12px/1.4 ui-monospace,"Cascadia Code",Consolas,monospace;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wk:not(.run) .wd{display:none}
.wk.ok .wst{color:var(--ok)}.wk.fail .wst{color:var(--bad)}
.wk .wb{border-top:1px solid var(--line);padding:6px 10px 8px}
.wk .wb .task{white-space:pre-wrap;color:var(--muted);max-height:22vh;overflow:auto;margin:2px 0 6px;font-size:12.5px}
.wk .wb .tool{background:var(--bg)}
.wk .wb small{display:block;font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:8px 0 2px}
.wk .wb .msg{font-size:14px}
#others{display:none;margin:6px 14px 0;padding:6px 12px;border-radius:999px;background:var(--pill);font-size:12.5px;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis;width:calc(100% - 28px);text-align:left}
#others b{color:var(--warn)}
#ctxbar{height:2px;margin:0 14px;border-radius:2px;background:var(--line);overflow:hidden;visibility:hidden}
#ctxbar i{display:block;height:100%;width:0;background:var(--ok);transition:width .5s,background .5s}
#wstrip{max-width:48rem;margin:0 auto 6px;background:var(--card);border:1px solid var(--line);border-radius:14px;
font-size:13px;display:none}
#wstrip summary{list-style:none;padding:7px 14px;cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#wstrip summary::-webkit-details-marker{display:none}
#wstrip summary b{font-weight:600}
#wstrip .wsl{max-height:24vh;overflow:auto;padding:0 6px 6px}
.wsr{display:flex;gap:8px;align-items:center;width:100%;text-align:left;padding:5px 8px;border-radius:8px}
.wsr:active{background:var(--line)}
.wsr .i{flex:none;width:1.1em;text-align:center}
.wsr .n{flex:none;font-weight:600}
.wsr .d{flex:1;min-width:0;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wsr .t{flex:none;color:var(--muted);font-variant-numeric:tabular-nums}
.wsr.ok .i{color:var(--ok)}
.wsr.fail .i{color:var(--bad)}
.wsr.sub .n::before{content:"\21B3\00a0";color:var(--muted);font-weight:400}
#jobs{max-width:48rem;margin:0 auto 6px;background:var(--card);border:1px solid var(--line);border-radius:14px;
font-size:13px;display:none}
#jobs summary{list-style:none;padding:7px 14px;cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#jobs summary::-webkit-details-marker{display:none}
#jobs summary b{font-weight:600}
#jobs .jl{max-height:50vh;overflow:auto;padding:0 8px 8px}
.jr{display:flex;gap:8px;align-items:center;padding:6px 4px 2px;flex-wrap:wrap}
.jr .i{flex:none;width:1.1em;text-align:center}.jr .n{flex:none;font-weight:600}
.jr .d{flex:1;min-width:8em;color:var(--muted);overflow-wrap:anywhere}
.jr .t{flex:none;color:var(--muted);font-variant-numeric:tabular-nums}
.jr.running .i{color:var(--ok)}.jr.error .i{color:var(--bad)}
.jo{margin:2px 0 6px;padding:6px 8px;max-height:30vh;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;
font:11.5px/1.45 ui-monospace,"Cascadia Code",Consolas,monospace;background:var(--line);border-radius:8px}
.jo.full{max-height:60vh}
.jb,.fullb,.bgb{flex:none;font:12px ui-sans-serif,system-ui,sans-serif;padding:3px 10px;border-radius:8px;
border:1px solid var(--line);background:transparent;color:var(--fg);cursor:pointer}
.jb.kill{color:var(--bad)}.jb:disabled,.fullb:disabled,.bgb:disabled{opacity:.5}
.fullb{margin-top:6px}
.tool .bgb{padding:1px 8px;font-size:11px}
#plan{max-width:48rem;margin:0 auto 6px;background:var(--card);border:1px solid var(--line);border-radius:14px;
font-size:13px;display:none}
#plan summary{list-style:none;padding:7px 14px;cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#plan summary::-webkit-details-marker{display:none}
#plan summary b{font-weight:600}
#plan ol{margin:0;padding:0 14px 8px 2.4em;max-height:30vh;overflow:auto}
#plan li{margin:2px 0}
#plan li.done{color:var(--muted);text-decoration:line-through}
#plan li.doing{font-weight:600}
.info{font-size:13px;color:var(--muted);margin:6px 2px;overflow-wrap:anywhere}
.err{font-size:13px;color:var(--bad);margin:6px 2px;overflow-wrap:anywhere}
.card{border:1px solid var(--warn);border-radius:14px;padding:12px;margin:10px 0;background:var(--card)}
.card.closed{border-color:var(--line);opacity:.7}
.card pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:40vh;overflow:auto;
background:var(--code);padding:8px;border-radius:8px;font-size:12px;margin:8px 0}
.card .row{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}
.card input{flex:1 1 100%;font:inherit;color:inherit;background:var(--field);border:1px solid var(--line);
border-radius:10px;padding:8px 10px}
.btn{border-radius:999px;padding:7px 16px;background:var(--pill);min-height:38px}
.btn.pri{background:var(--fg);color:var(--bg)}
.btn.bad{background:var(--bad);color:#fff}
#foot{padding:6px 12px;padding-bottom:max(10px,env(safe-area-inset-bottom))}
#composer{max-width:48rem;margin:0 auto;background:var(--field);border:1px solid var(--line);
border-radius:28px;padding:10px 10px 10px;box-shadow:0 2px 12px rgba(0,0,0,.12)}
#in{display:block;width:100%;font:inherit;color:inherit;background:none;border:0;outline:0;resize:none;
padding:4px 8px 8px;max-height:40vh;min-height:30px}
#in::placeholder{color:var(--muted)}
#crow{display:flex;align-items:center;gap:8px}
#crow .round{width:38px;height:38px;background:var(--pill);border:0}
 #swarm{margin-left:auto;font-size:13px;font-weight:700;background:var(--pill);border-radius:999px;
   padding:8px 14px;border:1px solid var(--line);color:var(--fg);opacity:.55;flex:none}
 #swarm.on{opacity:1;background:#4c1d95;border-color:#a78bfa;color:#fff}
#model{font-size:14px;font-weight:600;background:var(--pill);border-radius:999px;
padding:7px 14px;max-width:45vw;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#model.override::before{content:"";display:inline-block;width:7px;height:7px;margin-right:6px;border-radius:50%;
vertical-align:middle;background:var(--warn)}
#crow #send{background:var(--fg);color:var(--bg)}
#crow #send.empty{background:var(--muted);opacity:.45}
#crow #send:disabled{opacity:.45}
#crow #mic.rec{background:var(--bad);color:var(--bg);animation:micp 1.1s infinite alternate}
@keyframes micp{from{box-shadow:0 0 0 0 rgba(220,38,38,.45)}to{box-shadow:0 0 0 6px rgba(220,38,38,0)}}
#micwave{display:none;width:72px;height:26px;flex:0 0 auto}
#crow #mic.wait{opacity:.55}
#micwave.on{display:block}
#chips{display:flex;gap:6px;flex-wrap:wrap;padding:0 6px 6px}
#chips span{font-size:12px;background:var(--pill);border-radius:999px;padding:3px 10px}
#drawer{position:fixed;inset:0;display:none;z-index:5}
#drawer.open{display:block}
#scrim{position:absolute;inset:0;background:rgba(0,0,0,.5)}
#panel{position:absolute;left:0;top:0;bottom:0;width:min(86vw,340px);background:var(--card);
border-right:1px solid var(--line);overflow:auto;padding:14px 12px;
padding-top:max(14px,env(safe-area-inset-top));padding-bottom:max(14px,env(safe-area-inset-bottom))}
#panel h3{font-size:12px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:16px 6px 6px}
/* drawer: the panel slides in, rows rise in as they load */
@keyframes slide{from{transform:translateX(-24px);opacity:.4}to{transform:none;opacity:1}}
@keyframes rise{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
@keyframes shimmer{from{background-position:200% 0}to{background-position:-200% 0}}
@keyframes fade{from{opacity:0}to{opacity:1}}
#drawer.open #panel{animation:slide .22s ease-out}
#drawer.open #scrim{animation:fade .22s ease-out}
#panel .item,#panel .irow{animation:rise .28s ease both}
/* skeleton rows mirror a real row (title + subtitle bar) so the panel does not jump */
.skelbox{margin:2px 0 6px}
.skel{display:flex;align-items:center;gap:8px;min-height:46px;padding:8px 10px;border-radius:10px;margin:0 0 2px;
background:linear-gradient(90deg,var(--pill) 25%,var(--line) 50%,var(--pill) 75%);
background-size:200% 100%;animation:shimmer 1.3s linear infinite}
.skel u{display:block;height:10px;border-radius:5px;background:var(--card);opacity:.6}
.skel u:first-child{width:55%;margin:0}
.skel u:last-child{width:30%;margin-top:14px;align-self:flex-start}
/* small spinner next to a section header while its list is still loading */
.h3load{display:inline-flex;align-items:center;gap:6px}
.h3load::after{content:"";width:10px;height:10px;border-radius:50%;border:2px solid var(--line);
border-top-color:var(--muted);animation:sp .8s linear infinite}
@media (prefers-reduced-motion: reduce){
 #drawer.open #panel,#drawer.open #scrim,#panel .item,#panel .irow{animation:none}
 .skel{animation:none;background:var(--pill)}
 .h3load::after{animation:none;border-top-color:var(--line)}
}
.item{display:block;width:100%;text-align:left;padding:9px 10px;border-radius:10px;margin:0 0 2px;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.item.on{background:var(--pill);font-weight:600}
.item small{display:block;color:var(--muted);font-size:12px;font-weight:400}
.item.act{border:1px solid var(--line);margin-bottom:6px}
.irow{display:flex;align-items:center;gap:2px;margin:0 0 2px}
.irow .item{flex:1;min-width:0;margin:0}
.del{flex:none;width:40px;height:40px;border-radius:10px;color:var(--muted);font-size:15px}
.del:active{background:var(--pill);color:var(--bad)}
/* user bubbles with attached images */
.imggrid{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 6px}
.imggrid img{max-width:170px;max-height:170px;border-radius:12px;cursor:zoom-in;display:block}
.imgchip{display:inline-block;padding:4px 10px;border-radius:12px;background:rgba(127,127,127,.18);font-size:13px;opacity:.85;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.imgov{position:fixed;inset:0;z-index:9;background:rgba(0,0,0,.88);display:grid;place-items:center;
padding:20px;cursor:zoom-out;animation:rise .18s ease both}
.imgov img{max-width:100%;max-height:100%;border-radius:10px}
.imgov .imgx{position:absolute;top:max(12px,env(safe-area-inset-top));right:14px;width:40px;height:40px;
border-radius:50%;background:var(--card);border:1px solid var(--line);font-size:16px;display:grid;place-items:center}
@media (prefers-reduced-motion: reduce){
 #panel .item,#panel .irow,.imgov{animation:none}
 .skel{animation:none;background:var(--pill)}
 .h3load::after{animation:none}
 .spin{animation:none;border-top-color:var(--line)}
}
#sheet{position:fixed;inset:0;z-index:6;background:var(--bg);display:none;overflow:auto;
padding:max(10px,env(safe-area-inset-top)) 14px max(20px,env(safe-area-inset-bottom))}
#sheet.open{display:block}
#sheet .top{display:flex;align-items:center;gap:10px;max-width:40rem;margin:0 auto 6px}
#sheet .top b{flex:1;font-size:17px}
#sheet form{max-width:40rem;margin:0 auto}
#sheet h3{font-size:12px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:18px 4px 6px}
.fld{display:block;margin:0 0 10px}
.fld>span{display:block;font-size:13px;color:var(--muted);margin:0 4px 4px}
.fld input,.fld select{width:100%;font:inherit;font-size:16px;color:inherit;background:var(--field);
border:1px solid var(--line);border-radius:12px;padding:10px 12px;box-sizing:border-box}
.fld small{display:block;font-size:12px;color:var(--muted);margin:4px 4px 0}
.row2{display:flex;gap:10px}.row2 .fld{flex:1;min-width:0}
.sw{display:flex;align-items:center;gap:10px;padding:8px 4px;font-size:15px}
.sw input{width:20px;height:20px;accent-color:var(--fg)}
.seg{display:flex;border:1px solid var(--line);border-radius:12px;overflow:hidden}
.seg button{flex:1;padding:9px 6px;font-size:14px;border-radius:0}
.seg button.on{background:var(--fg);color:var(--bg);font-weight:600}
.btn{padding:10px 16px;border-radius:999px;border:1px solid var(--line);font-size:15px}
.btn.main{background:var(--fg);color:var(--bg);border-color:var(--fg);font-weight:600}
#setmsg{white-space:pre-wrap}
#jump{position:fixed;left:50%;transform:translateX(-50%);bottom:150px;display:none;
width:38px;height:38px}
</style></head>
<body>
<header>
  <button class="round" id="menu" aria-label="menu"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M4 8h16M4 15h10"/></svg></button>
  <div id="title"><div id="folder">GodGPT</div><div id="sub">connecting…</div></div>
  <div id="dotwrap"><span id="dot" title="status"></span></div>
  <button id="gears" type="button" aria-pressed="false"></button>
</header>
<div id="ctxbar" title="context"><i></i></div>
<button id="others" type="button"></button>
<div id="log" aria-live="polite"><div id="col"></div></div>
<button class="round" id="jump" aria-label="scroll to the end"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M12 5v14M6 13l6 6 6-6"/></svg></button>
<div id="foot"><details id="jobs"><summary></summary><div class="jl"></div></details><details id="wstrip"><summary></summary><div class="wsl"></div></details><details id="plan"><summary></summary><ol></ol></details><div id="composer">
  <div id="chips"></div>
  <textarea id="in" rows="1" placeholder="Type a message…"></textarea>
  <div id="crow">
    <button class="round" id="att" aria-label="attach image"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg></button>
    <button class="round" id="mic" aria-label="dictate" title="dictate"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/></svg></button>
    <input id="file" type="file" accept="image/*" multiple hidden>
    <canvas id="micwave" width="72" height="26" aria-hidden="true"></canvas>
    <button id="swarm" type="button" title="swarm mode: this chat delegates to parallel workers by default">swarm</button>
    <span id="model">…</span>
    <button class="round" id="send" aria-label="send"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V5M6 11l6-6 6 6"/></svg></button>
  </div>
</div></div>
<div id="drawer"><div id="scrim"></div><div id="panel"></div></div>
<div id="sheet" role="dialog" aria-label="Settings"></div>
<script>
'use strict';
var $ = function (s) { return document.querySelector(s); };
var log = $('#log'), col = $('#col'), inp = $('#in');
var chat = localStorage.getItem('godgpt.chat') || 'main';
var es = null, cur = null, curRaw = '', lastFinal = null, busy = false, root = '';
var ownSent = [], drafts = {}, toolEls = {}, cards = {}, media = [], gen = 0, stick = true;
// swarm mode: per-chat persistent fan-out default; the server is the truth
var swarmOn = false, swarmDirty = false;
// photos still being read from disk, and a send tapped while they were
var reading = 0, sendNext = false;
var pendingSpeed = null, run = null, lastTool = null, chatRows = [];
// live view of the model call in flight: call = {t0, tf (first token), n (chunks)}
var call = null, waitEl = null, liveEl = null, think = null, ticker = null, runTools = 0;
var phase = '', ctxInfo = '', dirty = false;
function now() { return Date.now(); }
var ICON_SEND = $('#send').innerHTML;
var ICON_STOP = '<svg viewBox="0 0 24 24" fill="currentColor"><rect x="7" y="7" width="10" height="10" rx="2"/></svg>';

function esc(s) {
  return String(s).replace(/[&<>"']/g, function (c) {
    return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
  });
}
// markdown → HTML. Everything is escaped first; only http(s) links survive.
var CODE0 = '\u0000';
function inl(s) {
  var codes = [];
  s = String(s).replace(/`([^`\n]+)`/g, function (_, c) { codes.push(c); return CODE0 + (codes.length - 1) + CODE0; });
  s = esc(s)
    .replace(/\[([^\]\n]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>')
    .replace(/(^|[\s(])(https?:\/\/[^\s<]+[^\s<.,;:!?)'"])/g, '$1<a href="$2" target="_blank" rel="noopener noreferrer">$2</a>')
    .replace(/\*\*([^*\n]+?)\*\*/g, '<b>$1</b>')
    .replace(/(^|[^*\w])\*(?!\s)([^*\n]+?)\*(?![*\w])/g, '$1<i>$2</i>')
    .replace(/(^|[^\w])_(?!\s)([^_\n]+?)_(?!\w)/g, '$1<i>$2</i>')
    .replace(/~~([^~\n]+)~~/g, '<s>$1</s>');
  return s.replace(new RegExp(CODE0 + '(\\d+)' + CODE0, 'g'), function (_, i) { return '<code>' + esc(codes[+i]) + '</code>'; });
}
var LI = /^(\s*)([-*+]|\d{1,3}[.)])\s+(.*)$/;
function mdList(L, i) {
  var m0 = LI.exec(L[i]), ind = m0[1].length, ord = /\d/.test(m0[2]), items = [];
  while (i < L.length) {
    var l = L[i], m = LI.exec(l);
    if (m && m[1].length <= ind + 1 && m[1].length >= ind && /\d/.test(m[2]) !== ord) { break; }
    if (m && m[1].length <= ind + 1 && m[1].length >= ind) { items.push({ t: [m[3]], sub: '' }); i++; continue; }
    if (m && m[1].length > ind && items.length) { var r = mdList(L, i); items[items.length - 1].sub += r[0]; i = r[1]; continue; }
    if (!l.trim()) {
      var nx = LI.exec(L[i + 1] || '');
      if (nx && nx[1].length >= ind) { i++; continue; }
      break;
    }
    if (!m && /^\s+\S/.test(l) && items.length && !/^\s*```/.test(l)) { items[items.length - 1].t.push(l.trim()); i++; continue; }
    break;
  }
  var start = ord ? parseInt(m0[2], 10) : 1;
  var h = ord ? '<ol' + (start !== 1 ? ' start="' + start + '"' : '') + '>' : '<ul>';
  items.forEach(function (it) {
    var t = it.t.join('\n'), task = /^\[([ xX])\]\s+/.exec(t);
    if (task) { t = t.slice(task[0].length); }
    h += '<li' + (task ? ' class="task"' : '') + '>' + (task ? (task[1] === ' ' ? '\u2610 ' : '\u2611 ') : '') +
      inl(t).replace(/\n/g, '<br>') + it.sub + '</li>';
  });
  return [h + (ord ? '</ol>' : '</ul>'), i];
}
// split a table row on | but not inside `code` or after a backslash
function cells(r) {
  r = r.trim().replace(/^\|/, '').replace(/\|$/, '');
  var out = [], c = '', tick = false;
  for (var k = 0; k < r.length; k++) {
    var ch = r[k];
    if (ch === '\\' && r[k + 1] === '|') { c += '|'; k++; continue; }
    if (ch === '`') { tick = !tick; }
    if (ch === '|' && !tick) { out.push(c.trim()); c = ''; continue; }
    c += ch;
  }
  out.push(c.trim());
  return out;
}
function codeBlock(lang, code) {
  return '<div class="cb"><div class="cbh"><span>' + esc(lang || 'code') +
    '</span><button class="copy" type="button">Copy</button></div><pre><code>' + esc(code) + '</code></pre></div>';
}
function md(t) {
  var L = String(t || '').replace(/\r\n?/g, '\n').split('\n'), out = [], para = [], i = 0, m;
  function flush() { if (para.length) { out.push('<p>' + para.map(inl).join('<br>') + '</p>'); para = []; } }
  while (i < L.length) {
    var l = L[i];
    if ((m = /^\s*(```+|~~~+)\s*([\w+#.-]*)/.exec(l))) {
      flush();
      var fence = m[1], code = [];
      i++;
      while (i < L.length && !(L[i].trim().indexOf(fence) === 0 && !L[i].trim().slice(fence.length).trim())) { code.push(L[i]); i++; }
      i++;   // closing fence (or past the end while it still streams)
      out.push(codeBlock(m[2], code.join('\n')));
      continue;
    }
    if (!l.trim()) { flush(); i++; continue; }
    if ((m = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/.exec(l))) {
      flush();
      var n = Math.min(m[1].length, 4);
      out.push('<h' + n + '>' + inl(m[2]) + '</h' + n + '>'); i++; continue;
    }
    if (/^\s{0,3}([-*_])(\s*\1){2,}\s*$/.test(l)) { flush(); out.push('<hr>'); i++; continue; }
    if (/^\s*>/.test(l)) {
      flush();
      var bq = [];
      while (i < L.length && /^\s*>/.test(L[i])) { bq.push(L[i].replace(/^\s*>\s?/, '')); i++; }
      out.push('<blockquote>' + md(bq.join('\n')) + '</blockquote>'); continue;
    }
    if (/\|/.test(l) && i + 1 < L.length && /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/.test(L[i + 1])) {
      flush();
      var head = cells(l), rows = [];
      i += 2;
      while (i < L.length && /\|/.test(L[i]) && L[i].trim()) { rows.push(cells(L[i])); i++; }
      out.push('<div class="tw"><table><thead><tr>' + head.map(function (c) { return '<th>' + inl(c) + '</th>'; }).join('') +
        '</tr></thead><tbody>' + rows.map(function (r) {
          return '<tr>' + head.map(function (_, k) { return '<td>' + inl(r[k] || '') + '</td>'; }).join('') + '</tr>';
        }).join('') + '</tbody></table></div>');
      continue;
    }
    if (LI.test(l)) {
      flush();
      var r = mdList(L, i);
      out.push(r[0]); i = r[1]; continue;
    }
    para.push(l); i++;
  }
  flush();
  return out.join('');
}
function el(tag, cls, text) {
  var e = document.createElement(tag);
  if (cls) { e.className = cls; }
  if (text !== undefined) { e.textContent = text; }
  return e;
}
function nearEnd() { return log.scrollHeight - log.scrollTop - log.clientHeight < 80; }
function push(e) {
  var h = $('#hello'); if (h) { h.remove(); }
  var s = stick || nearEnd(); col.appendChild(e); if (s) { toEnd(); } return e;
}
function toEnd() { log.scrollTop = log.scrollHeight; $('#jump').style.display = 'none'; }
log.addEventListener('scroll', function () {
  stick = nearEnd();
  $('#jump').style.bottom = ($('#foot').offsetHeight + 12) + 'px';
  $('#jump').style.display = stick ? 'none' : 'grid';
});
$('#jump').onclick = function () { stick = true; toEnd(); };
function hello() {
  var h = el('div'); h.id = 'hello';
  h.appendChild(el('h1', '', 'Hello there'));
  var name = root.split(/[\\/]/).filter(Boolean).pop() || 'this folder';
  h.appendChild(el('p', '', 'Working in ' + name + '. Type a message to get started.'));
  col.appendChild(h);
}

// ---- numbers --------------------------------------------------------------
function fmtN(n) { n = +n || 0; return n >= 10000 ? (n / 1000).toFixed(1) + 'k' : n.toLocaleString(); }
function fmtMs(ms) { ms = +ms || 0; return ms < 1000 ? Math.round(ms) + ' ms' : ms < 60000 ? (ms / 1000).toFixed(1) + ' s' : Math.floor(ms / 60000) + 'm ' + Math.round(ms % 60000 / 1000) + 's'; }
function pill(parent, label, strong, title) {
  var s = el('span');
  if (strong !== undefined) { s.appendChild(el('b', '', strong)); s.appendChild(document.createTextNode(' ' + label)); }
  else { s.textContent = label; }
  if (title) { s.title = title; }
  parent.appendChild(s);
}
// the stats row under a reply: copy, then generation first (what llama-server leads with)
// the model that generated a reply, as one pill in its stats row (free failover)
function modelPill(row, model) {
  if (!row || !model || row.querySelector('.mdl')) { return; }
  var s = el('span', 'mdl', String(model).split('/').pop());
  s.title = 'model that generated this reply: ' + model;
  row.appendChild(s);
}
function statsRow(sp, model) {
  var r = el('div', 'stats');
  var cp = el('button', 'copy', '\u29C9 Copy'); cp.type = 'button'; cp.title = 'copy the reply'; r.appendChild(cp);
  modelPill(r, model);
  if (!sp) { return r; }
  var how = sp.source === 'server' ? 'reported by the model server' : 'measured by GodGPT (the server sent no timings)';
  if (sp.gen_tps) { pill(r, 't/s', String(sp.gen_tps), 'generation speed, ' + how); }
  if (sp.gen_n) { pill(r, 'tokens', fmtN(sp.gen_n), 'tokens generated'); }
  if (sp.total_ms) { pill(r, fmtMs(sp.total_ms), undefined, 'whole model call'); }
  if (sp.prompt_n) {
    pill(r, 'prompt ' + fmtN(sp.prompt_n) + ' tok' + (sp.prompt_tps ? ' @ ' + sp.prompt_tps + ' t/s' : ''),
      undefined, 'prompt processing' + (sp.cached ? ' (' + fmtN(sp.cached) + ' more tokens came from the cache)' : '') + ', ' + how);
  }
  if (sp.cached) { pill(r, 'cached ' + fmtN(sp.cached)); }
  return r;
}
function attachSpeed(target, sp, model) {
  if (!target) { return; }
  if (target.classList.contains('tool')) {
    if (sp && sp.gen_tps) {
      var s = target.querySelector('summary');
      s.insertBefore(el('span', 'tps', sp.gen_tps + ' t/s'), s.querySelector('.tm'));
    }
    return;
  }
  var nx = target.nextSibling;
  if (nx && nx.classList && nx.classList.contains('stats')) { nx.remove(); }
  target.parentNode.insertBefore(statsRow(sp, model), target.nextSibling);
}

// image entry -> displayable source: the kept file (url, served by
// /api/image/<file>?session=), else a real inline base64 data URL; null for a
// history stub whose bytes were not kept on disk
function imgSrc(p) {
  if (!p) { return null; }
  if (p.url) { return q(String(p.url)); }
  var u = String(p.data_url || '');
  // a real inline image (not the disk-copy stub); no regex/escapes needed
  if (u.slice(0, 11).toLowerCase() === 'data:image/' && u.indexOf(';base64,') > 0 &&
      u.indexOf('omitted from the disk copy') < 0) { return u; }
  return null;
}
function imgChip(name, why) {
  return el('span', 'imgchip', '🖼 ' + (name || 'image') + ' (' + why + ')');
}
// a stub (bytes not kept on disk) or a missing file becomes a chip, never a
// broken <img>
function imgGrid(imgs) {
  var g = el('div', 'imggrid');
  imgs.forEach(function (p) {
    var src = imgSrc(p);
    if (!src) { g.appendChild(imgChip(p.name, 'not kept')); return; }
    var im = el('img');
    im.alt = p.name || 'image'; im.loading = 'lazy';
    im.onerror = function () {
      im.onerror = null;
      if (im.parentNode) { im.parentNode.replaceChild(imgChip(p.name, 'not available'), im); }
    };
    im.onclick = function () { showImg(src, p.name); };
    im.src = src;
    g.appendChild(im);
  });
  return g;
}
function addMsg(role, text, images) {
  var e = el('div', 'msg ' + role);
  if (role === 'user') {
    // attached images ride above the text (live user_msg + history replay)
    var imgs = (images || []).filter(function (p) { return p && (p.url || p.data_url || p.name); });
    if (imgs.length) {
      e.appendChild(imgGrid(imgs));
      // the history text marks each picture's place: they are on screen now
      text = String(text || '').split('\n').filter(function (l) { return l.trim() !== '[image attached]'; }).join('\n');
    }
    if (text) { e.appendChild(el('div', 'msgtext', text)); }
  } else { e.innerHTML = md(text); e._raw = text; }
  return push(e);
}
// full-screen image viewer: tap anywhere (or ✕) closes it
function showImg(src, name) {
  var ov = el('div', 'imgov');
  var x = el('button', 'imgx', '\u2715'); x.type = 'button'; x.setAttribute('aria-label', 'close');
  var im = el('img'); im.src = src; im.alt = name || 'image';
  ov.appendChild(x); ov.appendChild(im);
  ov.onclick = function () { ov.remove(); };
  document.body.appendChild(ov);
}
function copyText(t) {
  function legacy() {
    var a = el('textarea'); a.value = t; a.setAttribute('readonly', '');
    a.style.position = 'fixed'; a.style.top = '0'; a.style.opacity = '0';
    document.body.appendChild(a); a.select(); a.setSelectionRange(0, t.length);
    var ok = false; try { ok = document.execCommand('copy'); } catch (x) { }
    a.remove(); return ok;
  }
  // the tailnet URL is plain http: navigator.clipboard only exists on https
  if (navigator.clipboard && window.isSecureContext) {
    return navigator.clipboard.writeText(t).then(function () { return true; }, legacy);
  }
  return Promise.resolve(legacy());
}
col.addEventListener('click', function (e) {
  var b = e.target.closest ? e.target.closest('.copy') : null;
  if (!b) { return; }
  var cb = b.closest('.cb'), txt = '';
  if (cb) { txt = cb.querySelector('code').textContent; }
  else { var m = b.closest('.stats').previousElementSibling; txt = m ? (m._raw != null ? m._raw : m.textContent) : ''; }
  var was = b.textContent;
  copyText(txt).then(function (ok) {
    b.textContent = ok ? '\u2713 Copied' : 'copy failed';
    setTimeout(function () { b.textContent = was; }, 1400);
  });
});
function info(text, cls) { return push(el('div', cls || 'info', text)); }
function short(v, n) { v = String(v == null ? '' : v).replace(/\s+/g, ' ').trim(); return v.length > n ? v.slice(0, n) + '…' : v; }
function argSummary(name, a) {
  if (!a || typeof a !== 'object') { return short(a, 90); }
  var k = a.command || a.path || a.file || a.pattern || a.query || a.url || a.prompt;
  if (k) { return short(k, 90); }
  if (name === 'task' && Array.isArray(a.tasks)) { return a.tasks.length + ' worker task(s)'; }
  for (var x in a) { if (typeof a[x] === 'string') { return short(a[x], 90); } }
  return '';
}
// ---- friendly tool rows: the same emoji + verbs as the VS Code webview
// (vscode-extension/webview/chat.js FRIENDLY / friendlyLine), so the phone and
// the desktop read the same. The raw name and the arguments are never lost:
// they move into the row's body and the gears toggle shows them inline again.
var FRIENDLY = {
  read_file: ['\uD83D\uDC41', 'read'], search_text: ['\uD83D\uDD0E', 'searched'], glob_files: ['\uD83D\uDD0E', 'found files'],
  grep_code: ['\uD83D\uDD0E', 'searched'], grep_files: ['\uD83D\uDD0E', 'found files'],
  list_dir: ['\uD83D\uDCC1', 'listed'], run_command: ['\u25B6', 'ran'], write_file: ['\u270F\uFE0F', 'wrote'],
  edit_file: ['\u270F\uFE0F', 'edited'], todo: ['\uD83D\uDDD2\uFE0F', 'updated the plan'], task: ['\uD83E\uDD16', 'delegated'],
  remember: ['\uD83E\uDDE7', 'remembered'], recall: ['\uD83E\uDDE0', 'checked memory'],
  rag_search: ['\uD83D\uDCDA', 'searched the knowledge base'], read_image: ['\uD83D\uDDBC\uFE0F', 'looked at'],
  media: ['\uD83D\uDDBC\uFE0F', 'generated media'],
  git_status: ['\uD83C\uDF3F', 'checked git status'], git_diff: ['\uD83C\uDF3F', 'diffed'],
  git_log: ['\uD83C\uDF3F', 'read git history'], git_commit: ['\uD83C\uDF3F', 'committed'],
  git_push: ['\uD83C\uDF3F', 'pushed'], web_fetch: ['\uD83C\uDF10', 'fetched'], web_search: ['\uD83C\uDF10', 'searched the web']
};
// the verb until the call has ended well: a command still waiting for approval
// must not read as 'ran ...'
var FRIENDLY_NOW = {
  read_file: 'read', search_text: 'search', glob_files: 'find files', grep_code: 'search',
  grep_files: 'find files', list_dir: 'list', run_command: 'run', write_file: 'write',
  edit_file: 'edit', task: 'delegate', remember: 'remember', recall: 'check memory',
  rag_search: 'search the knowledge base', read_image: 'look at', media: 'generate media',
  git_status: 'check git status', git_diff: 'diff', git_log: 'read git history',
  git_commit: 'commit', git_push: 'push', web_fetch: 'fetch', web_search: 'search the web'
};
// MCP tools arrive as mcp_<server>__<tool>: too long to read on a phone
var MCP_RE = /^mcp_(.+?)__(.+)$/;
function mcpOf(name) {
  var m = MCP_RE.exec(String(name || ''));
  return m ? { raw: m[0], sv: m[1], tool: m[2] } : null;
}
function humanize(s) {
  return String(s || '').replace(/[_\-]+/g, ' ').replace(/([a-z0-9])([A-Z])/g, '$1 $2').replace(/\s+/g, ' ').trim();
}
// the object of the verb: the first argument that says what the call touches
function objArg(name, args) {
  args = args || {};
  var w = args.path || args.pattern || args.query || args.glob || args.url || args.file;
  if (!w && args.message) { w = '"' + String(args.message).split('\n')[0] + '"'; }
  if (!w && args.command) { w = String(args.command).split(/\s+/).slice(0, 3).join(' '); }
  if (!w && Array.isArray(args.tasks)) { w = args.tasks.length + ' task(s)'; }
  if (!w && args.tasks && !Array.isArray(args.tasks)) { w = 'tasks'; }
  if (!w) { for (var k in args) { if (typeof args[k] === 'string' && args[k].trim()) { w = args[k]; break; } } }
  return short(w, 64);
}
// a plan update reads 'plan 2/4 -> step' instead of the raw dump
function todoLine(args) {
  var items = args && args.items;
  if (typeof items === 'string') { try { items = JSON.parse(items); } catch (e) { items = null; } }
  if (!Array.isArray(items) || !items.length) { return 'updated the plan'; }
  var list = [];
  items.forEach(function (it) {
    if (typeof it === 'string') { it = { content: it }; }
    if (!it || typeof it !== 'object') { return; }
    var s = String(it.status || '').toLowerCase().replace(/[\s-]/g, '_');
    list.push({ c: short(it.content, 70),
      s: /^(done|completed|complete|finished)$/.test(s) ? 'done' : /^(doing|in_progress|active|wip)$/.test(s) ? 'doing' : 'pending' });
  });
  if (!list.length) { return 'updated the plan'; }
  var at = -1, i;
  for (i = 0; i < list.length; i++) { if (list[i].s === 'doing') { at = i; } }
  if (at < 0) { for (i = 0; i < list.length; i++) { if (list[i].s === 'pending') { at = i; break; } } }
  if (at < 0) { return 'plan ' + list.length + '/' + list.length + ' \u2714 all done'; }
  return 'plan ' + (at + 1) + '/' + list.length + ' \u2192 ' + list[at].c;
}
// the head line of a tool row as DOM nodes (a <span class=sv> badge for MCP)
function friendlyHead(name, args, open) {
  var nodes = [];
  if (String(name) === 'todo') {
    nodes.push(document.createTextNode('\uD83D\uDDD2\uFE0F ' + todoLine(args || {})));
    return nodes;
  }
  var mc = mcpOf(name);
  var f = mc ? ['\uD83D\uDD0C', humanize(mc.tool)] : (FRIENDLY[String(name)] || ['\u2699', humanize(name)]);
  var verb = (open && FRIENDLY_NOW[String(name)]) || f[1];
  var what = objArg(name, args);
  nodes.push(document.createTextNode(f[0] + ' '));
  if (mc) { nodes.push(el('span', 'sv', mc.sv)); nodes.push(document.createTextNode(' ')); }
  nodes.push(document.createTextNode(verb + (what ? ' ' + what : '')));
  return nodes;
}
function friendlyText(name, args, open) {
  return friendlyHead(name, args, open).map(function (n) { return n.textContent || ''; }).join('');
}
// ---- gears: calm by default, the machine visible on demand (localStorage) ---
var GEARS_KEY = 'godgpt.gears', gearsOn = false;
try { gearsOn = localStorage.getItem(GEARS_KEY) === '1'; } catch (e) { }
function setGears(on) {
  gearsOn = !!on;
  try { localStorage.setItem(GEARS_KEY, gearsOn ? '1' : '0'); } catch (e) { }
  document.body.classList.toggle('gears', gearsOn);
  var b = $('#gears');
  if (!b) { return; }
  b.classList.toggle('on', gearsOn);
  b.setAttribute('aria-pressed', gearsOn ? 'true' : 'false');
  b.title = (gearsOn ? 'gears ON \u2014 the machine is visible' : 'gears OFF \u2014 calm transcript')
    + ': raw tool names and arguments inline. Tap to toggle.';
  b.textContent = '\u2699';
}
$('#gears').onclick = function () { setGears(!gearsOn); };
setGears(gearsOn);
// one tool call: a tap-to-open row (args, live output, result) with a timer
function addTool(name, args, ok, id, result, into) {
  var d = el('details', 'tool' + (ok === true ? ' ok' : ok === false ? ' fail' : ' run'));
  var s = el('summary'), st = el('span', 'st');
  if (ok == null) { st.innerHTML = '<span class="spin"></span>'; } else { st.textContent = ok ? '\u2713' : '\u2717'; }
  s.appendChild(st);
  var fh = el('span', 'fh');
  friendlyHead(name, args, ok == null).forEach(function (n) { fh.appendChild(n); });
  s.appendChild(fh);
  s.appendChild(el('span', 'nm', name));
  s.appendChild(el('span', 'ar', argSummary(name, args)));
  var tm = el('span', 'tm'); s.appendChild(tm);
  d.appendChild(s);
  var tail = el('div', 'tail'); d.appendChild(tail);
  var bd = el('div', 'bd'); d.appendChild(bd);
  // the raw name lives in the body now (gears ON puts it back inline)
  bd.appendChild(el('small', '', 'tool'));
  bd.appendChild(el('div', 'traw', name));
  var aj = args && typeof args === 'object' ? JSON.stringify(args, null, 2) : String(args == null ? '' : args);
  if (aj && aj !== '{}') {
    bd.appendChild(el('small', '', 'arguments'));
    bd.appendChild(el('pre', '', aj.length > 8000 ? aj.slice(0, 8000) + '\n\u2026' : aj));
  }
  d._t0 = now(); d._st = st; d._tm = tm; d._tail = tail; d._bd = bd;
  if (result) { toolResult(d, result); }
  d._name = name; d._args = args; d._path = String((args && args.path) || '');
  d._mcp = mcpOf(name); d._fh = fh;
  if (id != null) { toolEls[id] = d; }
  if (into) { into.appendChild(d); return d; }
  return push(d);
}
// SSE 'media': an image a tool opened for the model (read_image). Show it
// under that tool's row so the user sees what the model is seeing. tl maps
// call ids -> rows (main: toolEls, a worker: its own map).
function mediaShot(d, tl) {
  if (!imgSrc(d)) { return; }
  var e = null, any = null;
  for (var k in tl) {
    if (!tl[k] || tl[k]._name !== 'read_image' || !tl[k].classList.contains('run')) { continue; }
    any = any || tl[k];
    if (tl[k]._path === String(d.name || '')) { e = tl[k]; break; }   // parallel reads: by path
  }
  shotUnder(e || any, [d]);
}
// Pictures go right AFTER the tool row, not inside it: the row is folded, and
// an image nobody sees is no use.
function shotUnder(row, images) {
  if (!row || !row.parentNode) { return; }
  row.parentNode.insertBefore(imgGrid(images), row.nextSibling);
  if (stick) { toEnd(); }
}
// history: read_image hands its picture to the model as a user message. Show
// it under the call that opened it, as live; false = a real user message.
var SHOT_NOTE = 'Image opened by read_image: ';
function replayShot(r) {
  var t = String(r.text || '');
  if (t.indexOf(SHOT_NOTE) !== 0 || !(r.images || []).length) { return false; }
  var path = t.slice(SHOT_NOTE.length).split('\n')[0].trim(), rows = col.querySelectorAll(':scope > details.tool'), e = null;
  for (var i = rows.length - 1; i >= 0; i--) {
    if (rows[i]._name !== 'read_image') { continue; }
    e = e || rows[i];
    if (rows[i]._path === path) { e = rows[i]; break; }
  }
  if (!e) { return false; }
  shotUnder(e, r.images.map(function (p) { return { name: path, url: p.url, data_url: p.data_url }; }));
  return true;
}
// ok: true / false, or null when the run ended without telling (neutral dot)
function toolDone(e, ok, result) {
  if (!e || !e.classList.contains('run')) { return; }
  e.classList.remove('run');
  // the verb turns past tense now that the call has an outcome ('run x' -> 'ran x')
  if (e._fh) {
    e._fh.innerHTML = '';
    friendlyHead(e._name, e._args, false).forEach(function (n) { e._fh.appendChild(n); });
  }
  if (ok != null) { e.classList.add(ok ? 'ok' : 'fail'); }
  e._st.textContent = ok == null ? '\u00B7' : ok ? '\u2713' : '\u2717';
  if (now() - e._t0 > 40) { e._tm.textContent = fmtMs(now() - e._t0); }
  if (result) { toolResult(e, result); } else { addFull(e); }
  if (e._bgb) { e._bgb.remove(); e._bgb = null; }
  if (ok === false) { e.open = true; }
}
function toolResult(d, text) {
  d._bd.appendChild(el('small', '', 'result'));
  d._bd.appendChild(el('pre', '', String(text)));
  addFull(d);
}
// the row holds a preview (400 chars live, 160 replayed): load the whole call,
// every argument and the full result, from GET /api/toolcall
// full arguments for reading: a string argument (a file body, a command) is
// shown as the text it is, not as one JSON line full of \n escapes
function argsText(a) {
  if (!a || typeof a !== 'object' || Array.isArray(a)) {
    try { return JSON.stringify(a, null, 2); } catch (e) { return String(a); }
  }
  return Object.keys(a).map(function (k) {
    var v = a[k];
    if (typeof v === 'string') { return v.indexOf('\n') >= 0 ? k + ':\n' + v.replace(/\n$/, '') + '\n' : k + ': ' + v; }
    var s; try { s = JSON.stringify(v, null, 2); } catch (e) { s = String(v); }
    return k + ': ' + s;
  }).join('\n');
}
function addFull(d) {
  if (!d || !d._cid || d._fullBtn) { return; }
  var b = el('button', 'fullb', '\u2922 full text'); b.type = 'button';
  d._fullBtn = b;
  b.onclick = function (ev) {
    ev.preventDefault(); ev.stopPropagation();
    b.disabled = true; b.textContent = 'loading\u2026';
    api('GET', q('/api/toolcall') + '&id=' + encodeURIComponent(d._cid) + (d._mi != null ? '&mi=' + encodeURIComponent(d._mi) : ''))
      .then(function (j) {
        if (!j || j.ok === false || j._status >= 300) { throw new Error((j && j.error) || 'not found'); }
        var bd = d._bd;
        Array.prototype.slice.call(bd.children, 2).forEach(function (n) { if (n !== d._out && n !== b) { n.remove(); } });
        var aj = argsText(j.args);
        bd.insertBefore(el('small', '', 'arguments'), b);
        bd.insertBefore(el('pre', '', aj), b);
        bd.insertBefore(el('small', '', 'result \u00B7 ' + fmtN(j.len || 0) + ' chars' + (j.done === false ? ' (still running)' : '')), b);
        bd.insertBefore(el('pre', '', String(j.result || '')), b);
        d.open = true; b.remove();
      })
      .catch(function (e) { b.disabled = false; b.textContent = '\u2922 full text'; info('full text: ' + e.message, 'err'); });
  };
  d._bd.appendChild(b);
}
// "Background it": a running foreground command or fan-out becomes a job (the
// Jobs strip then shows its live output and can cancel it) — POST /api/tool/bg
function bgButton(d, id) {
  var b = el('button', 'bgb', '\u2913 background'); b.type = 'button';
  b.title = 'keep it running as a background job, with its own live output and cancel';
  b.onclick = function (ev) {
    ev.preventDefault(); ev.stopPropagation();
    b.disabled = true;
    api('POST', '/api/tool/bg', { id: String(id), session: chat }).then(function (j) {
      if (j.ok) { b.textContent = '\u2913 backgrounded'; } else { b.disabled = false; info('could not background: ' + (j.error || 'refused'), 'err'); }
    }).catch(function () { b.disabled = false; });
  };
  d._bgb = b;
  d.querySelector('summary').insertBefore(b, d._tm);
}

// ---------- background jobs (terminals the agent left running) ----------
// 'job' / 'job_output' SSE + GET /api/jobs: one row per job with its live
// output, the whole kept output on demand and cancel while it runs
var jobs = {}, jobOut = {}, jobFull = {}, jobPre = {}, jobTimer = 0;
var JOB_ICON = { running: '\u25B6', done: '\u2713', error: '\u2717', stopped: '\u25A0' };
function jobAge(j) {
  var s = Math.max(0, Math.round((j.ended || Date.now() / 1000) - (j.started || Date.now() / 1000)));
  return j.status + ' \u00B7 ' + (s < 60 ? s + 's' : Math.floor(s / 60) + 'm' + ('0' + (s % 60)).slice(-2)) +
    (j.status === 'error' && j.exit != null ? ' \u00B7 exit ' + j.exit : '');
}
function jobsReset() { jobs = {}; jobOut = {}; jobFull = {}; jobPre = {}; jobsRender(); }
function jobsFetch() {
  var asked = chat;
  api('GET', q('/api/jobs')).then(function (r) {
    if (asked !== chat) { return; }
    (r.jobs || []).forEach(function (j) { jobs[j.id] = j; });
    jobsRender();
    // a page opened mid-job: seed the running terminals with what they printed
    Object.keys(jobs).forEach(function (k) { if (jobs[k].status === 'running') { jobLoad(k, false); } });
  }).catch(function () { });
}
function jobLoad(id, full) {
  var asked = chat;
  return api('GET', q('/api/jobs/output') + '&id=' + encodeURIComponent(id)).then(function (r) {
    if (asked !== chat || !r.ok) { if (!r.ok && full) { info('job output: ' + (r.error || 'not found'), 'err'); } return; }
    var t = String(r.text || '');
    t = t.slice(t.indexOf('\n') + 1);   // drop read_job's header line
    if (full) { jobFull[id] = true; }
    jobOut[id] = full ? t : t.slice(-16000);
    jobsRender();
  });
}
function jobsRender() {
  var box = $('#jobs'), list = box.querySelector('.jl'), now = Date.now() / 1000;
  var all = Object.keys(jobs).map(function (k) { return jobs[k]; }).sort(function (a, b) { return a.id - b.id; });
  var vis = all.filter(function (j) { return j.status === 'running' || !j.ended || now - j.ended < 900 || box.open; });
  var run = vis.filter(function (j) { return j.status === 'running'; }).length;
  if (jobTimer && !run) { clearInterval(jobTimer); jobTimer = 0; }
  if (run && !jobTimer) { jobTimer = setInterval(function () {
    Array.prototype.forEach.call(document.querySelectorAll('#jobs .jr'), function (r) { if (jobs[r._jid]) { r.querySelector('.t').textContent = jobAge(jobs[r._jid]); } });
  }, 1000); }
  if (!vis.length) { box.style.display = 'none'; return; }
  box.style.display = 'block';
  box.querySelector('summary').innerHTML = '\u29C9 <b>' + vis.length + ' background job' + (vis.length === 1 ? '' : 's') + '</b>' +
    (run ? ' \u00B7 ' + run + ' running' : '');
  list.innerHTML = ''; jobPre = {};
  vis.forEach(function (j) {
    var r = el('div', 'jr ' + j.status); r._jid = j.id;
    r.appendChild(el('span', 'i', JOB_ICON[j.status] || '\u00B7'));
    r.appendChild(el('span', 'n', '#' + j.id));
    r.appendChild(el('span', 'd', (j.kind || '?') + ' ' + (j.label || '')));
    r.appendChild(el('span', 't', jobAge(j)));
    var fb = el('button', 'jb', jobFull[j.id] ? 'full \u2713' : 'full output'); fb.type = 'button';
    fb.onclick = function () { fb.disabled = true; jobLoad(j.id, true); };
    r.appendChild(fb);
    if (j.status === 'running') {
      var kb = el('button', 'jb kill', 'cancel'); kb.type = 'button';
      kb.onclick = function () {
        kb.disabled = true;
        api('POST', '/api/jobs/kill', { id: j.id, session: chat }).then(function (x) {
          if (!x.ok) { kb.disabled = false; info('cancel: ' + (x.error || 'refused'), 'err'); }
        }).catch(function () { kb.disabled = false; });
      };
      r.appendChild(kb);
    }
    list.appendChild(r);
    if (jobOut[j.id]) {
      var pre = el('pre', 'jo' + (jobFull[j.id] ? ' full' : ''), jobOut[j.id]);
      list.appendChild(pre); jobPre[j.id] = pre;
      pre.scrollTop = pre.scrollHeight;
    }
  });
}
function jobOutput(d) {
  var id = d.job;
  if (id == null) { return; }
  var t = (jobOut[id] || '') + (d.stream === 'stderr' ? String(d.text || '') : String(d.text || ''));
  jobOut[id] = jobFull[id] ? t : t.slice(-16000);
  var pre = jobPre[id];
  if (pre && pre.isConnected) {
    var end = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 30;
    pre.textContent = jobOut[id];
    if (end) { pre.scrollTop = pre.scrollHeight; }
  } else { jobsRender(); }
}
$('#jobs').addEventListener('toggle', jobsRender);

function toolOut(d, text) {
  if (!d._out) { d._bd.appendChild(el('small', '', 'output')); d._out = el('pre'); d._bd.appendChild(d._out); d._raw = ''; }
  d._raw = (d._raw + text).slice(-16000);
  d._out.textContent = d._raw;
  d._out.scrollTop = d._out.scrollHeight;
  var ls = d._raw.split('\n').filter(function (x) { return x.trim(); });
  d._tail.textContent = ls.length ? ls[ls.length - 1] : '';
}
// live output belongs to the tool that produced it: pick the OPEN row with this
// tool's name (an absent name means run_command, the only streaming tool on
// older servers). The last open row is only a fallback for parallel tools.
function findOpenTool(name, rows) {
  var want = String(name || 'run_command'), hit = null, last = null;
  for (var i = 0; i < rows.length; i++) {
    var r = rows[i];
    if (!r.classList || !r.classList.contains('run')) { continue; }
    last = r;
    if (!hit && (r._name === want || (r._mcp && (r._mcp.tool === want || r._mcp.raw === want)))) { hit = r; }
  }
  return hit || last;
}
function showDiff(path, diff) {
  var x = el('details', 'tool diff ok'), s = el('summary');
  var lines = String(diff || '').split('\n'), a = 0, r = 0;
  lines.forEach(function (l) { if (/^\+(?!\+\+)/.test(l)) { a++; } else if (/^-(?!--)/.test(l)) { r++; } });
  s.appendChild(el('span', 'st', '\u00B1'));
  s.appendChild(el('span', 'fh', '\u270F\uFE0F edited ' + short(path, 64)));
  s.appendChild(el('span', 'nm', 'edit'));
  s.appendChild(el('span', 'ar', String(path || '')));
  var c = el('span', 'tm'); c.innerHTML = '<span style="color:var(--ok)">+' + a + '</span> <span style="color:var(--bad)">\u2212' + r + '</span>';
  s.appendChild(c); x.appendChild(s);
  var bd = el('div', 'bd'), pre = el('pre');
  lines.forEach(function (l) {
    var k = /^\+(?!\+\+)/.test(l) ? 'a' : /^-(?!--)/.test(l) ? 'd' : /^@@/.test(l) ? 'hh' : '';
    var sp = el('span', k, l + '\n'); pre.appendChild(sp);
  });
  bd.appendChild(pre); x.appendChild(bd);
  return push(x);
}
// ---- workers: one card per worker, live or rebuilt from the worker log -------
var workers = {}, wkById = {}, wkSeq = 0, batchOrd = {}, batchN = 0;
function wkKey(ag) { return String(ag.uid || ag.id); }
function wkPar(p) { return p == null || p === '' || String(p) === 'main' ? '' : String(p); }
// a sub-worker's manager card, resolved once while that id still names it (ids restart per batch)
function wkLink(w) {
  if (w.pk || !w.par) { return; }
  var m = workers[w.par] || wkById[w.par];
  if (m && m !== w && m.key) { w.pk = m.key; }
}
function taskOf(label) { return String(label || '').replace(/^[\w .-]{1,40}:\s*/, ''); }
function wkGet(ag) {
  var key = wkKey(ag), w = workers[key];
  if (w) { return w; }
  // the agents tree has no uid and can arrive before the first event of a worker:
  // its card is this same worker, so take it over instead of drawing a second one
  w = wkById[String(ag.id)];
  if (w && !w.done && !ag.uid) { return w; }
  if (w && !w.done && w.key === w.id) {
    var old = w.key;
    delete workers[old];
    w.key = key; workers[key] = w;
    Object.keys(workers).forEach(function (k) { if (workers[k].pk === old) { workers[k].pk = key; } });
    stripSoon();
    return w;
  }
  var d = el('details', 'wk run'), s = el('summary'), top = el('div', 'wt');
  var st = el('span', 'wst'); st.innerHTML = '<span class="spin"></span>';
  var role = ag.job || (ag.role && ag.role !== 'worker' ? ag.role : '') || 'worker';
  var lb = el('span', 'wl', taskOf(ag.label)), mt = el('span', 'wm');
  top.appendChild(st); top.appendChild(el('span', 'wn', '#' + ag.id + ' ' + role)); top.appendChild(lb); top.appendChild(mt);
  s.appendChild(top);
  var dn = el('div', 'wd', 'starting\u2026'); s.appendChild(dn);
  d.appendChild(s);
  var b = el('div', 'wb'), task = el('div', 'task', taskOf(ag.label)), tools = el('div');
  b.appendChild(task); b.appendChild(tools); d.appendChild(b);
  w = workers[key] = { id: String(ag.id), el: d, st: st, lb: lb, mt: mt, dn: dn, task: task, tools: tools, b: b,
    raw: '', n: 0, tps: '', ctx: 0, done: false, tl: {}, nm: '#' + ag.id + ' ' + role, t0: Date.now(),
    key: key, seen: Date.now(), seq: ++wkSeq, ts: 0, par: wkPar(ag.parent), pk: '' };
  wkById[String(ag.id)] = w;
  wkTagBatch(w);
  wkLink(w);
  dropWait();
  push(d);
  stripSoon();
  return w;
}
// ---- pinned worker strip (above the plan): workers scroll away with the chat,
// this keeps every one of them in reach — tap a row to jump to its card
var wsRows = {}, wsTick = 0, wsWasLive = false, wsPend = 0, wsMB = false, wsNB = 0;
var wsUser = false, wsAuto = null, wsSum = null;   // wsUser: the user toggled the strip during this run
function wsAgo(ms) {
  var s = Math.max(0, Math.round(ms / 1000));
  if (s < 60) { return s + 's'; }
  var m = Math.floor(s / 60);
  return m < 60 ? m + 'm' + ('0' + (s % 60)).slice(-2) : Math.floor(m / 60) + 'h' + ('0' + (m % 60)).slice(-2);
}
function stripSoon() {
  if (wsPend) { return; }
  wsPend = setTimeout(function () {
    wsPend = 0;
    try { stripRender(); } catch (e) { console.error('worker strip', e); }
  }, 60);
}
// pure: start order (server start time, else first seen; ties by arrival), each
// manager's sub-workers right under it. items [{k, t, seq, p}] -> [{k, depth}]
function wsOrder(items) {
  var by = {}, kids = {}, roots = [], out = [], done = {};
  items.forEach(function (it) { by[it.k] = it; });
  items.forEach(function (it) {
    if (it.p && it.p !== it.k && by[it.p]) { (kids[it.p] = kids[it.p] || []).push(it); } else { roots.push(it); }
  });
  function cmp(a, b) { return ((+a.t || 0) - (+b.t || 0)) || ((+a.seq || 0) - (+b.seq || 0)); }
  function walk(list, depth) {
    list.slice().sort(cmp).forEach(function (it) {
      if (done[it.k]) { return; }
      done[it.k] = 1;
      out.push({ k: it.k, depth: depth });
      if (kids[it.k]) { walk(kids[it.k], depth + 1); }
    });
  }
  walk(roots, 0);
  walk(items.filter(function (it) { return !done[it.k]; }), 0);   // a parent loop: list, never drop
  return out;
}
function wsSet(node, s) { if (node.textContent !== s) { node.textContent = s; } }
function wsOpen(box, v) { if (box.open !== v) { wsAuto = v; box.open = v; } }
function wsCalm() { return !!(window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches); }
function stripRender() {
  var box = $('#wstrip'), list = box.querySelector('.wsl');
  var ks = Object.keys(workers);
  var order = wsOrder(ks.map(function (k) {
    var w = workers[k];
    return { k: k, t: w.ts || w.seen || 0, seq: w.seq || 0, p: w.pk || '' };
  }));
  var live = ks.filter(function (k) { return !workers[k].done; }).length;
  // rows from several task batches: hub ids restart per batch, so a later '#1' needs its batch tag
  var bset = {}; ks.forEach(function (k) { if (workers[k].bk) { bset[workers[k].bk] = 1; } });
  wsNB = Object.keys(bset).length; wsMB = wsNB > 1;
  batchPrune();   // a tick alone ages out old recaps (no batch frame needed)
  var bs = batchList(), blive = bs.filter(batchLive), bfin = bs.filter(function (d) { return d.final; });
  var keep = bfin.filter(function (d) { return Date.now() - (+d._tf || 0) < FIN_MS; });
  // a young recap holds the strip open (and ticking) after the last worker ends
  if ((live || keep.length) && !wsTick) { wsTick = setInterval(stripSoon, 1000); }
  if (!live && !keep.length && wsTick) { clearInterval(wsTick); wsTick = 0; }
  Object.keys(wsRows).forEach(function (k) {
    if (!workers[k] || workers[k].el !== wsRows[k].w.el) { wsRows[k].row.remove(); delete wsRows[k]; }
  });
  // swarm batches: a live one keeps the strip up; a finished one keeps its
  // recap for ~60 s even once the worker cards are gone (bfin -> keep above)
  var badBy = batchBad();
  if (!ks.length && !blive.length && !keep.length) { box.style.display = 'none'; wsWasLive = false; wsUser = false; return; }
  if (box.style.display !== 'block') { box.style.display = 'block'; }
  // open/close only on the 0->N and N->0 edges, never against a tap made during this run
  if (live && !wsWasLive && !wsUser) { wsOpen(box, true); }
  if (!live && wsWasLive) { if (!wsUser) { wsOpen(box, false); } wsUser = false; }
  wsWasLive = live > 0;
  if (!wsSum) {
    var sm = box.querySelector('summary');
    sm.textContent = '\u2699 ';
    wsSum = { b: el('b', ''), r: el('span', ''), bt: el('span', 'bt'), bar: el('span', 'bbar') };
    wsSum.fill = el('u');
    wsSum.bar.appendChild(wsSum.fill);
    sm.appendChild(wsSum.b); sm.appendChild(wsSum.r); sm.appendChild(wsSum.bt); sm.appendChild(wsSum.bar);
  }
  wsSet(wsSum.b, live ? live + ' running' : (ks.length ? 'workers done' : 'swarm'));
  wsSet(wsSum.r, ks.length ? ' \u00B7 ' + ks.length + ' worker' + (ks.length > 1 ? 's' : '') + (wsMB ? ' in ' + wsNB + ' batches' : '') +
    (box.open ? '' : ' \u2014 tap to show') : '');
  batchHead(bs, blive, keep);
  order.forEach(function (it, i) {
    var k = it.k, w = workers[k], o = wsRows[k];
    if (!o) {
      o = wsRows[k] = { w: w, row: el('button', 'wsr'), i: el('span', 'i'), n: el('span', 'n'), d: el('span', 'd'), t: el('span', 't'), st: '', dp: -1, bd: null, to: null };
      o.row.type = 'button';
      [o.i, o.n, o.d, o.t].forEach(function (s) { o.row.appendChild(s); });
      o.row.onclick = function () {
        w.el.open = true;
        w.el.scrollIntoView({ block: 'start', behavior: wsCalm() ? 'auto' : 'smooth' });
      };
    }
    // move a row only when its slot is wrong: re-inserting restarts its spinner and drops a tap
    var ref = list.children[i];
    if (ref !== o.row) { list.insertBefore(o.row, ref || null); }
    var st = w.done ? (w.el.classList.contains('ok') ? 'ok' : w.el.classList.contains('fail') ? 'fail' : 'end') : 'run';
    var dp = Math.min(it.depth, 4), bd = badBy[w.id] ? ' bad' : '';
    var to = (w.el.classList.contains('to') || badBy[w.id] === 'timeout') && w.done;
    if (st !== o.st || dp !== o.dp || bd !== o.bd || to !== o.to) {
      if (st !== o.st || to !== o.to) {
        if (st === 'run') { o.i.textContent = ''; o.i.appendChild(el('span', 'spin')); }
        else { o.i.textContent = st === 'ok' ? '\u2713' : st === 'fail' ? (to ? '\u23F1' : '\u2717') : '\u00B7'; }
      }
      if (dp !== o.dp) { o.row.style.paddingLeft = (8 + dp * 14) + 'px'; }
      o.st = st; o.dp = dp; o.bd = bd; o.to = to;
      o.row.className = 'wsr ' + st + (dp ? ' sub' : '') + bd;
    }
    wsSet(o.n, (wsMB && w.bk && batchOrd[w.bk] ? 'B' + batchOrd[w.bk] + ' ' : '') + (w.nm || ('#' + w.id)));
    wsSet(o.d, w.dn.textContent || w.lb.textContent || '');
    wsSet(o.t, w.done ? '' : wsAgo(Date.now() - (w.t0 || Date.now())));
  });
}
// ---- swarm batches: one task-tool fan-out is one batch. Its progress line
// lives in the strip head ('⚡ 5/8 · 1 failed · 1:12' + a thin bar) so it stays
// in sight while the worker cards scroll away. SSE 'batch' drives it live and
// /api/state replays the same payloads after a reload.
var batches = {};
function fmtEl(sec) {
  var s = Math.max(0, Math.round(+sec || 0));   // the payload's elapsed is SECONDS
  return Math.floor(s / 60) + ':' + ('0' + (s % 60)).slice(-2);
}
function batchLive(d) { return !!d && !d.final; }
function batchList() {
  var out = [];
  Object.keys(batches).forEach(function (k) { out.push(batches[k]); });
  out.sort(function (a, b) { return (+a._t0 || 0) - (+b._t0 || 0); });
  return out;
}
// payload 'failed' already counts timeouts; the line says how many of them
// were: '2 failed (1 timeout)', or just '1 timeout' when all failures were.
function batchTos(d) {
  var n = 0;
  ((d && d.workers) || []).forEach(function (w) { if (w && String(w.status) === 'timeout') { n++; } });
  return n;
}
function failTxt(fl, to) {
  if (!fl) { return to ? to + ' timeout' : ''; }
  if (to && to >= fl) { return to + ' timeout'; }
  return fl + ' failed' + (to ? ' (' + to + ' timeout)' : '');
}
// the agent id a batch row points at (a bare id, or {id, chat})
function wAgentId(w) {
  var a = w && w.agent;
  return String(a && typeof a === 'object' && a.id != null ? a.id : a);
}
// agent ids a batch reported as timed out: the hub record can still say 'stopped'
function batchToMap() {
  var to = {};
  batchList().forEach(function (b) {
    (b.workers || []).forEach(function (w) {
      if (w && String(w.status) === 'timeout') { to[wAgentId(w)] = 1; }
    });
  });
  return to;
}
// a worker the batch timed out wears the same \u23F1 as a hub 'timeout'
function wkMarkTo(w) {
  if (!w) { return; }
  if (!w.el.classList.contains('to')) { w.el.classList.add('to'); }
  if (w.done && w.st.textContent !== '\u23F1') { w.st.textContent = '\u23F1'; }
}
// a finished batch is drawn, then dropped, for this long (keeps the recap short)
var FIN_MS = 60000, FIN_KEEP = 5;
function batchPrune() {
  var nw = Date.now(), fin = [];
  Object.keys(batches).forEach(function (k) {
    var d = batches[k];
    if (!d || !d.final) { return; }
    if (nw - (+d._tf || 0) > FIN_MS) { delete batches[k]; return; }
    fin.push({ k: k, t: +d._tf || 0 });
  });
  fin.sort(function (a, b) { return b.t - a.t; });
  for (var i = FIN_KEEP; i < fin.length; i++) { delete batches[fin[i].k]; }
}
function batchApply(d) {
  if (!d || d.batch == null) { return; }
  var k = String(d.batch), old = batches[k]; if (!batchOrd[k]) { batchOrd[k] = ++batchN; }
  d._t0 = (old && old._t0) || Date.now();
  batches[k] = d;
  if (d.final) { d._tf = Date.now(); }
  (d.workers || []).forEach(function (x) {
    var c = x && x.agent != null ? wkById[wAgentId(x)] : null;
    batchTagOne(c, x, k);
    if (x && String(x.status) === 'timeout') { wkMarkTo(c); }
  });
  // the final payload leaves a one-line recap in the log (once per batch)
  if (d.final && !(old && old.final)) {
    var fl = +d.failed || 0, tot = +d.total || 0, dn = +d.done || 0;
    var ft = failTxt(fl, batchTos(d));
    info('\u26A1 ' + (d.label ? short(d.label, 40) + ': ' : '') + 'swarm ' + dn + '/' + tot + ' done' +
      (ft ? ' \u00B7 ' + ft : '') + ' \u00B7 ' + fmtEl(d.elapsed), fl ? 'info err' : 'info');
  }
  batchPrune();
  stripSoon();
}
// reload resync: GET /api/state carries the batches still running (a list, or
// an id-keyed object on a server that keeps a map)
function batchSync(list) {
  var arr = [];
  if (Array.isArray(list)) { arr = list; }
  else if (list && typeof list === 'object') {
    arr = Object.keys(list).map(function (k) {
      var d = list[k];
      if (d && typeof d === 'object' && d.batch == null) { d.batch = k; }
      return d;
    });
  }
  var seen = {};
  arr.forEach(function (d, i) {
    if (!d || d.batch == null) { return; }
    var k = String(d.batch), old = batches[k]; if (!batchOrd[k]) { batchOrd[k] = ++batchN; }
    seen[k] = 1;
    if (old && old.final && !d.final) { return; }   // a stale frame cannot undo a final
    // keep the server's order, on the same clock as batchApply's Date.now()
    d._t0 = (old && old._t0 != null) ? old._t0 : Date.now() + i;
    if (d.final) { d._tf = (old && old._tf) || Date.now(); }
    batches[k] = d;
    (d.workers || []).forEach(function (x) { batchTagOne(x && x.agent != null ? wkById[wAgentId(x)] : null, x, k); });
  });
  // a batch the server no longer reports is gone, unless its recap is still young
  Object.keys(batches).forEach(function (k) {
    var d = batches[k];
    if (seen[k]) { return; }
    if (d && d.final && Date.now() - (+d._tf || 0) < FIN_MS) { return; }
    delete batches[k];
  });
  batchPrune();
  stripSoon();
}
// workers a batch reported as failed or timed out, by agent id (strip highlight)
// tag a new card with the live batch that reports its hub id as running (newest batch first)
function wkTagBatch(w) {
  if (!w || w.bk) { return; }
  var bs = batchList().reverse();
  for (var i = 0; i < bs.length; i++) {
    var hit = (bs[i].workers || []).some(function (x) { return x && x.agent != null && wAgentId(x) === w.id && String(x.status) === 'running'; });
    if (hit) { w.bk = String(bs[i].batch); return; }
  }
}
// a card joins the batch whose row agrees with it (live row = live card): hub ids repeat across batches
function batchTagOne(c, x, k) {
  if (c && x && !c.bk && (String(x.status) === 'running') === !c.done) { c.bk = k; }
}
// '3/6' for one batch; 'B1 3/6, B2 0/4' when rows from several batches are listed
function batchFrac(show, dn, tot) {
  if (show.length < 2 && !wsMB) { return dn + '/' + tot; }
  return show.map(function (d) { var o = batchOrd[String(d.batch)]; return (o ? 'B' + o + ' ' : '') + (+d.done || 0) + '/' + (+d.total || 0); }).join(', ');
}
function batchBad() {
  var bad = {};
  batchList().forEach(function (b) {
    (b.workers || []).forEach(function (w) {
      if (!w || !w.agent) { return; }
      var s = String(w.status || '');
      // the backend's failure statuses; 'failed' is only the payload's count
      if (s === 'limit' || s === 'stuck' || s === 'stopped' || s === 'error' || s === 'timeout') {
        bad[wAgentId(w)] = s;
      }
    });
  });
  return bad;
}
// the head line: live batches win; once none is left a finished one keeps its
// recap (dimmed) while the strip is still on screen
function batchHead(all, live, fin) {
  var bt = wsSum.bt, bar = wsSum.bar, fill = wsSum.fill;
  bt.innerHTML = ''; bar.style.display = 'none';
  var show = live.length ? live : (all.length ? fin.slice(-1) : []);
  if (!show.length) { bt.style.display = 'none'; return; }
  bt.style.display = '';
  var tot = 0, dn = 0, fl = 0, to = 0, rn = 0, qd = 0, elap = 0, lbl = [];
  show.forEach(function (d) {
    tot += +d.total || 0; dn += +d.done || 0; fl += +d.failed || 0; to += batchTos(d); rn += +d.running || 0; qd += +d.queued || 0;
    elap = Math.max(elap, +d.elapsed || 0);
    if (d.label) { lbl.push(String(d.label)); }
  });
  var ft = failTxt(fl, to);
  bt.className = 'bt' + (live.length ? '' : ' fin');
  bt.title = lbl.join(' \u00B7 ');
  bt.appendChild(document.createTextNode(' \u00B7 \u26A1 ' + batchFrac(show, dn, tot) +
    (ft ? ' \u00B7 ' + ft : '') + (live.length && qd ? ' \u00B7 ' + qd + ' queued' : '') +
    ' \u00B7 ' + fmtEl(elap)));
  if (!live.length || !tot) { return; }
  var f = Math.min(1, Math.max(0, (dn + fl) / tot));
  bar.style.display = 'inline-block';
  fill.style.width = (f * 100).toFixed(1) + '%';
  fill.style.background = fl ? 'var(--bad)' : 'var(--ok)';
}
$('#wstrip').addEventListener('toggle', function () {
  var box = $('#wstrip');
  if (wsAuto !== null && box.open === wsAuto) { wsAuto = null; }   // our own open/close
  else { wsAuto = null; if (wsWasLive) { wsUser = true; } }        // the user's tap wins for this run
  stripSoon();
});
function wkMeta(w) {
  var p = [];
  if (w.n) { p.push(w.n + (w.n === 1 ? ' tool' : ' tools')); }
  if (w.ctx) { p.push(fmtN(w.ctx) + ' ctx'); }
  if (w.tps && !w.done) { p.push(w.tps + ' t/s'); }
  w.mt.textContent = p.join(' \u00B7 ');
}
function wkEnd(w, ok, text, kind) {
  if (w.done) { return; }
  w.done = true;
  w.t1 = Date.now();
  w.el.classList.remove('run');
  if (ok != null) { w.el.classList.add(ok ? 'ok' : 'fail'); }
  w.st.textContent = ok == null ? '\u00B7' : ok ? '\u2713' : '\u2717';
  if (kind === 'timeout') { w.el.classList.add('to'); w.st.textContent = '\u23F1'; }
  Array.prototype.forEach.call(w.tools.querySelectorAll('.tool.run'), function (t) { toolDone(t, null); });
  if (text) {
    w.b.appendChild(el('small', '', 'report'));
    var r = el('div', 'msg assistant'); r.innerHTML = md(text); r._raw = text; w.b.appendChild(r);
  }
  // a worker that never called a tool kept 'starting\u2026' in its strip row
  var dt = w.dn.textContent || '';
  if (!dt || dt === 'starting\u2026') {
    var sm = [];
    if (+w.stp || 0) { sm.push((+w.stp || 0) + ' steps'); }
    if (w.n) { sm.push(w.n + ' tools'); }
    if (+w.tok || 0) { sm.push(fmtN(+w.tok || 0) + ' tok'); }
    w.dn.textContent = sm.length ? sm.join(' \u00B7 ') : 'done';
  }
  wkMeta(w);
  stripSoon();
}
// one worker-stamped event (live SSE, or a row of the saved worker log)
function wkEvent(ev, d) {
  var ag = agentOf(d);
  if (!ag) { return false; }
  if (ag.chat != null && String(ag.chat) !== String(chat)) { return true; }   // another chat's worker
  var w = wkGet(ag), t;
  if (!w.par && wkPar(ag.parent)) { w.par = wkPar(ag.parent); wkLink(w); }
  if (ev === 'info') {
    var m = /^#\d+ [^:]*started: ([\s\S]*)$/.exec(String(d.text || ''));
    if (m) { w.task.textContent = m[1]; } else { w.dn.textContent = short(d.text, 140); }
  } else if (ev === 'tool_start') {
    w.n++;
    t = addTool(d.name, d.args, null, null, null, w.tools);
    if (d.id != null) { w.tl[d.id] = t; }
    w.dn.textContent = friendlyText(d.name, d.args, true);
    w.raw = '';
  } else if (ev === 'tool_end') {
    toolDone(w.tl[d.id], !!d.ok, d.result);
  } else if (ev === 'media') {
    mediaShot(d, w.tl);
  } else if (ev === 'tool_output') {
    t = findOpenTool(d.name, w.tools.querySelectorAll('details.tool'));
    if (t) { toolOut(t, String(d.text || '')); }
    var ls = String(d.text || '').split('\n').filter(function (x) { return x.trim(); });
    if (ls.length) { w.dn.textContent = ls[ls.length - 1]; }
  } else if (ev === 'delta') {
    w.raw = (w.raw + (d.text || '')).slice(-600);
    w.dn.textContent = '\u270E ' + w.raw.replace(/\s+/g, ' ').slice(-160);
  } else if (ev === 'reasoning') {
    if (w.dn.textContent.indexOf('thinking') !== 0) { w.dn.textContent = 'thinking\u2026'; }
  } else if (ev === 'tool_draft') {
    w.dn.textContent = '\u270D writing ' + String(d.name || 'a tool call') + '\u2026 ' + fmtN(d.chars) + ' chars';
  } else if (ev === 'speed') {
    if (d.gen_tps) { w.tps = d.gen_tps; }
  } else if (ev === 'agent_final') {
    wkEnd(w, d.ok !== false, String(d.text || ''));
  }
  wkMeta(w);
  stripSoon();
  return true;
}
// the agent tree (SSE 'agents' or GET /api/agents): status, doing, sizes.
// Only these end a card: a worker is 'idle' between its 'started' line and its
// first model call, and closing it there left a \u2717 on a worker that runs.
var WK_END = { done: 1, limit: 1, stopped: 1, error: 1, timeout: 1 };
function wkTree(list) {
  var toMap = batchToMap();   // the batch knows about a timeout before the hub does
  (list || []).forEach(function (r) {
    if (!r) { return; }
    if (String(r.id) === 'main' || r.role === 'main') {
      // the run's real start (the PC's clock), not when this page loaded
      if (run && busy && +r.started > 0 && String(r.status) === 'running') { run.t0 = Math.min(run.t0, +r.started * 1000); }
      if (busy && r.doing && !cur && !think && String(r.status) === 'running') {
        var dg = String(r.doing);
        if (/^calling task/.test(dg)) { dg = 'waiting for the workers'; dropWait(); }
        if (phase !== dg) { sub(dg); }
      }
      return;
    }
    var w = wkById[String(r.id)], st = String(r.status || '');
    if (!w) {
      if (st !== 'running') { return; }
      w = wkGet({ id: r.id, job: r.job, role: r.role, label: r.label, parent: r.parent });
    }
    if (+r.started > 0 && !w.done) { w.t0 = +r.started * 1000; }   // the PC clock, not page load
    if (+r.started > 0) { w.ts = +r.started * 1000; }   // start order for the strip
    if (!w.par && wkPar(r.parent)) { w.par = wkPar(r.parent); wkLink(w); }
    if (r.ctx_tokens) { w.ctx = +r.ctx_tokens || 0; }
    if (r.tool_calls) { w.n = Math.max(w.n, +r.tool_calls || 0); }
    if (+r.steps > 0) { w.stp = +r.steps || 0; }
    if (+r.tokens > 0) { w.tok = +r.tokens || 0; }
    if (st === 'running') {
      if (r.doing && !/^calling /.test(w.dn.textContent)) {
        if (!w.raw && !w.tools.querySelector('.tool.run')) { w.dn.textContent = String(r.doing); }
      }
    } else if (WK_END[st]) {
      // a batch timeout outranks the hub's 'stopped': \u23F1, not a user stop
      var wto = st === 'timeout' || !!toMap[String(r.id)];
      wkEnd(w, st === 'done' ? true : (st === 'stopped' && !wto) ? null : false,
        r.result ? String(r.result) : '', wto ? 'timeout' : st);
    }
    wkMeta(w);
  });
}
function wkPoll() {
  return api('GET', q('/api/agents')).then(function (j) {
    var rows = j.agents || [], live = {};
    rows.forEach(function (r) { if (String(r.status) === 'running') { live[String(r.id)] = 1; } });
    // cards from earlier runs that the tree no longer reports as running
    Object.keys(workers).forEach(function (k) {
      var w = workers[k];
      if (!w.done && (wkById[w.id] !== w || !live[w.id])) {
        var r = rows.filter(function (x) { return String(x.id) === w.id; })[0];
        if (wkById[w.id] !== w || !r) { wkEnd(w, null, ''); }
      }
    });
    wkTree(rows);
  }).catch(function (e) { console.warn('worker poll', e); });
}
// ---- other chats: say so when a different chat of this folder is working ----
function showOthers(rows) {
  var o = (rows || []).filter(function (c) { return c.busy && c.id !== chat; }), b = $('#others');
  if (!o.length) { b.style.display = 'none'; return; }
  b.innerHTML = '';
  b.appendChild(el('b', '', '\u25CF '));
  b.appendChild(document.createTextNode(o.length === 1
    ? 'another chat is working: ' + short(o[0].title || o[0].id, 48) + ' \u00B7 open'
    : o.length + ' other chats are working \u00B7 open'));
  b.onclick = function () { if (o.length === 1) { switchChat(o[0].id); } else { $('#menu').onclick(); } };
  b.style.display = 'block';
}
setInterval(function () {
  if (document.visibilityState !== 'visible') { return; }
  api('GET', '/api/chats').then(function (j) {
    if (j.chats) { chatRows = j.chats; showOthers(chatRows); }
  }).catch(function () { });
  if (busy) { wkPoll(); }
}, 4000);

// ---- the live part: waiting dots, thinking, tokens/s while it streams -------
function paint() {
  dirty = false;
  if (!cur) { return; }
  var s = stick || nearEnd();
  cur.innerHTML = md(curRaw); cur._raw = curRaw;
  if (s) { toEnd(); }
}
function schedule() { if (!dirty) { dirty = true; requestAnimationFrame(paint); } }
function newCall() { call = { t0: now(), tf: 0, n: 0 }; }
// force: a prompt_progress frame — the model IS reading a prompt, so show it
// even after tools ran (otherwise every step but the first had no % at all)
function showWait(force) {
  if (!busy || cur || think || (runTools > 0 && !force) || waitEl || col.querySelector('.wk.run')) { return; }
  if (!call) { newCall(); }
  waitEl = push(el('div', 'typing'));
  waitEl.innerHTML = '<i><b></b><b></b><b></b></i><span class="wt">processing prompt</span><s class="pb"><u></u></s>';
}
// a native tool call whose arguments are still streaming (SSE tool_draft): one
// row per call index with the tool, its size so far and the last lines typed;
// tool_start replaces it. Before this a big edit_file looked like a hang.
function draftTail(s) {
  var t = String(s || '').replace(/\\n/g, '\n').replace(/\\t/g, '  ').replace(/\\"/g, '"');
  return t.split('\n').slice(-4).join('\n');
}
function toolDraft(d) {
  var k = String(d.index || 0), r = drafts[k];
  if (!r || !r.isConnected) {
    closeCur(); dropWait(); thinkEnd();
    r = drafts[k] = push(el('div', 'tool draft'));
    r.innerHTML = '<div class="dh"><span class="st">\u270D</span><span class="dl"></span></div><pre class="dt"></pre>';
  }
  r.querySelector('.dl').textContent = 'writing ' + String(d.name || 'a tool call') + '\u2026 ' + fmtN(d.chars) + ' chars';
  r.querySelector('.dt').textContent = draftTail(d.tail);
  if (!busy) { setBusy(true); }
  sub('writing ' + String(d.name || 'a tool call'));
  if (stick) { toEnd(); }
}
function dropDrafts() {
  Object.keys(drafts).forEach(function (k) { if (drafts[k].isConnected) { drafts[k].remove(); } });
  drafts = {};
}
function dropWait() { if (waitEl) { waitEl.remove(); waitEl = null; } }
function dropLive() { if (liveEl) { liveEl.remove(); liveEl = null; } }
function gotToken() {
  dropWait();
  if (!call) { newCall(); }
  if (!call.tf) { call.tf = now(); }
  call.n++;
}
function thinkAdd(text) {
  if (!think) {
    var d = el('details', 'think on'); d.open = true;
    var s = el('summary', '', 'Thinking\u2026'), b = el('div', 'tb');
    d.appendChild(s); d.appendChild(b); push(d);
    think = { el: d, sum: s, body: b, t0: now() };
  }
  think.body.appendChild(document.createTextNode(text));
  think.body.scrollTop = think.body.scrollHeight;
  if (stick) { toEnd(); }
}
function thinkEnd() {
  if (!think) { return; }
  think.el.classList.remove('on'); think.el.open = false;
  think.sum.textContent = 'Thought for ' + fmtMs(now() - think.t0);
  think = null;
}
// a finished thinking block replayed from /api/history: the same look as
// a live one after thinkEnd() (closed, not .on); no duration is saved
function thinkPast(text) {
  var d = el('details', 'think');
  d.appendChild(el('summary', '', 'Thought')); d.appendChild(el('div', 'tb', String(text)));
  return push(d);
}
function tick() {
  var t = now();
  if (waitEl && call) {
    // llama-server streams prompt_progress: tokens processed of the part
    // that was not in its cache (what the llama-server web UI shows as %)
    var pp = call.pp, txt = 'processing prompt', bar = waitEl.querySelector('.pb');
    if (pp && pp.total) {
      var todo = Math.max(1, pp.total - pp.cache), got = Math.max(0, pp.processed - pp.cache);
      var f = Math.min(1, got / todo);
      txt += ' ' + Math.round(f * 100) + '% \u00B7 ' + fmtN(got) + ' / ' + fmtN(todo) + ' tok';
      if (pp.cache) { txt += ' (+' + fmtN(pp.cache) + ' cached)'; }
      if (pp.time_ms > 0 && got > 0 && f < 1) { txt += ' \u00B7 ~' + fmtMs(pp.time_ms / got * (todo - got)) + ' left'; }
      bar.style.display = 'block';
      bar.firstChild.style.width = (f * 100).toFixed(1) + '%';
    }
    waitEl.querySelector('.wt').textContent = txt + ' \u00B7 ' + fmtMs(t - call.t0);
  }
  if (think) { think.sum.textContent = 'Thinking\u2026 ' + fmtMs(t - think.t0); }
  var anc = cur || (think && think.el);
  if (anc && call && call.tf) {
    if (!liveEl) { liveEl = el('div', 'stats live'); }
    if (anc.nextSibling !== liveEl) { anc.parentNode.insertBefore(liveEl, anc.nextSibling); }
    var g = (t - call.tf) / 1000;
    liveEl.innerHTML = '<i></i>';
    pill(liveEl, 't/s', g > 0.4 ? (call.n / g).toFixed(1) : '\u2026', 'live, counted from the stream: the exact numbers replace it when the call ends');
    pill(liveEl, 'tokens', fmtN(call.n));
    pill(liveEl, fmtMs(t - call.t0), undefined, 'this model call so far');
    pill(liveEl, 'first token ' + fmtMs(call.tf - call.t0), undefined, 'prompt processing time');
  }
  Array.prototype.forEach.call(col.querySelectorAll('.tool.run'), function (d) {
    if (d._tm) { d._tm.textContent = fmtMs(t - d._t0); }
  });
  renderSub();
  if (busy && stick) { toEnd(); }
}
function closeCur() {
  if (cur) {
    if (dirty) { cur.innerHTML = md(curRaw); cur._raw = curRaw; dirty = false; }
    lastFinal = curRaw;
  }
  dropLive(); thinkEnd();
  cur = null; curRaw = '';
}
function agentOf(d) {
  var a = d && d.agent;
  return a && typeof a === 'object' && a.id != null && String(a.id) !== 'main' ? a : null;
}
function setBusy(b) {
  var was = busy;
  busy = !!b;
  $('#dot').className = busy ? 'busy' : '';
  var s = $('#send');
  s.classList.toggle('stop', busy);
  s.innerHTML = busy ? ICON_STOP : ICON_SEND;
  s.setAttribute('aria-label', busy ? 'stop' : 'send');
  emptyState();
  if (busy && !run) { run = { t0: Date.now(), n: 0, ms: 0, calls: 0 }; }
  if (busy && !ticker) { ticker = setInterval(tick, 250); }
  if (!busy) {
    if (ticker) { clearInterval(ticker); ticker = null; }
    dropWait(); dropLive(); thinkEnd(); dropDrafts(); call = null; runTools = 0; phase = '';
    Array.prototype.forEach.call(col.querySelectorAll(':scope > details.tool.run'), function (t) { toolDone(t, null); });
  }
  if (busy && !was) { showWait(); }
  renderSub();
}

function api(method, path, body) {
  var opt = { method: method, credentials: 'same-origin', headers: {} };
  if (body !== undefined) { opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body); }
  return fetch(path, opt).then(function (r) {
    if (r.status === 401) { location.reload(); throw new Error('locked'); }
    return r.json().catch(function () { return {}; }).then(function (j) { j._status = r.status; return j; });
  });
}
function q(path) { return path + (path.indexOf('?') < 0 ? '?' : '&') + 'session=' + encodeURIComponent(chat); }

var subBase = '';
// the line under the folder name: what is happening right now while busy,
// safety and context fill when idle
function sub(what) { phase = what || ''; renderSub(); }
function renderSub() {
  var t = busy ? (phase || 'working') + (run ? ' \u00B7 ' + fmtMs(now() - run.t0) : '')
    : subBase + (ctxInfo ? ' \u00B7 ' + ctxInfo : '');
  if ($('#sub').textContent !== t) { $('#sub').textContent = t; }
}
function showCtx(used, total) {
  var b = $('#ctxbar');
  used = +used || 0; total = +total || 0;
  if (!used || !total) { b.style.visibility = 'hidden'; ctxInfo = ''; return; }
  var f = Math.min(1, used / total);
  b.style.visibility = 'visible';
  b.firstChild.style.width = (f * 100).toFixed(1) + '%';
  b.firstChild.style.background = f > 0.85 ? 'var(--bad)' : f > 0.6 ? 'var(--warn)' : 'var(--ok)';
  ctxInfo = 'ctx ' + fmtN(used) + ' / ' + fmtN(total);
  b.title = 'context ' + ctxInfo.slice(4) + ' tokens (' + Math.round(f * 100) + '%)';
}
function showPlan(items) {
  var p = $('#plan');
  items = Array.isArray(items) ? items : [];
  if (!items.length) { p.style.display = 'none'; return; }
  var done = items.filter(function (x) { return x.status === 'done'; }).length;
  var at = items.filter(function (x) { return x.status === 'doing'; })[0] ||
    items.filter(function (x) { return x.status !== 'done'; })[0];
  var s = p.querySelector('summary');
  s.innerHTML = '';
  s.appendChild(el('b', '', 'Plan ' + done + '/' + items.length));
  s.appendChild(document.createTextNode(at ? ' \u00B7 ' + (at.content || '') : ' \u00B7 all done'));
  var ol = p.querySelector('ol'); ol.innerHTML = '';
  items.forEach(function (x) { ol.appendChild(el('li', String(x.status || ''), String(x.content || ''))); });
  p.style.display = 'block';
}
function refreshState() {
  var asked = chat;
  return api('GET', q('/api/state')).then(function (s) {
    if (asked !== chat || (s.session && s.session !== chat)) { return; }   // late reply about the chat we left
    if (s._status === 404) { chat = 'main'; localStorage.setItem('godgpt.chat', 'main'); return boot(); }
    root = String(s.root || '');
    $('#folder').textContent = root.split(/[\\/]/).filter(Boolean).pop() || root || 'GodGPT';
    $('#folder').title = root;
    var model = String(s.served_by || s.model || '?');
    $('#model').textContent = model.split('/').pop();
    $('#model').title = model + (s.model_override === true ? ' · this chat' + (s.profile ? ' (' + s.profile + ')' : '') : '');
    $('#model').classList.toggle('override', s.model_override === true);
    subBase = (s.plan_mode ? 'plan mode · ' : '') + 'safety ' + (s.safety || '?');
    var tot = s.stats && s.stats.total;
    if (tot) { showCtx(tot.ctx, tot.num_ctx); }
    setBusy(s.busy);
    // swarm: the server's per-chat truth wins unless the user just toggled it
    // here and the next send hasn't carried the choice yet
    if (!swarmDirty) { swarmOn = s.swarm === true; }
    renderSwarm();
    renderSub();
    if (!s.busy) { run = null; }
    if (s.batches) { batchSync(s.batches); }   // reloaded mid-fan-out: the batches are still running
    chatRows = s.chats || [];
    showOthers(chatRows);
  }).catch(function () { $('#dot').className = 'off'; $('#sub').textContent = 'offline — retrying…'; });
}
// a message this page sent: {text, chat, el (its bubble), at}. The user_msg the
// server echoes for it is skipped; a history reload (chat switch, resync) that
// wiped the bubble before the server had the message puts it back.
function ownAdd(text, bubble) { var o = { text: text, chat: chat, el: bubble, at: Date.now() }; ownSent.push(o); return o; }
function ownDrop(o) { var i = ownSent.indexOf(o); if (i >= 0) { ownSent.splice(i, 1); } }
function ownTake(text) {
  for (var i = 0; i < ownSent.length; i++) {
    if (ownSent[i].chat === chat && ownSent[i].text === text) { ownSent.splice(i, 1); return true; }
  }
  return false;
}
// after the column was rebuilt from /api/history: a message sent while the
// history was in flight is not in it, and its echo (if already replayed) was
// skipped — without this the user's message vanished, mostly on a chat switch
function ownRestore(rows) {
  var recent = rows.slice(-8).filter(function (r) { return r.role === 'user'; })
    .map(function (r) { return String(r.text || '').trim(); });
  ownSent = ownSent.filter(function (o) {
    if (o.chat !== chat || Date.now() - o.at > 1800000) { return false; }
    if (recent.indexOf(o.text) >= 0) { return false; }   // the history has it now
    if (o.el && !o.el.isConnected) { push(o.el); }
    return true;
  });
}
function switchChat(id) { closeChatSheet(); chat = id; swarmDirty = false; localStorage.setItem('godgpt.chat', id); drawer(false); boot(); }

function loadHistory() {
  var my = ++gen;
  return api('GET', q('/api/history')).then(function (j) {
    if (my !== gen) { return; }
    histSeq = lastId = String(j.seq || '');
    col.innerHTML = ''; cur = null; curRaw = ''; toolEls = {}; cards = {};
    waitEl = null; liveEl = null; think = null; runTools = 0; dirty = false;
    workers = {}; wkById = {}; drafts = {}; stripSoon();
    jobsReset(); jobsFetch();
    var rows = j.rows || [];
    // the server replays the last 240 rows (agent.history_view)
    if (rows.length >= 240) { col.appendChild(el('div', 'info', '(older messages not shown)')); }
    // worker log entries go after rows[after-1], before rows[after]
    var wl = (j.workers || []).slice().sort(function (a, b) { return (a.seq || 0) - (b.seq || 0); }), wi = 0;
    function flushW(upto) {
      while (wi < wl.length && (+wl[wi].after || 0) <= upto) { var e = wl[wi++]; wkEvent(e.ev, e.d || {}); }
    }
    rows.forEach(function (r, i) {
      flushW(i);
      if (typeof r.reasoning === 'string' && r.reasoning) { thinkPast(r.reasoning); }
      if (r.role === 'user') { if (!replayShot(r)) { addMsg('user', r.text || '', r.images); } }
      else if (r.role === 'assistant') { attachSpeed(addMsg('assistant', r.text || ''), null, r.model); lastFinal = r.text || ''; }
      else if (r.role === 'tool') {
        // '(stopped here)': the call has no saved result yet. While the chat
        // is busy that is the call in flight (a task waiting on its workers)
        var open = r.result === '(stopped here)';
        if (open && busy) { runTools++; }
        var tr = addTool(r.name, r.args, open ? (busy ? null : false) : r.ok !== false, null, open ? '' : r.result);
        if (r.id) { tr._cid = String(r.id); tr._mi = r.mi; if (!open) { addFull(tr); } }
      }
    });
    flushW(Infinity);
    ownRestore(rows);
    // the main agent's step in flight (newer servers). The stream resumes
    // from seq, so later 'reasoning'/'delta' events continue these blocks:
    // thinkAdd() keeps appending to `think`, the delta handler to cur/curRaw
    var lv = (j.live && typeof j.live === 'object') ? j.live : {};
    var lr = typeof lv.reasoning === 'string' ? lv.reasoning : '';
    var lt = typeof lv.text === 'string' ? lv.text : '';
    if (busy || lr || lt) {
      // answer text already started: its thinking is over (as on a live delta)
      if (lr && lt) { thinkPast(lr); } else if (lr) { thinkAdd(lr); }
      if (lt) { cur = addMsg('assistant', ''); curRaw = lt; schedule(); }
    }
    if (!rows.length && !wl.length && !cur && !think && !ownSent.length) { hello(); }
    if (wl.length) { wkPoll(); }
    if (busy) { call = null; showWait(); }
    stick = true; toEnd();
  });
}

function card(id, kind, title, detail, buttons, withInput) {
  var c = el('div', 'card');
  c.appendChild(el('b', '', title));
  if (detail) { c.appendChild(el('pre', '', detail)); }
  var row = el('div', 'row'), box = null;
  if (withInput) { box = el('input'); box.type = 'text'; box.placeholder = 'your answer'; row.appendChild(box); }
  buttons.forEach(function (b) {
    var btn = el('button', 'btn ' + (b.cls || ''), b.label);
    btn.onclick = function () { b.go(box ? box.value : ''); };
    row.appendChild(btn);
  });
  c.appendChild(row);
  cards[kind + id] = c;
  return push(c);
}
function closeCard(key, why) {
  var c = cards[key];
  if (!c || c.classList.contains('closed')) { return; }
  c.classList.add('closed');
  c.querySelectorAll('button,input').forEach(function (b) { b.disabled = true; });
  if (why) { c.appendChild(el('div', 'info', why)); }
}
function showApproval(d) {
  if (cards['a' + d.id]) { return; }
  var who = agentOf(d) ? ' (worker #' + agentOf(d).id + ')' : '';
  var detail = d.diff ? String(d.diff) : JSON.stringify(d.args, null, 2);
  if (detail && detail.length > 6000) { detail = detail.slice(0, 6000) + '\n…'; }
  function decide(v) {
    return function () {
      api('POST', '/api/approve', { id: d.id, decision: v, session: chat }).then(function (j) {
        closeCard('a' + d.id, j.ok ? (v === 'no' ? 'denied' : v === 'all' ? 'allowed (always)' : 'allowed') : (j.error || 'already closed'));
      });
    };
  }
  card(d.id, 'a', 'Allow ' + d.name + who + '?', detail, [
    { label: 'Yes', cls: 'pri', go: decide('yes') },
    { label: 'Always', go: decide('all') },
    { label: 'No', cls: 'bad', go: decide('no') }]);
}
function showAsk(d) {
  if (cards['q' + d.id]) { return; }
  function answer(v) {
    v = String(v || '').trim();
    if (!v) { return; }
    api('POST', '/api/ask', { id: d.id, answer: v, session: chat }).then(function (j) {
      closeCard('q' + d.id, j.ok ? 'answered: ' + v : (j.error || 'already closed'));
    });
  }
  var btns = (d.options || []).map(function (o) { return { label: short(o, 40), go: function () { answer(o); } }; });
  btns.push({ label: 'Send', cls: 'pri', go: answer });
  card(d.id, 'q', d.question || 'Question', '', btns, true);
}

function finish(d) {
  var text = String(d.text || ''), target = null;
  if (cur) {
    if (text && text.replace(/\s+$/, '') !== curRaw.replace(/\s+$/, '')) { curRaw = text; }
    cur.innerHTML = md(curRaw); cur._raw = curRaw; dirty = false;
    target = cur;
    closeCur();
  } else if (text && (lastFinal === null || text.replace(/\s+$/, '') !== String(lastFinal).replace(/\s+$/, ''))) {
    target = addMsg('assistant', text); lastFinal = text;
  }
  if (target) {
    var nx = target.nextSibling;
    if (pendingSpeed) { attachSpeed(target, pendingSpeed, d.model); pendingSpeed = null; }
    else if (!(nx && nx.classList && nx.classList.contains('stats'))) { attachSpeed(target, null, d.model); }
    else { modelPill(nx, d.model); }
  }
  dropWait(); thinkEnd();
}
// one line when a whole run ends: calls, tokens, average speed, time
function runSummary(d) {
  var r = (d.stats && d.stats.run) || {}, mine = run;
  var row = el('div', 'stats');
  var calls = r.reqs || (mine && mine.calls) || 0;
  if (calls > 1 || r.tools) {
    if (mine && mine.ms > 0) { pill(row, 't/s avg', (mine.n / (mine.ms / 1000)).toFixed(1), 'average generation speed over this run'); }
    pill(row, calls + ' model calls');
    if (r.tools) { pill(row, r.tools + ' tools'); }
    if (r.out) { pill(row, fmtN(r.out) + ' tok out'); }
    if (r.in) { pill(row, fmtN(r.in) + ' tok in'); }
    if (r.secs) { pill(row, fmtMs(r.secs * 1000)); }
    push(row);
  }
}

// lastId: id of the last event handled; histSeq: the event the loaded history
// reflects. A reconnect resumes after lastId (the server replays what was
// missed) and only a 'resync' (events gone) reloads the history.
var lastId = '', histSeq = '', hiddenAt = 0;
function connect(since) {
  if (es) { es.close(); }
  var me = es = new EventSource(q('/api/events') + (since ? '&since=' + encodeURIComponent(since) : ''));
  var dropped = false;
  function on(name, fn) {
    me.addEventListener(name, function (e) {
      if (me !== es) { return; }
      if (e.lastEventId) { lastId = e.lastEventId; }
      var d = {};
      try { d = JSON.parse(e.data || '{}'); } catch (x) { }
      fn(d);
    });
  }
  me.onopen = function () {
    $('#dot').className = busy ? 'busy' : '';
    // the browser reconnected with Last-Event-ID: the server replays the gap
    if (dropped) { dropped = false; refreshState(); }
  };
  on('resync', function () { resync(); });
  me.onerror = function () { dropped = true; $('#dot').className = 'off'; };
  on('user_msg', function (d) {
    var t = String(d.text || '').trim();
    if (ownTake(t)) { return; }
    var imgs = (d.images || []).filter(function (p) { return p && p.data_url; });
    if (!t && !imgs.length) { return; }
    closeCur(); addMsg('user', t, imgs);
  });
  on('delta', function (d) {
    if (wkEvent('delta', d)) { return; }
    gotToken(); thinkEnd();
    if (!cur) { cur = addMsg('assistant', ''); curRaw = ''; }
    curRaw += d.text || '';
    schedule();
    if (!busy) { setBusy(true); }
    if (phase !== 'writing') { sub('writing'); }
  });
  on('reasoning', function (d) {
    if (wkEvent('reasoning', d)) { return; }
    gotToken();
    thinkAdd(String(d.text || ''));
    if (!busy) { setBusy(true); }
    if (phase !== 'thinking') { sub('thinking'); }
  });
  on('speed', function (d) {
    if (wkEvent('speed', d)) { return; }
    if (run) { run.calls++; if (d.gen_n && d.gen_ms) { run.n += d.gen_n; run.ms += d.gen_ms; } }
    dropWait(); dropLive(); thinkEnd(); call = null;
    if (cur) {
      if (dirty) { paint(); }
      attachSpeed(cur, d);
    } else { pendingSpeed = d; }
  });
  on('prompt_progress', function (d) {
    if (agentOf(d)) { return; }
    if (!call) { newCall(); }
    call.pp = d;
    if (!busy) { setBusy(true); }
    showWait(true);
    if (d.total) {
      var f = Math.min(1, Math.max(0, d.processed - d.cache) / Math.max(1, d.total - d.cache));
      sub('processing prompt ' + Math.round(f * 100) + '%');
    }
    tick();
  });
  on('usage', function (d) { if (!agentOf(d)) { showCtx(d.ctx, d.num_ctx); renderSub(); } });
  on('plan', function (d) { if (!d.worker && !agentOf(d)) { showPlan(d.items); } });
  on('diff', function (d) { if (!agentOf(d)) { showDiff(d.path, d.diff); } });
  on('tool_output', function (d) {
    if (wkEvent('tool_output', d)) { return; }
    // the agent stamp already routed a worker's chunk into its own rows; here the
    // main agent's chunk goes to the open row that carries this tool's name
    var te = findOpenTool(d.name, col.querySelectorAll(':scope > details.tool'));
    if (te) { toolOut(te, String(d.text || '')); }
  });
  on('tool_start', function (d) {
    var ag = agentOf(d);
    if (ag) { wkEvent('tool_start', d); return; }
    closeCur(); dropWait(); dropDrafts();
    runTools++;
    lastTool = addTool(d.name, d.args, null, d.id);
    if (d.id != null && d.id !== '') { lastTool._cid = String(d.id); }
    if ((d.name === 'run_command' || d.name === 'task') && d.id) { bgButton(lastTool, d.id); }
    if (pendingSpeed) { attachSpeed(lastTool, pendingSpeed); pendingSpeed = null; }
    if (!busy) { setBusy(true); }
    sub('running ' + d.name);
  });
  on('job', function (d) {
    if (!d.job || d.job.id == null) { return; }
    var prev = jobs[d.job.id];
    jobs[d.job.id] = d.job;
    if (!prev && d.job.status === 'running') { $('#jobs').open = true; }   // a new terminal: show it
    jobsRender();
  });
  on('job_output', function (d) { jobOutput(d); });
  on('tool_draft', function (d) {
    if (wkEvent('tool_draft', d)) { return; }
    toolDraft(d);
  });
  on('tool_end', function (d) {
    if (wkEvent('tool_end', d)) { return; }
    var te = toolEls[d.id];
    if (!te) {   // a row rebuilt from history has no call id: match the open one by name
      te = Array.prototype.filter.call(col.querySelectorAll(':scope > details.tool.run'),
        function (x) { return x._name === d.name; })[0];
    }
    toolDone(te, !!d.ok, d.result);
    runTools = Math.max(0, runTools - 1);
    if (!runTools && busy) { call = null; sub('thinking'); showWait(); }
  });
  on('media', function (d) {
    if (wkEvent('media', d)) { return; }
    mediaShot(d, toolEls);
  });
  on('info', function (d) {
    var t = String(d.text || '');
    if (wkEvent('info', d) || /^run: /.test(t)) { return; }
    info(t);
  });
  me.addEventListener('error', function (e) {
    // also fires on connection drops: those carry no data (onerror handles them)
    if (me !== es || !e || typeof e.data !== 'string' || !e.data) { return; }
    if (e.lastEventId) { lastId = e.lastEventId; }
    var d = {}; try { d = JSON.parse(e.data); } catch (x) { }
    if (agentOf(d)) { return; }
    info(d.text || 'server error', 'err');
    refreshState();
  });
  on('approval_req', showApproval);
  on('approval_closed', function (d) { closeCard('a' + d.id, d.reason === 'answered' ? 'answered (' + (d.decision || '') + ')' : d.reason); });
  on('ask_req', showAsk);
  on('ask_closed', function (d) { closeCard('q' + d.id, d.reason === 'answered' ? 'answered' : d.reason); });
  on('agent_final', function (d) { wkEvent('agent_final', d); });
  on('agents', function (d) { wkTree(d.agents); });
  // one task-tool fan-out: progress goes to the worker strip head (batchHead)
  on('batch', function (d) { batchApply(d); });
  // MCP servers changed on the PC: repaint the settings section if it is open
  on('mcp', function (d) { mcpLive(d.servers); });
  on('done', function (d) {
    if (agentOf(d)) { return; }
    finish(d); call = null;
    if (!d.turn) { runSummary(d); run = null; setBusy(false); sub(); }
    refreshState();
  });
  on('agents_reset', function () { loadHistory(); });
  on('restarting', function () { info('server restarting…'); });
  // another device switched this phone server's folder: follow it
  on('folder', function (d) { resetView('switching to ' + d.root + '…'); setTimeout(function () { waitFor(d.root, 0); }, 600); });
  on('queue_return', function (d) {
    // the run was stopped before the queued message ran: put it back in the
    // box so nothing typed is lost (the server dropped its copy)
    if (d.text && !inp.value) { inp.value = d.text; grow(); }
    info('queued message came back after Stop');
  });
}

function mediaImgs(list) {
  return list.map(function (m) { return { name: m.name, data_url: 'data:' + (m.mime || 'image/jpeg') + ';base64,' + m.data }; });
}
function send() {
  var text = inp.value.trim();
  if (!text && !media.length) { return; }
  var body = { text: text, session: chat };
  body.swarm = swarmOn;    // per-chat persistent choice; the server stores it
  var sent = media;
  if (sent.length) { body.media = sent; }
  $('#send').disabled = true;
  // bubble + own-sent mark BEFORE the request: the server broadcasts user_msg
  // as the run starts, which can beat the POST's answer to this page
  var imgs = mediaImgs(sent);
  var bubble = null, own = null;
  if (text || imgs.length) {
    closeCur();
    bubble = addMsg('user', text, imgs);
    own = ownAdd(text, bubble);
  }
  media = []; chips();   // a photo added from here on belongs to the next message
  inp.value = ''; grow();
  stick = true; toEnd();
  function failed(msg) {
    media = sent.concat(media); chips();
    if (own) { ownDrop(own); }
    if (bubble) { bubble.remove(); }
    if (!inp.value) { inp.value = text; grow(); }   // nothing typed is lost
    info(msg, 'err');
  }
  api('POST', '/api/run', body).then(function (j) {
    // the chat was busy after all and its inbox is text-only: steer, which
    // carries the image
    if (j._status === 409 && j.error === 'busy' && sent.length && text.charAt(0) !== '/') { return api('POST', '/api/steer', body); }
    return j;
  }).then(function (j) {
    $('#send').disabled = false;
    if (j._status >= 300 || j.ok === false) { failed(j.error || ('send failed (' + j._status + ')')); return; }
    if (j.inbox) {
      info('busy: your message goes in when the current step ends');
      // mark the bubble as queued until the run picks it up (dimmed)
      if (bubble) { bubble.classList.add('queued'); }
    }
    if (!j.slash) { setBusy(true); }
    // the run took the message right away (not queued): un-dim the bubble
    if (bubble && !j.inbox) { bubble.classList.remove('queued'); }
  }).catch(function (e) { $('#send').disabled = false; if (e.message !== 'locked') { failed('send failed: ' + e.message); } });
}
// a steer mid-run: the server splices it into the run's next model call
function steer() {
  var text = inp.value.trim();
  if (!text && !media.length) { return; }
  var body = { text: text, session: chat }, sent = media;
  body.swarm = swarmOn;    // per-chat persistent choice; the server stores it
  if (sent.length) { body.media = sent; }
  $('#send').disabled = true;
  closeCur();
  var bubble = addMsg('user', text, mediaImgs(sent));
  var own = ownAdd(text, bubble);
  media = []; chips();
  inp.value = ''; grow();
  stick = true; toEnd();
  function failed(msg) {
    ownDrop(own);
    if (bubble) { bubble.remove(); }
    media = sent.concat(media); chips();
    if (!inp.value) { inp.value = text; grow(); }
    info(msg, 'err');
  }
  api('POST', '/api/steer', body).then(function (j) {
    $('#send').disabled = false;
    if (j._status >= 300 || j.ok === false) { failed(j.error || ('steer failed (' + j._status + ')')); }
  }).catch(function (e) { $('#send').disabled = false; if (e.message !== 'locked') { failed('steer failed: ' + e.message); } });
}
function submit() {
  if (reading) { sendNext = true; return; }   // goes out once the photo is read
  if (busy) { steer(); } else { send(); }
}
// one round button: Send when idle; while a run goes: a steer when there is
// text or an image (the run's next model call), Stop when there is neither
$('#send').onclick = function () {
  if (busy && !inp.value.trim() && !media.length && !reading) { api('POST', '/api/stop', { session: chat }); return; }
  submit();
};
inp.addEventListener('keydown', function (e) {
  // Enter sends on a hardware keyboard; on a phone the button does
  if (e.key === 'Enter' && !e.shiftKey && !('ontouchstart' in window)) {
    e.preventDefault();
    submit();
  }
});
// greyed send with nothing to send (llama-server style); Stop never greys out
function emptyState() {
  var s = $('#send'), has = !!(inp.value.trim() || media.length || reading);
  s.classList.toggle('empty', !busy && !has);
  // during a run the icon says what a tap does: steer with content, else Stop
  if (busy) { s.innerHTML = has ? ICON_SEND : ICON_STOP; s.setAttribute('aria-label', has ? 'send' : 'stop'); }
  s.classList.toggle('steer', !!busy && has);
}
function grow() {
  inp.style.height = 'auto'; inp.style.height = Math.min(inp.scrollHeight, window.innerHeight * 0.4) + 'px';
  emptyState();
}
inp.addEventListener('input', grow);

$('#att').onclick = function () { $('#file').click(); };
function renderSwarm() { $('#swarm').classList.toggle('on', !!swarmOn); }
$('#swarm').onclick = function () {
  swarmOn = !swarmOn; swarmDirty = true; renderSwarm();
  info(swarmOn ? 'swarm mode on — the agent fans out to parallel workers by default'
               : 'swarm mode off — the agent works solo unless asked');
  // Persist on the server NOW, per chat. Without this the choice only rode
  // the next send, so switching chats before sending re-read the stale
  // server truth and unchecked the button.
  api('POST', '/api/swarm', { session: chat, swarm: swarmOn }).then(function (j) {
    if (j._status !== 200) { swarmDirty = false; refreshState(); info('could not save the swarm choice', 'err'); }
  });
};
function addFile(f) {
  var rd = new FileReader();
  rd.onload = function () {
    var s = String(rd.result || ''), k = s.indexOf(',');
    media.push({ name: f.name || 'photo.jpg', mime: f.type || 'image/jpeg', data: s.slice(k + 1) });
  };
  rd.onerror = function () { sendNext = false; info('could not read ' + (f.name || 'the photo'), 'err'); };
  rd.onloadend = function () {
    reading = Math.max(0, reading - 1); chips();
    if (!reading && sendNext) { sendNext = false; submit(); }
  };
  reading++; emptyState();
  rd.readAsDataURL(f);
}
$('#file').onchange = function () {
  Array.prototype.forEach.call(this.files || [], addFile);
  this.value = '';
};

// ---- dictate: mic button -> /api/transcribe, Web Speech API as fallback ----
var ICON_MIC = $('#mic').innerHTML;
var mrec = null, mstream = null, mblobs = [], mto = null, mbusy = false, mws = null, mpending = false;
// live dictation: the take is cut into MSEG_MS slices on the same stream; each
// finished slice is transcribed while you keep talking (in order, at the caret)
var MSEG_MS = 4000, msegT = null, mfinishing = false, mchain = Promise.resolve(), mgot = false, mfail = false;
// what this take has heard so far: sent back as context so the next slice
// continues the sentence (no seam periods, no repeated words), and used to
// clean those artifacts when the backend still produces them.
var mtakeTxt = '';
function mcleanSeg(txt) {
  txt = String(txt || '').replace(/^\s+/, '');
  if (!txt) { return ''; }
  var prev = mtakeTxt;
  // a slice may not start a sentence unless the take ended one
  while (prev && !/[.!?]$/.test(prev) && /^[.,;:!?]+\s/.test(txt)) { txt = txt.replace(/^[.,;:!?]+\s*/, ''); }
  // whisper often repeats the prompt's last word at the seam: drop it
  var pm = prev.match(/([\w'-]+)[\s.,;:!?]*$/), tm = txt.match(/^([\w'-]+)\s/i);
  if (pm && tm && pm[1].toLowerCase() === tm[1].toLowerCase() && txt.length > tm[1].length) { txt = txt.slice(tm[1].length).replace(/^\s+/, ''); }
  return txt;
}
// dictation settings live in the settings sheet; the mic reads these two
// detached values (kept in localStorage, same keys as the extension).
var MLANG_KEY = 'godgpt.mic.lang', MENG_KEY = 'godgpt.mic.engine', mtakeLang = '';
function mstore(k, v) { try { localStorage.setItem(k, v); } catch (e) {} }
var mlangSel = { value: '' }, mengSel = { value: '' };
try { mlangSel.value = localStorage.getItem(MLANG_KEY) || ''; } catch (e) {}
try { mengSel.value = localStorage.getItem(MENG_KEY) || ''; } catch (e) {}
function msegLang() { return mlangSel.value || mtakeLang; }
function micErr(msg) { info(msg, 'err'); }
// live waveform: AnalyserNode -> #micwave, running only while recording
var mactx = null, manalyser = null, mraf = 0;
function meterStart(st) {
  meterStop();
  try {
    var AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) { return; }
    mactx = new AC(); manalyser = mactx.createAnalyser(); manalyser.fftSize = 512;
    mactx.createMediaStreamSource(st).connect(manalyser);
    var buf = new Uint8Array(manalyser.fftSize), cv = $('#micwave'), g = cv.getContext('2d');
    cv.classList.add('on');
    var tick = function () {
      if (!manalyser) { return; }
      mraf = requestAnimationFrame(tick);
      manalyser.getByteTimeDomainData(buf);
      var w = cv.width, h = cv.height, step = Math.max(1, Math.floor(buf.length / w));
      g.clearRect(0, 0, w, h); g.strokeStyle = '#dc2626'; g.lineWidth = 1.6; g.beginPath();
      for (var x = 0; x < w; x++) {
        var y = h / 2 + ((buf[x * step] - 128) / 128) * (h / 2 - 2);
        if (x) { g.lineTo(x, y); } else { g.moveTo(x, y); }
      }
      g.stroke();
    };
    tick();
  } catch (e) { /* meter optional: the pulsing button still says recording */ }
}
function meterStop() {
  if (mraf) { cancelAnimationFrame(mraf); mraf = 0; }
  if (mactx) { try { mactx.close(); } catch (e) {} mactx = null; }
  manalyser = null;
  $('#micwave').classList.remove('on');
}
// Chrome refuses the mic on any page that is not a secure context (plain
// http://<lan-ip>) and reports that as a permission denial even when the site
// setting says allowed — say so instead of blaming the user's permission.
function micPermMsg() {
  if (window.isSecureContext === false) {
    return 'microphone blocked: this page is http://' + location.host + ', not https, '
      + 'so Chrome refuses the mic even though the permission says allowed — open the '
      + 'page over https: start the server with --phone-https (self-signed cert) '
      + 'and open the https link it prints';
  }
  return 'microphone permission denied (tap the mic icon in Chrome\u2019s address bar '
    + 'and set it to allow for this site)';
}
function micDone() {
  if (mto) { clearTimeout(mto); mto = null; }
  if (msegT) { clearTimeout(msegT); msegT = null; }
  if (mstream) { mstream.getTracks().forEach(function (t) { t.stop(); }); mstream = null; }
  meterStop();
  mrec = null; mblobs = []; mbusy = false; mfinishing = false;
  var b = $('#mic');
  b.classList.remove('rec'); b.disabled = false; b.title = 'dictate'; b.innerHTML = ICON_MIC;
}
// drop the transcript at the caret without clobbering what is already typed.
// Slices arrive one per segment: glue a space between them (never before
// punctuation) so “…on” + “…the device” cannot fuse into “onthe device”.
function micInsert(text) {
  if (!text) { return; }
  var a = inp.selectionStart, z = inp.selectionEnd;
  if (a == null) { a = z = inp.value.length; }
  var pre = inp.value.slice(0, a);
  if (pre && !/[\s(\[]$/.test(pre) && !/^[,.;:!?)\]]/.test(text)) { text = ' ' + text; }
  inp.setRangeText(String(text), a, z, 'end');
  inp.focus();
  inp.dispatchEvent(new Event('input', { bubbles: true }));
}
function micStop() {
  mfinishing = true;
  if (msegT) { clearTimeout(msegT); msegT = null; }
  if (mrec && mrec.state !== 'inactive') { mrec.stop(); } else { micDone(); }
}
// one slice's audio -> base64 -> /api/transcribe; results are chained so the
// transcript lands in the order it was spoken. Silence slices return nothing.
function uploadSeg(blob) {
  if (!blob || blob.size < 500) { return; }   // a click-blip: nothing to read
  mchain = mchain.then(function () {
    if (mfail) { return; }
    return new Promise(function (done) {
      var rd = new FileReader();
      rd.onerror = function () { done(); };
      rd.onload = function () {
        var sd = String(rd.result || ''), k = sd.indexOf(',');
        var req = { audio: sd.slice(k + 1), name: 'voice.webm', mime: 'audio/webm' };
          if (msegLang()) { req.language = msegLang(); }
          if (mengSel.value) { req.backend = mengSel.value; }
          if (mtakeTxt) { req.context = mtakeTxt.slice(-200); }
          api('POST', '/api/transcribe', req).then(function (j) {
          if (j.ok && j.text) { mgot = true; if (!mlangSel.value && !mtakeLang && j.lang && j.lang_prob >= 0.6 && (j.lang === 'en' || j.lang === 'it')) { mtakeLang = j.lang; } var seg = mcleanSeg(j.text); if (seg) { mtakeTxt += (mtakeTxt && !/[\s(\[]$/.test(mtakeTxt) && !/^[,.;:!?)\]]/.test(seg) ? ' ' : '') + seg; micInsert(seg); } return; }
          if (j.ok) { return; }   // a silent slice (a pause): keep listening
          if (j.fallback === 'webspeech') { mfail = true; micStop(); wsStart('server dictation unavailable, trying the browser'); return; }
          mfail = true; micErr(j.error || ('dictation failed (' + j._status + ')')); micStop();
        }).catch(function (e) { mfail = true; micErr('dictation failed: ' + e.message); micStop(); }).then(done, done);
      };
      rd.readAsDataURL(blob);
    });
  });
}
// one MediaRecorder slice per MSEG_MS over the same stream: fresh recorder
// per slice (per-recorder stop semantics differ across engines); the old
// recorder's final blob uses its OWN array so it cannot leak into the next.
function startSeg(mime) {
  var mr = mime ? new MediaRecorder(mstream, { mimeType: mime }) : new MediaRecorder(mstream);
  var my = [];
  mrec = mr;
  mr.ondataavailable = function (e) { if (e.data && e.data.size) { my.push(e.data); } };
  mr.onstop = function () {
    var blob = new Blob(my, { type: mime || 'audio/webm' });
    if (mrec === mr) { mrec = null; }   // never clobber a newer slice
    uploadSeg(blob);
    if (mfinishing) {                   // user stopped: this was the last slice
      mchain.then(function () {
        if (!mgot && !mfail) { micErr('no speech heard'); }
      });
      micDone();
    }
  };
  mr.start();
  if (!mfinishing) {
    msegT = setTimeout(function () {
      if (mrec && !mfinishing) { try { mrec.stop(); } catch (e) {} }
      if (mstream && !mfinishing) { startSeg(mime); }
    }, MSEG_MS);
  }
}
// browser speech recognition: interim text streams into the box, final lands on end
function wsStart(note) {
  if (note) { info(note); }
  var SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) { micErr('no dictation available in this browser'); return; }
  try {
    var r = new SR();
    var lg = msegLang() || String(navigator.language || '');
    r.lang = /^(it|en)-/i.test(lg) ? lg : (/^it/i.test(lg) ? 'it-IT' : 'en-US');
    r.interimResults = true;
    r.continuous = false;
    var a = inp.selectionStart, z = inp.selectionEnd;
    if (a == null) { a = z = inp.value.length; }
    var head = inp.value.slice(0, a), tail = inp.value.slice(z), fin = '';
    r.onresult = function (e) {
      var itm = '';
      for (var i = e.resultIndex; i < e.results.length; i++) {
        var tr = e.results[i][0].transcript;
        if (e.results[i].isFinal) { fin += tr; } else { itm += tr; }
      }
      inp.value = head + fin + itm + tail;
      grow();
    };
    r.onend = function () {
      mws = null;
      if (fin) {
        inp.value = head + fin + tail;
        inp.focus();
        inp.dispatchEvent(new Event('input', { bubbles: true }));
      }
    };
    r.onerror = function (e) {
      mws = null;
      var m = e && e.error ? e.error : 'speech recognition failed';
      if (m === 'aborted' || m === 'no-speech') { return; }
      if (m === 'not-allowed' || m === 'service-not-allowed') { m = micPermMsg(); }
      micErr('dictation: ' + m);
    };
    mws = r;
    r.start();
  } catch (e) { micErr('speech recognition failed: ' + ((e && e.message) || e)); }
}
function micStart() {
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof MediaRecorder === 'undefined') {
    wsStart('no microphone capture here, trying the browser');
    return;
  }
  mpending = true;
  var b0 = $('#mic'); b0.classList.add('wait');   // dim = waiting for the prompt, still tappable to cancel
  navigator.mediaDevices.getUserMedia({ audio: true }).then(function (st) {
    b0.classList.remove('wait');
    if (mpending === 'cancel') {   // user tapped again while the prompt was open
      mpending = false;
      st.getTracks().forEach(function (t) { t.stop(); });
      return;
    }
    mpending = false;
    mstream = st;
    var mime = '';
    var cand = ['audio/webm;codecs=opus', 'audio/webm', ''];
    for (var i = 0; i < cand.length && !mime; i++) {
      if (!cand[i] || (MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(cand[i]))) { mime = cand[i]; }
    }
    mgot = false; mfail = false; mfinishing = false; mtakeLang = ''; mtakeTxt = ''; mchain = Promise.resolve();
    startSeg(mime);
    meterStart(st);
    var b = $('#mic');
    b.classList.add('rec'); b.title = 'stop and transcribe';
    mto = setTimeout(micStop, 5 * 60 * 1000);   // hard cap: stop after 5 minutes
  }).catch(function (e) {
    b0.classList.remove('wait');
    mpending = false;
    mstream = null;
    var nm = (e && e.name) || '';
    if (nm === 'NotAllowedError' || nm === 'SecurityError') { micErr(micPermMsg()); return; }
    wsStart('microphone unavailable, trying the browser');
  });
}
$('#mic').onclick = function () {
  if (mbusy) { return; }
  if (mpending) { mpending = 'cancel'; return; }   // tap again while starting = cancel
  if (this.disabled) { return; }
  if (mws) { try { mws.stop(); } catch (e) {} return; }
  if (mrec) { micStop(); return; }
  micStart();
};
// pasting a screenshot attaches it (text pastes stay the browser's own)
inp.addEventListener('paste', function (e) {
  var it = (e.clipboardData && e.clipboardData.items) || [], got = false;
  for (var i = 0; i < it.length; i++) {
    if (it[i].kind === 'file' && /^image\//.test(it[i].type)) {
      var f = it[i].getAsFile();
      if (f) { addFile(f); got = true; }
    }
  }
  if (got) { e.preventDefault(); }
});
function chips() {
  var c = $('#chips'); c.innerHTML = ''; emptyState();
  media.forEach(function (m, i) {
    var s = el('span', '', '🖼 ' + short(m.name, 24) + ' ✕');
    s.onclick = function () { media.splice(i, 1); chips(); };
    c.appendChild(s);
  });
}

// ---- drawer: chats, new conversation, past conversations -------------------
function drawer(open) { $('#drawer').classList.toggle('open', open); }
$('#scrim').onclick = function () { drawer(false); };
// shimmering placeholder rows while the drawer's lists load (title + subtitle bars,
// same shape as a real row so the panel does not jump when the data arrives)
function skel(parent, n) {
  var box = el('div', 'skelbox');
  for (var i = 0; i < n; i++) {
    var s = el('div', 'skel');
    s.appendChild(el('u'));
    s.appendChild(el('u'));
    s.style.animationDelay = (i * 0.12) + 's';
    box.appendChild(s);
  }
  parent.appendChild(box);
  return box;
}
// on a fast server the answers land in milliseconds and the shimmer is a
// flash; keep every list on screen for at least `ms` before swapping in the
// real rows, so the loading state is actually perceivable
function settled(pr, ms, t0) {
  t0 = t0 || Date.now();
  return pr.then(function (j) {
    var wait = ms - (Date.now() - t0);
    if (wait > 0) {
      return new Promise(function (r) { setTimeout(function () { r(j); }, wait); });
    }
    return j;
  });
}
// a section header with a spinner while its list is still loading.
// done(box): call when the list resolves — removes the shimmer rows and the
// spinner together, so the header never keeps spinning after the data lands.
function head(p, text, done) {
  var h = el('h3');
  var s = el('span', 'h3load', text);
  h.appendChild(s);
  p.appendChild(h);
  return function () { s.classList.remove('h3load'); if (done) { done(); } };
}
// a drawer row with a small x on the right (close a chat, delete a conversation)
function itemX(parent, title, small, cls, go, label, del) {
  var row = el('div', 'irow'); parent.appendChild(row);
  var b = item(row, title, small, cls, go);
  var x = el('button', 'del', '\u2715'); x.type = 'button';
  x.setAttribute('aria-label', label); x.title = label;
  x.onclick = function (e) { e.stopPropagation(); del(row); };
  row.appendChild(x);
  return b;
}
function item(parent, title, small, cls, go) {
  var b = el('button', 'item ' + (cls || ''), title);
  if (small) { b.appendChild(el('small', '', small)); }
  b.onclick = go;
  parent.appendChild(b);
  return b;
}
$('#menu').onclick = function () {
  var t0 = Date.now();   // the shimmer shows for at least ~700ms from here
  var p = $('#panel'); p.innerHTML = '';
  item(p, '✚  New chat', 'a separate chat next to this one', 'act', function () {
    api('POST', '/api/chat/new', {}).then(function (j) {
      if (j.ok && j.id) { switchChat(j.id); } else { drawer(false); info(j.error || 'could not open a new chat', 'err'); }
    });
  });
  var nb = item(p, '↺  New conversation here', 'the current one is archived, not deleted', 'act', function () {
    if (nb.dataset.armed !== '1') { nb.dataset.armed = '1'; nb.firstChild.textContent = '↺  Tap again to archive and start fresh'; return; }
    drawer(false);
    api('POST', '/api/session/new', { session: chat }).then(function (j) {
      if (!j.ok) { info(j.error || 'could not start a new conversation', 'err'); return; }
      lastFinal = null; loadHistory();
    });
  });
  item(p, '⚙  Settings', 'model, server, safety · for this folder', 'act', function () {
    drawer(false); openSettings();
  });
  var fhead = head(p, 'Open folders');   // header first, so its rows sit under it
  var flist = el('div'); p.appendChild(flist);
  // folders GodGPT ran in before (or the config list): history, NOT open
  // windows — their own section, so they are never mistaken for open ones
  var rlist = el('div'); p.appendChild(rlist);
  var fsk = skel(flist, 3);   // shimmer until the folders answer
  settled(api('GET', '/api/folders'), 700, t0).then(function (j) {
    fhead(); fsk.remove();
    if (j._status >= 400 || j.ok === false) { flist.appendChild(el('div', 'info', 'could not load folders' + (j.error ? ': ' + j.error : ''))); return; }
    var rows = j.folders || [];
    var isOpen = function (f) { return f.source === 'home' || f.source === 'running'; };
    var open = rows.filter(isOpen), past = rows.filter(function (f) { return !isOpen(f); });
    var paint = function (list, f, i) {
      var note = f.source === 'home' ? 'hosts the phone page' + (f.current ? '' : ' · tap to come back')
        : f.source === 'running' ? 'open now · live, shared with VS Code'
        : (f.source === 'config' ? 'from your folders list' : 'used before') + ' · not open · tap to start GodGPT there';
      var b = item(list, (f.current ? '● ' : '') + f.name, note + ' · ' + f.path, f.current ? 'on' : '', function () {
        if (f.current) { drawer(false); return; }
        switchFolder(f);
      });
      b.style.animationDelay = Math.min(i, 8) * 0.05 + 's';   // cascade in, not a block pop
    };
    if (!open.length) { flist.appendChild(el('div', 'info', 'none open')); }
    open.forEach(function (f, i) { paint(flist, f, i); });
    if (past.length) {
      rlist.appendChild(el('h3', '', 'Recent folders'));
      past.forEach(function (f, i) { paint(rlist, f, open.length + i); });
    }
  }).catch(function () { fhead(); fsk.remove(); flist.appendChild(el('div', 'info', 'could not load folders')); });
  if (chatRows.length > 1) {
    p.appendChild(el('h3', '', 'Open chats'));
    chatRows.forEach(function (c, i) {
      var t = (c.busy ? '\u25CF ' : '') + short(c.title || c.id, 40), go = function () { switchChat(c.id); };
      var d = Math.min(i, 8) * 0.05 + 's';
      if (c.id === 'main') { item(p, t, c.messages + ' messages', c.id === chat ? 'on' : '', go).style.animationDelay = d; return; }
      var xr = itemX(p, t, c.messages + ' messages', c.id === chat ? 'on' : '', go, 'close this chat', function (row) {
        if (!confirm('Close the chat "' + short(c.title || c.id, 40) + '"?\nIts conversation moves to Past conversations.')) { return; }
        api('POST', '/api/chat/close', { id: c.id }).then(function (r) {
          if (!r.ok) { alert(r.error || 'could not close it'); return; }
          row.remove();
          if (c.id === chat) { switchChat('main'); } else { refreshState(); }
        });
      });
      xr.style.animationDelay = d;
    });
  }
  var shead = head(p, 'Past conversations');   // header first, so its rows sit under it
  var list = el('div'); p.appendChild(list);
  var ssk = skel(list, Math.min(4, Math.max(2, (chatRows.length || 1))));   // shimmer until the archive lists
  var lo = el('div'); p.appendChild(lo);
  item(lo, '⎋  Sign out', 'this phone needs the user and password again', '', function () {
    api('POST', '/api/logout', {}).then(function () { location.reload(); });
  }).style.marginTop = '18px';
  drawer(true);
  settled(api('GET', q('/api/sessions')), 700, t0).then(function (j) {
    shead(); ssk.remove();
    if (j._status >= 400 || j.ok === false) { list.appendChild(el('div', 'info', 'could not load conversations' + (j.error ? ': ' + j.error : ''))); return; }
    var rows = (j.sessions || []).filter(function (s) { return !s.current; });
    if (!rows.length) { list.appendChild(el('div', 'info', 'none yet')); return; }
    rows.forEach(function (s, i) {
      itemX(list, short(s.title, 60), new Date(s.mtime * 1000).toLocaleString() + ' · ' + s.messages + ' messages', '', function () {
        drawer(false);
        api('POST', '/api/session/open', { name: s.name, session: chat }).then(function (r) {
          if (!r.ok) { info(r.error || 'could not open it', 'err'); return; }
          lastFinal = null; loadHistory();
        });
      }, 'delete this conversation', function (row) {
        if (!confirm('Delete "' + short(s.title, 60) + '"?\nIt moves to .godgpt/deleted on the PC.')) { return; }
        api('POST', '/api/session/delete', { name: s.name, session: chat }).then(function (r) {
          if (!r.ok) { alert(/no such path/.test(r.error || '') ? 'this GodGPT runs older code: restart it to delete from the phone' : (r.error || 'could not delete it')); return; }
          row.remove();
          if (!list.querySelector('.irow')) { list.appendChild(el('div', 'info', 'none yet')); }
        });
      });
      list.lastChild.style.animationDelay = Math.min(i, 8) * 0.05 + 's';   // cascade in
    });
  }).catch(function () { shead(); ssk.remove(); list.appendChild(el('div', 'info', 'could not load conversations')); });
};

// ---- folder switch -----------------------------------------------------------
function samePath(a, b) {
  var n = function (x) { return String(x || '').replace(/[\\/]+$/, '').replace(/\\/g, '/').toLowerCase(); };
  return n(a) === n(b);
}
function resetView(msg) {
  if (es) { es.close(); es = null; }
  chat = 'main'; localStorage.setItem('godgpt.chat', 'main');
  col.innerHTML = ''; cur = null; curRaw = ''; lastFinal = null; run = null; pendingSpeed = null;
  waitEl = null; liveEl = null; think = null;
  workers = {}; wkById = {}; wsUser = false; wsAuto = null; stripSoon();
  setBusy(false); showPlan([]); showCtx(0, 0);
  info(msg);
}
// the server restarts in the new folder: poll until it answers from there
function waitFor(root, tries) {
  api('GET', '/api/state?session=main').then(function (s) {
    if (s && s.root && samePath(s.root, root)) { boot(); return; }
    throw new Error('not yet');
  }).catch(function () {
    if (tries > 90) { info('GodGPT did not start in that folder: see ~/.godgpt/phone-servers.log on the PC', 'err'); return; }
    setTimeout(function () { waitFor(root, tries + 1); }, 700);
  });
}
function switchFolder(f) {
  drawer(false);
  api('POST', '/api/folder', { path: f.path }).then(function (j) {
    if (!j.ok) { info(j.error || 'could not switch', 'err'); return; }
    resetView('switching to ' + f.name + '…');
    if (j.mode === 'restart' || j.mode === 'starting') { setTimeout(function () { waitFor(j.root, 0); }, 600); }
    else { boot(); }
  });
}

// ---- settings: the same /api/config the VS Code Settings tab uses ------------
var PROVIDERS = ['openai', 'ollama', 'claude-cli', 'free'];   // free: the server's router across free hosted presets
function fld(parent, label, input, hint) {
  var l = el('label', 'fld'); l.appendChild(el('span', '', label)); l.appendChild(input);
  if (hint) { l.appendChild(el('small', '', hint)); }
  parent.appendChild(l); return input;
}
function mkInput(type, val, attrs) {
  var i = document.createElement('input'); i.type = type; i.value = val == null ? '' : String(val);
  Object.keys(attrs || {}).forEach(function (k) { i.setAttribute(k, attrs[k]); });
  return i;
}
function sel(opts, val) {
  var s = document.createElement('select');
  opts.forEach(function (o) {
    var op = document.createElement('option'); op.value = o[0]; op.textContent = o[1]; s.appendChild(op);
  });
  s.value = val; return s;
}
function sw(parent, label, on) {
  var l = el('label', 'sw'); var i = mkInput('checkbox'); i.checked = !!on;
  l.appendChild(i); l.appendChild(document.createTextNode(label)); parent.appendChild(l); return i;
}
// ---- MCP servers: GET /api/mcp, POST /api/mcp/restart {name}, SSE 'mcp'.
// One row per server: dot, name, tool count, last error, collapsible stderr
// tail, Restart. Repainted when the sheet opens and on every 'mcp' event.
var mcpServers = null;
function mcpDot(s) {
  // the webview's rule (settings.js): a disabled server reads idle/grey, not an
  // error; an error outranks 'running'; anything else is idle. The failure
  // count is text on the row, never a dot colour.
  if (s.enabled === false) { return 'off'; }
  if (s.last_error) { return 'bad'; }
  if (s.running) { return 'on'; }
  return 'off';
}
function drawMcp(zone, list) {
  zone.innerHTML = '';
  var rows = list || [];
  if (!rows.length) { zone.appendChild(el('div', 'info', 'no MCP servers configured')); return; }
  rows.forEach(function (s) {
    if (!s || !s.name) { return; }
    var r = el('div', 'mrow');
    r.appendChild(el('span', 'mdot ' + mcpDot(s)));
    var nm = el('div', 'mn', String(s.name));
    var nt = +s.tools || (s.tool_names || []).length || 0;
    var bits = [nt + (nt === 1 ? ' tool' : ' tools')];
    if (s.enabled === false) { bits.push('disabled'); }
    if (s.running) { bits.push('running' + (s.pid ? ' \u00B7 pid ' + s.pid : '')); }
    if (+s.calls || 0) { bits.push(s.calls + (s.calls === 1 ? ' call' : ' calls')); }
    if (+s.failures || 0) { bits.push(s.failures + ' failed'); }
    if (!s.running && s.enabled !== false && !s.last_error) { bits.push('idle'); }
    nm.appendChild(el('small', '', bits.join(' \u00B7 ')));
    if (s.last_error) { nm.appendChild(el('small', 'e', String(s.last_error))); }
    r.appendChild(nm);
    var rb = el('button', 'btn mb', 'Restart');
    rb.type = 'button';
    rb.onclick = function () {
      rb.disabled = true;
      var was = rb.textContent;
      rb.textContent = '\u2026';
      api('POST', '/api/mcp/restart', { name: s.name }).then(function (j) {
        rb.disabled = false; rb.textContent = was;
        if (j._status >= 400 || j.ok === false) {
          rb.title = j.error || 'could not restart it';
          info('MCP ' + s.name + ': ' + (j.error || 'could not restart it'), 'err');
          return;
        }
        if (Array.isArray(j.servers)) { mcpServers = j.servers; if (zone.parentNode) { drawMcp(zone, j.servers); } }
      }).catch(function (e) {
        rb.disabled = false; rb.textContent = was;
        info('MCP ' + s.name + ': ' + ((e && e.message) || 'could not reach the PC'), 'err');
      });
    };
    r.appendChild(rb);
    var tail = String(s.stderr_tail || '');
    if (tail.trim()) {
      var det = el('details');
      det.appendChild(el('summary', '', 'stderr'));
      det.appendChild(el('pre', '', tail.length > 4000 ? '\u2026' + tail.slice(-4000) : tail));
      r.appendChild(det);
    }
    zone.appendChild(r);
  });
}
function mcpSection(zone) {
  zone.innerHTML = '';
  // cached rows (an SSE 'mcp' landed since the last open) paint at once, then refresh
  if (mcpServers) { drawMcp(zone, mcpServers); }
  else { zone.appendChild(el('div', 'info', 'loading\u2026')); }
  api('GET', '/api/mcp').then(function (j) {
    zone.innerHTML = '';
    if (j._status >= 400 || !Array.isArray(j.servers)) {
      zone.appendChild(el('div', 'info err', j.error ||
        'this GodGPT does not report MCP servers (restart it to get this section)'));
      return;
    }
    mcpServers = j.servers;
    drawMcp(zone, j.servers);
  }).catch(function (e) {
    zone.innerHTML = '';
    zone.appendChild(el('div', 'info err', 'could not read the MCP servers: ' + ((e && e.message) || 'could not reach the PC')));
  });
}
// SSE 'mcp': repaint the open section, and remember the rows for the next open
function mcpLive(list) {
  if (!Array.isArray(list)) { return; }
  mcpServers = list;
  var zone = document.getElementById('mcpzone');
  if (zone) { drawMcp(zone, list); }
}
function openSettings() {
  var sh = $('#sheet'); sh.innerHTML = ''; sh.classList.add('open');
  var top = el('div', 'top'); var x = el('button', 'round', '✕'); x.setAttribute('aria-label', 'close');
  x.onclick = function () { sh.classList.remove('open'); refreshState(); };
  top.appendChild(el('b', '', 'Settings')); top.appendChild(x); sh.appendChild(top);
  var f = el('form'); sh.appendChild(f); f.appendChild(el('div', 'info', 'loading…'));
  f.onsubmit = function (e) { e.preventDefault(); };
  api('GET', '/api/config').then(function (c) {
    if (!c.ok) { f.innerHTML = ''; f.appendChild(el('div', 'info err', c.error || 'could not read the settings')); return; }
    fillSettings(f, c);
  });
}
function fillSettings(f, c) {
  f.innerHTML = '';
  f.appendChild(el('div', 'info', 'folder: ' + (c.root || '?')));
  var w = []; (c.warnings || []).forEach(function (t) { w.push(t); });
  if (c.config_error) { w.push(c.config_error); }
  if (w.length) { f.appendChild(el('div', 'info err', w.join('\n'))); }
  var orig = {};
  var get = {};   // key -> function returning the form value
  function track(key, v, read) { orig[key] = v; get[key] = read; }

  f.appendChild(el('h3', '', 'Dictation'));
  var dlang = fld(f, 'Language', sel([['', 'auto (detect, then stick)'], ['en', 'English'], ['it', 'Italian']], mlangSel.value),
    'pin the spoken language for the mic: auto detects on the first words and keeps it for the take');
  dlang.onchange = function () { mlangSel.value = dlang.value; mstore(MLANG_KEY, dlang.value); };
  var deng = fld(f, 'Engine', sel([['', 'auto (server config)'], ['local', 'this device (private)'], ['groq', 'groq cloud (better)']], mengSel.value),
    'this device: whisper runs on this PC, audio never leaves it. groq: free cloud whisper-large-v3-turbo, noticeably better \u2014 using it sends your voice to Groq');
  deng.onchange = function () { mengSel.value = deng.value; mstore(MENG_KEY, deng.value); };
  f.appendChild(el('h3', '', 'Model'));
  var phold = el('div'); f.appendChild(phold);
  function drawProfiles(c) {   // c: {profiles, profile, profile_modified}; redrawn after creating profiles
    phold.innerHTML = '';
    if ((c.profiles || []).length) {
      var popts = [['', c.profile ? '' : '(this folder\'s own settings)']];
      c.profiles.forEach(function (p) { popts.push([p.name, p.name + (p.model ? ' · ' + p.model.split('/').pop() : '') + (p.builtin ? ' · built-in' : '')]); });   // built-in rows (the free router): no delete offered
      var ps = fld(phold, 'Profile', sel(popts, c.profile || ''),
        c.profile_modified ? 'changed since "' + c.profile + '" was used' : 'picking one sets this folder up from it');
      ps.onchange = function () {
        if (!ps.value) { return; }
        msg('applying "' + ps.value + '"…');
        api('POST', '/api/profiles', { action: 'use', name: ps.value }).then(function (r) {
          if (!r.ok) { msg(r.error || 'could not use it', true); return; }
          fillSettings(f, r); msg('now using "' + ps.value + '"');
        });
      };
    }
  }
  drawProfiles(c);
  // free provider presets (GET /api/providers): drawn once the fields below exist
  var pzone = el('div'); f.appendChild(pzone);
  var prov = fld(f, 'Provider', sel(PROVIDERS.map(function (p) { return [p, p]; }), c.provider));
  track('provider', c.provider, function () { return prov.value; });
  var base = fld(f, 'Server URL', mkInput('url', c.base_url, { autocapitalize: 'off', autocorrect: 'off', spellcheck: 'false' }));
  track('base_url', c.base_url, function () { return base.value.trim(); });
  var mdl = fld(f, 'Model', mkInput('text', c.model, { list: 'mlist', autocapitalize: 'off', autocorrect: 'off', spellcheck: 'false' }),
    'blank = the server\'s default model');
  track('model', c.model, function () { return mdl.value.trim(); });
  var dl = document.createElement('datalist'); dl.id = 'mlist'; f.appendChild(dl);
  var mhint = mdl.parentNode.querySelector('small');
  var preset = null, presetAcct = '', mseq = 0;   // preset: the free-provider preset picked above, if any
  function loadModels() {
    var fr = prov.value === 'free', b = fr ? '' : base.value.trim(), my = ++mseq;   // free: no URL, the server routes
    if (b.indexOf('{account_id}') >= 0) { mhint.textContent = 'fill in the Account ID to list the models'; return; }
    mhint.textContent = 'asking the server for its models…';
    var body = { provider: prov.value, base_url: b };
    if (!fr && key && key.value) { body.api_key = key.value; }
    if (!fr && preset) { body.preset = preset.id; if (presetAcct) { body.account_id = presetAcct; } }
    api('POST', '/api/models', body).then(function (r) {
      if (r._status !== 404 && r._status !== 405) { return r; }   // older server: GET only
      return api('GET', '/api/models?provider=' + encodeURIComponent(prov.value) + '&base_url=' + encodeURIComponent(b));
    }).then(function (r) {
      if (my !== mseq) { return; }
      dl.innerHTML = '';
      if (!r.ok) { mhint.textContent = 'could not list models: ' + (r.error || ('HTTP ' + r._status)); return; }
      var nm = 0, nr = 0;
      (r.models || []).forEach(function (m) {   // plain ids, or {id, ready, reason} rows from the free router
        var id = typeof m === 'string' ? m : (m && m.id); if (!id) { return; }
        var o = document.createElement('option'); o.value = id; nm++;
        if (m && typeof m === 'object' && m.ready === false) { o.label = id + ' · not ready' + (m.reason ? ': ' + m.reason : ''); }
        else if (id !== 'auto') { nr++; }
        dl.appendChild(o);
      });
      if (fr) { mhint.textContent = 'auto switches across ' + nr + (nr === 1 ? ' ready free provider' : ' ready free providers') + (r.reason ? ' · ' + String(r.reason) : ''); return; }
      mhint.textContent = nm + (nm === 1 ? ' model' : ' models') + ' on the server · blank = its default';
    }).catch(function (e) {
      if (my === mseq) { mhint.textContent = 'could not list models: ' + ((e && e.message) || 'could not reach the PC'); }
    });
  }
  loadModels();
  prov.onchange = function () { syncFree(true); loadModels(); }; base.onchange = loadModels;
  var key = fld(f, 'API key', mkInput('password', '', { autocomplete: 'off',
    placeholder: c.has_api_key ? '•••••• set · blank keeps it' : 'not set' }));
  track('api_key', '', function () { return key.value; });
  key.onchange = loadModels;   // a typed key may unlock the model list
  // ---- provider 'free': the server's router across the free hosted presets ----
  // keys only ever go up (free_keys); the server answers with free_keys_set ids, never values
  var freeOk = Array.isArray(c.free_keys_set), pool = [], fstash = null, FREE = '__free__';
  var fzone = el('div'); f.appendChild(fzone);
  fzone.appendChild(el('b', '', 'Free pool'));
  var fbody = el('div'); fzone.appendChild(fbody);
  fbody.appendChild(el('div', freeOk ? 'info' : 'info err', freeOk ? 'loading the free providers…' : 'server too old, restart it'));
  function syncFree(user) {   // user: a hand switch of the provider, so swap the URL/model out and back
    var on = prov.value === 'free';
    base.parentNode.style.display = on ? 'none' : '';
    key.parentNode.style.display = on ? 'none' : '';
    fzone.style.display = on ? '' : 'none';
    if (!user) { return; }
    if (on) { fstash = { b: base.value, m: mdl.value }; base.value = ''; mdl.value = 'auto'; }
    else if (fstash) { if (!base.value) { base.value = fstash.b; } if (mdl.value === 'auto') { mdl.value = fstash.m; } fstash = null; }
  }
  syncFree(false);
  function tagEl(t, bad) {
    var s = el('span', '', t);
    s.style.cssText = 'display:inline-block;margin-left:6px;padding:0 6px;border:1px solid currentColor;border-radius:8px;font-size:12px' + (bad ? ';color:#e5484d' : ';opacity:.8');
    return s;
  }
  function inList(a, id) { return Array.isArray(a) && a.indexOf(id) >= 0; }
  function poolErr(t) { if (freeOk) { fbody.innerHTML = ''; fbody.appendChild(el('div', 'info err', t)); } }
  function drawPool(list) {
    if (!freeOk) { return; }
    fbody.innerHTML = ''; pool.length = 0;
    var byId = {}, ids = [], accts = c.free_accounts || {};
    list.forEach(function (p) { byId[p.id] = p; });
    (Array.isArray(c.free_order) ? c.free_order : []).forEach(function (id) { if (byId[id] && ids.indexOf(id) < 0) { ids.push(id); } });
    list.forEach(function (p) {
      if (ids.indexOf(p.id) < 0 && ('free_ready' in p || 'has_free_key' in p)) { ids.push(p.id); }
    });
    if (!ids.length) { poolErr('the server lists no free providers'); return; }
    fbody.appendChild(el('div', 'info', 'tried in this order; keys go to the PC and are not shown again'));
    ids.forEach(function (id) {
      var p = byId[id], row = { id: id, rm: false }, ready = !!p.free_ready;
      var hasKey = inList(c.free_keys_set, id) || !!p.has_free_key;
      var box = el('div'); box.style.cssText = 'margin-top:10px;padding-top:8px;border-top:1px solid rgba(127,127,127,.3)'; fbody.appendChild(box);
      var head = el('div'); head.appendChild(el('b', '', p.label || id));
      head.appendChild(tagEl(ready ? 'ready' : 'not ready', !ready));
      if (hasKey) { head.appendChild(tagEl('key set')); }
      box.appendChild(head);
      // Per-preset model priority editor: ready presets, servers that know free_models
      var fmCfg = c.free_models;
      if (ready && fmCfg && typeof fmCfg === 'object' && !Array.isArray(fmCfg)) {
        var fmList = {
          move: function (a, i, d) {
            var j = i + d;
            if (i < 0 || i >= a.length || j < 0 || j >= a.length) { return a; }
            var t = a[i]; a[i] = a[j]; a[j] = t;
            return a;
          },
          remove: function (a, i, mid) {
            if (a[i] !== mid) { i = a.indexOf(mid); }
            if (i >= 0) { a.splice(i, 1); }
            return a;
          },
          add: function (a, v) {
            if (v && a.indexOf(v) < 0) { a.push(v); }
            return a;
          }
        };
        var editor = document.createElement('details');
        editor.style.marginTop = '8px';
        var summary = document.createElement('summary');
        summary.style.cursor = 'pointer';
        summary.style.display = 'flex';
        summary.style.alignItems = 'center';
        summary.style.gap = '8px';
        summary.style.listStyle = 'none';
        summary.style.padding = '6px 8px';
        summary.style.borderRadius = '8px';
        summary.style.background = 'var(--pill)';
        summary.style.border = '1px solid var(--line)';
        var sumArrow = document.createElement('span');
        sumArrow.textContent = '▸';
        sumArrow.style.flex = 'none';
        summary.appendChild(sumArrow);
        var sumText = document.createElement('span');
        sumText.style.flex = '1';
        sumText.style.minWidth = '0';
        sumText.style.overflow = 'hidden';
        sumText.style.textOverflow = 'ellipsis';
        sumText.style.whiteSpace = 'nowrap';
        summary.appendChild(sumText);
        var setSummary = function (first) {
          sumText.textContent = (p.label || id) + ' · ' + (first || '(default)') + ' first';
        };
        var fmSet = Array.isArray(fmCfg[id]) ? fmCfg[id] : [];
        setSummary(fmSet[0] || (p.models && p.models[0]));
        editor.appendChild(summary);
        editor.addEventListener('toggle', function () { sumArrow.textContent = editor.open ? '▾' : '▸'; });
        var editorBody = document.createElement('div');
        editorBody.style.padding = '8px';
        editorBody.style.display = 'flex';
        editorBody.style.flexDirection = 'column';
        editorBody.style.gap = '8px';
        editor.appendChild(editorBody);
        box.appendChild(editor);

        // Status line
        var status = document.createElement('div');
        status.className = 'info';
        status.style.fontSize = '12px';
        status.textContent = 'loading…';
        editorBody.appendChild(status);

        // The ordered list container
        var listWrap = document.createElement('div');
        listWrap.style.display = 'flex';
        listWrap.style.flexDirection = 'column';
        listWrap.style.gap = '4px';
        editorBody.appendChild(listWrap);

        // Input + datalist + Add/Reset buttons
        var addRow = document.createElement('div');
        addRow.style.display = 'flex';
        addRow.style.gap = '6px';
        addRow.style.flexWrap = 'wrap';
        var dl = document.createElement('datalist');
        var dlId = 'freemodels_' + id.replace(/[^a-z0-9]/gi, '_');
        dl.id = dlId;
        editorBody.appendChild(dl);
        var inp = document.createElement('input');
        inp.type = 'text';
        inp.setAttribute('list', dlId);
        inp.placeholder = 'model id (e.g. gemini-3.5-flash)';
        inp.style.flex = '1';
        inp.style.minWidth = '140px';
        inp.style.font = 'inherit';
        inp.style.color = 'inherit';
        inp.style.background = 'var(--field)';
        inp.style.border = '1px solid var(--line)';
        inp.style.borderRadius = '10px';
        inp.style.padding = '8px 10px';
        inp.style.boxSizing = 'border-box';
        addRow.appendChild(inp);
        var addBtn = document.createElement('button');
        addBtn.type = 'button';
        addBtn.className = 'btn';
        addBtn.textContent = 'Add';
        addBtn.style.minHeight = '38px';
        addRow.appendChild(addBtn);
        var resetBtn = document.createElement('button');
        resetBtn.type = 'button';
        resetBtn.className = 'btn';
        resetBtn.textContent = 'Reset';
        resetBtn.style.minHeight = '38px';
        addRow.appendChild(resetBtn);
        editorBody.appendChild(addRow);

        // cur: the local, authoritative list (set by loadModels, mutated by the handlers)
        var cur = null, loadSeq = 0, saving = false, pending = null;
        var setStatus = function (t, bad) { status.textContent = t; status.className = bad ? 'info err' : 'info'; };
        var loadModels = function () {
          var my = ++loadSeq;
          setStatus('loading…');
          api('GET', q('/api/free/models?preset=' + encodeURIComponent(id))).then(function (r) {
            if (my !== loadSeq) { return; }
            if (!r.ok) {
              setStatus('error: ' + (r.error || 'HTTP ' + r._status), true);
              dl.innerHTML = '';
              return;
            }
            setStatus(r.error ? 'live model list unavailable: ' + r.error : '', !!r.error);
            dl.innerHTML = '';
            (r.models || []).forEach(function (m) {
              var opt = document.createElement('option');
              opt.value = m;
              dl.appendChild(opt);
            });
            cur = (Array.isArray(r.order) && r.order.length ? r.order : (r.default || [])).slice();
            setSummary(cur[0]);
            renderOrder();
          }).catch(function (e) {
            if (my === loadSeq) { setStatus('error: ' + ((e && e.message) || 'could not reach the PC'), true); }
          });
        };
        var fmBtn = function (txt, title, off, fn) {
          var b = document.createElement('button');
          b.type = 'button';
          b.className = 'btn';
          b.textContent = txt;
          b.title = title;
          b.setAttribute('aria-label', title);
          b.style.minWidth = '38px';
          b.style.minHeight = '38px';
          b.style.padding = '0';
          b.style.fontSize = '16px';
          b.disabled = !!off;
          if (off) { b.style.opacity = '.35'; }
          b.onclick = fn;
          return b;
        };
        var renderOrder = function () {
          listWrap.innerHTML = '';
          if (!cur.length) {
            listWrap.appendChild(document.createTextNode('(using server default)'));
            return;
          }
          cur.forEach(function (modelId, idx) {
            var line = document.createElement('div');
            line.style.display = 'flex';
            line.style.alignItems = 'center';
            line.style.gap = '6px';
            line.style.padding = '6px 8px';
            line.style.background = 'var(--card)';
            line.style.border = '1px solid var(--line)';
            line.style.borderRadius = '8px';
            var name = document.createElement('span');
            name.textContent = modelId + (idx === 0 ? ' • main' : '');
            name.style.flex = '1';
            name.style.minWidth = '0';
            name.style.overflow = 'hidden';
            name.style.textOverflow = 'ellipsis';
            name.style.whiteSpace = 'nowrap';
            line.appendChild(name);
            line.appendChild(fmBtn('▲', 'Move up', idx === 0, function () { edit(function (a) { fmList.move(a, idx, -1); }); }));
            line.appendChild(fmBtn('▼', 'Move down', idx === cur.length - 1, function () { edit(function (a) { fmList.move(a, idx, 1); }); }));
            var del = fmBtn('✕', 'Remove', false, function () { edit(function (a) { fmList.remove(a, idx, modelId); }); });
            del.className = 'btn bad';
            line.appendChild(del);
            listWrap.appendChild(line);
          });
        };
        // One save in flight; the latest list queued while it runs is posted when it resolves.
        var saveOrder = function (order) {
          if (saving) { pending = order; setStatus('saving…'); return; }
          saving = true;
          setStatus('saving…');
          var fm = {};
          fm[id] = order;
          var next = function () {
            saving = false;
            if (!pending) { return false; }
            var nx = pending; pending = null;
            saveOrder(nx);
            return true;
          };
          api('POST', '/api/config', { free_models: fm }).then(function (r) {
            if (next()) { return; }
            if (!r.ok) { setStatus('failed: ' + (r.error || 'HTTP ' + r._status), true); return; }
            setStatus(order.length ? 'saved' : 'saved (reset to default)');
            setSummary(order[0]);
            if (!order.length) { loadModels(); }
          }).catch(function (e) {
            if (next()) { return; }
            setStatus('failed: ' + ((e && e.message) || 'could not reach the PC'), true);
          });
        };
        var edit = function (fn) {
          if (cur === null) { loadModels(); return; }
          fn(cur);
          renderOrder();
          saveOrder(cur.slice());
        };
        addBtn.onclick = function () {
          var val = inp.value.trim();
          if (!val) { return; }
          if (cur === null) { loadModels(); return; }
          if (cur.indexOf(val) >= 0) { setStatus(val + ' is already in the list'); return; }
          inp.value = '';
          edit(function (a) { fmList.add(a, val); });
        };
        inp.onkeydown = function (ev) { if (ev.keyCode === 13) { ev.preventDefault(); addBtn.onclick(); } };
        resetBtn.onclick = function () {
          if (cur !== null) { cur = []; renderOrder(); }
          saveOrder([]);
        };

        loadModels();
      }
      if (p.free_reason) { box.appendChild(el('small', '', String(p.free_reason))); }
      row.inc = sw(box, 'include in the pool', !inList(c.free_exclude, id));
      if (!p.keyless) {
        row.key = fld(box, 'Key', mkInput('password', '', { autocomplete: 'off',
          placeholder: hasKey ? '•••••• set · blank keeps it' : p.has_env_key ? 'key in env · blank uses it' : 'paste the key' }));
        var acts = el('div'); box.appendChild(acts);
        if (hasKey) {
          var rmb = el('button', 'btn', 'remove key'); rmb.type = 'button'; acts.appendChild(rmb);
          rmb.onclick = function () {
            row.rm = !row.rm; row.key.disabled = row.rm; if (row.rm) { row.key.value = ''; }
            rmb.textContent = row.rm ? 'keep key (removed on Save)' : 'remove key';
          };
        }
        if (safeUrl(p.key_url)) {
          var a = el('a', '', 'Get a free key'); a.href = safeUrl(p.key_url); a.target = '_blank'; a.rel = 'noopener'; acts.appendChild(a);
        }
      }
      if (needsAcct(p)) { row.acct = fld(box, 'Account ID', mkInput('text', accts[id] || '', { autocapitalize: 'off', autocorrect: 'off', spellcheck: 'false' })); }
      pool.push(row);
    });
  }
  if (freeOk) {   // undefined = unchanged, so Save's diff leaves them out
    track('free_keys', undefined, function () {
      var o = {}, n = 0;
      pool.forEach(function (r) {
        if (r.rm) { o[r.id] = ''; n++; } else if (r.key && r.key.value) { o[r.id] = r.key.value; n++; }
      });
      return n ? o : undefined;
    });
    track('free_accounts', undefined, function () {
      var a0 = c.free_accounts || {}, o = {}, ch = false;
      Object.keys(a0).forEach(function (k) { o[k] = a0[k]; });
      pool.forEach(function (r) {
        if (!r.acct) { return; }
        var v = r.acct.value.trim(); if (v !== (a0[r.id] || '')) { o[r.id] = v; ch = true; }
      });
      return ch ? o : undefined;
    });
    track('free_exclude', undefined, function () {
      if (!pool.length) { return undefined; }
      var x0 = Array.isArray(c.free_exclude) ? c.free_exclude : [], mine = {}, x = [];
      pool.forEach(function (r) { mine[r.id] = 1; if (!r.inc.checked) { x.push(r.id); } });
      x0.forEach(function (id) { if (!mine[id]) { x.push(id); } });
      return x.slice().sort().join('|') === x0.slice().sort().join('|') ? undefined : x;
    });
    // free_models: per-preset model priority (only present on new servers)
    track('free_models', undefined, function () {
      // We don't track individual editors here; each editor saves directly via POST /api/config
      // This track returns undefined so Save doesn't try to send it again.
      return undefined;
    });
  }
  var r2 = el('div', 'row2'); f.appendChild(r2);
  var tm = fld(r2, 'Tool calls', sel([['auto', 'auto'], ['native', 'native'], ['prompt', 'prompt']], c.tool_mode));
  track('tool_mode', c.tool_mode, function () { return tm.value; });
  var ctxn = fld(r2, 'Context (tokens)', mkInput('number', c.num_ctx, { inputmode: 'numeric', min: 1024 }));
  track('num_ctx', c.num_ctx, function () { return Number(ctxn.value); });
  var vis = sw(f, 'Model can see images', c.vision);
  track('vision', !!c.vision, function () { return vis.checked; });
  var czone = el('div'); f.appendChild(czone);   // 'Create profiles from presets'
  function needsAcct(p) {
    var n = p.needs;
    if ((p.base_url || '').indexOf('{account_id}') >= 0) { return true; }
    if (Array.isArray(n) || typeof n === 'string') { return n.indexOf('account_id') >= 0; }
    return !!(n && n.account_id);
  }
  function withAcct(tpl, id) { return id ? String(tpl || '').split('{account_id}').join(encodeURIComponent(id)) : String(tpl || ''); }
  function presetTags(p) { return (p.keyless ? ' · no key' : '') + (p.has_env_key ? ' · key in env' : ''); }
  function safeUrl(u) { return /^https?:/i.test(u || '') ? u : ''; }
  function errText(e) {
    if (typeof e === 'string') { return e; }
    var who = e && (e.id || e.name), why = e && (e.error || e.message);
    return why ? (who ? who + ': ' : '') + why : String(e);
  }
  function drawPresets(list) {
    var byId = {}, acctTpl = '';
    var ps = document.createElement('select');
    var none = document.createElement('option'); none.value = ''; none.textContent = '(none: fill the fields below by hand)'; ps.appendChild(none);
    if (freeOk) { var fo = document.createElement('option'); fo.value = FREE; fo.textContent = 'Free (auto-switch all)'; ps.insertBefore(fo, none); }
    [['Recommended', function (p) { return !p.user && !!p.curated; }],
     ['More', function (p) { return !p.user && !p.curated; }],
     ['My presets', function (p) { return !!p.user; }]].forEach(function (g) {
      var items = list.filter(g[1]); if (!items.length) { return; }
      var og = document.createElement('optgroup'); og.label = g[0]; ps.appendChild(og);
      items.forEach(function (p) {
        byId[p.id] = p;
        var o = document.createElement('option'); o.value = p.id; o.textContent = (p.label || p.id) + presetTags(p); og.appendChild(o);
      });
    });
    fld(pzone, 'Free provider preset', ps, 'fills provider, URL, model and limits below; Save keeps them');
    var acct = fld(pzone, 'Account ID', mkInput('text', '', { autocapitalize: 'off', autocorrect: 'off', spellcheck: 'false' }), 'goes into the server URL');
    acct.parentNode.style.display = 'none';
    var pinfo = el('div', 'info'); pinfo.style.display = 'none'; pzone.appendChild(pinfo);
    function showInfo(p) {
      pinfo.innerHTML = '';
      if (p && p.notes) { pinfo.appendChild(el('div', '', p.notes)); }
      if (p && p.keyless) { pinfo.appendChild(el('div', '', 'no API key needed')); }
      else if (p && p.has_env_key) { pinfo.appendChild(el('div', '', 'a key is set in the environment' + (p.key_env ? ' (' + p.key_env + ')' : '') + ': a blank key uses it')); }
      if (p && !p.keyless && safeUrl(p.key_url)) {
        var a = el('a', '', 'Get a free key'); a.href = safeUrl(p.key_url); a.target = '_blank'; a.rel = 'noopener'; pinfo.appendChild(a);
      }
      pinfo.style.display = pinfo.childNodes.length ? '' : 'none';
    }
    acct.oninput = function () { presetAcct = acct.value.trim(); if (acctTpl) { base.value = withAcct(acctTpl, acct.value.trim()); } };
    acct.onchange = loadModels;
    function showFreeInfo() {
      pinfo.innerHTML = ''; pinfo.appendChild(el('div', '', 'switches across the ready providers in the Free pool below')); pinfo.style.display = '';
    }
    ps.onchange = function () {
      if (ps.value === FREE) {   // provider=free, model=auto, no URL: the server routes
        preset = null; presetAcct = ''; acctTpl = ''; acct.parentNode.style.display = 'none'; showFreeInfo();
        if (prov.value !== 'free') { fstash = { b: base.value, m: mdl.value }; }
        prov.value = 'free'; base.value = ''; mdl.value = 'auto'; syncFree(false); loadModels(); return;
      }
      var p = byId[ps.value] || null; preset = p; showInfo(p);
      acctTpl = p && needsAcct(p) ? (p.base_url || '') : '';
      acct.parentNode.style.display = acctTpl ? '' : 'none';
      if (!p) { return; }
      // set the tracked fields; Save diffs them against orig like any hand edit
      prov.value = PROVIDERS.indexOf(p.provider) >= 0 ? p.provider : 'openai';
      base.value = acctTpl ? withAcct(acctTpl, acct.value.trim()) : (p.base_url || '');
      mdl.value = p.model || '';
      if (['auto', 'native', 'prompt'].indexOf(p.tool_mode) >= 0) { tm.value = p.tool_mode; }
      if (+p.context > 0) { ctxn.value = String(+p.context); }
      vis.checked = !!p.vision;
      key.placeholder = p.keyless ? 'no key needed' : p.has_env_key ? 'key in env · blank uses it'
        : c.has_api_key ? '•••••• set · blank keeps it' : 'paste the key';
      fstash = null; syncFree(false);   // a preset filled the fields: show URL/key again, drop any free stash
      loadModels();
    };
    ps.value = c.provider === 'free' && freeOk ? FREE : '';   // the free entry sits first: pick explicitly
    if (ps.value === FREE) { showFreeInfo(); }
    list.forEach(function (p) {
      if (!ps.value && p.base_url && p.base_url === c.base_url) { ps.value = p.id; preset = p; showInfo(p); }
    });

    if (!list.length) { return; }
    var det = document.createElement('details'); czone.appendChild(det);
    det.appendChild(el('summary', '', 'Create profiles from presets'));
    det.appendChild(el('div', 'info', 'one profile per ticked preset; keys go to the PC and are not shown again'));
    var rows = [];
    list.forEach(function (p) {
      var row = { p: p };
      row.cb = sw(det, (p.label || p.id) + presetTags(p), false);
      var extra = el('div'); extra.style.display = 'none'; det.appendChild(extra);
      if (!p.keyless) {
        row.key = fld(extra, 'Key', mkInput('password', '', { autocomplete: 'off',
          placeholder: p.has_env_key ? 'blank = the key in env' : 'paste the key' }));
        if (safeUrl(p.key_url)) {
          var a = el('a', '', 'Get a free key'); a.href = safeUrl(p.key_url); a.target = '_blank'; a.rel = 'noopener'; extra.appendChild(a);
        }
      }
      if (needsAcct(p)) { row.acct = fld(extra, 'Account ID', mkInput('text', '', { autocapitalize: 'off', autocorrect: 'off', spellcheck: 'false' })); }
      if (extra.childNodes.length) { row.cb.onchange = function () { extra.style.display = row.cb.checked ? '' : 'none'; }; }
      rows.push(row);
    });
    var go = el('button', 'btn', 'Create profiles'); go.type = 'button'; det.appendChild(go);
    var cout = el('div', 'info'); det.appendChild(cout);
    function cmsg(t, bad) { cout.textContent = t; cout.className = 'info' + (bad ? ' err' : ''); }
    go.onclick = function () {
      var items = [], miss = [];
      rows.forEach(function (r) {
        if (!r.cb.checked) { return; }
        var it = { id: r.p.id }, nm = r.p.label || r.p.id;
        if (r.key && r.key.value) { it.api_key = r.key.value; }
        else if (r.key && !r.p.has_env_key) { miss.push(nm + ' needs a key'); }
        if (r.acct) { if (r.acct.value.trim()) { it.account_id = r.acct.value.trim(); } else { miss.push(nm + ' needs an Account ID'); } }
        items.push(it);
      });
      if (!items.length) { cmsg('tick at least one preset', true); return; }
      if (miss.length) { cmsg(miss.join('; '), true); return; }
      go.disabled = true; cmsg('creating…');
      api('POST', '/api/providers/profiles', { items: items }).then(function (r) {
        go.disabled = false;
        var made = r.created || [], errs = r.errors || [];
        if (r._status >= 400 && !made.length && !errs.length) { cmsg('could not create profiles: ' + (r.error || ('HTTP ' + r._status)), true); return; }
        rows.forEach(function (x) { if (x.key) { x.key.value = ''; } });
        var t = (made.length ? 'created: ' + made.join(', ') : 'no profile created') + (errs.length ? '; ' + errs.map(errText).join('; ') : '');
        cmsg(t, !made.length || errs.length > 0);
        return api('GET', '/api/config').then(function (c2) {
          if (!c2.ok) { cmsg(t + '; could not refresh the profile list: ' + (c2.error || '?'), true); return; }
          drawProfiles(c2);
        });
      }).catch(function (e) { go.disabled = false; cmsg('could not create profiles: ' + ((e && e.message) || 'could not reach the PC'), true); });
    };
  }
  api('GET', '/api/providers').then(function (r) {
    if (r._status >= 400 || !Array.isArray(r.presets)) {
      var t = 'could not load the provider presets: ' + (r.error || ('HTTP ' + r._status));
      pzone.appendChild(el('div', 'info err', t)); poolErr(t);
      return;
    }
    drawPresets(r.presets); drawPool(r.presets);
  }).catch(function (e) {
    var t = 'could not load the provider presets: ' + ((e && e.message) || 'could not reach the PC');
    pzone.appendChild(el('div', 'info err', t)); poolErr(t);
  });

  f.appendChild(el('h3', '', 'Behaviour'));
  var saf = fld(f, 'Safety', sel([['ask', 'ask: approve each risky step'], ['auto', 'auto: run, block dangerous ones'],
    ['yolo', 'yolo: run everything']], c.safety));
  track('safety', c.safety, function () { return saf.value; });
  var r3 = el('div', 'row2'); f.appendChild(r3);
  var temp = fld(r3, 'Temperature', mkInput('number', c.temperature, { inputmode: 'decimal', step: '0.05', min: 0, max: 2 }));
  track('temperature', c.temperature, function () { return Number(temp.value); });
  var mt = fld(r3, 'Max reply tokens', mkInput('number', c.max_tokens, { inputmode: 'numeric', min: 0 }), '0 = server default');
  track('max_tokens', c.max_tokens, function () { return Number(mt.value); });
  var r4 = el('div', 'row2'); f.appendChild(r4);
  var ms = fld(r4, 'Max steps per run', mkInput('number', c.max_steps, { inputmode: 'numeric', min: 1 }));
  track('max_steps', c.max_steps, function () { return Number(ms.value); });
  var to = fld(r4, 'Request timeout (s)', mkInput('number', c.request_timeout, { inputmode: 'numeric', min: 5 }));
  track('request_timeout', c.request_timeout, function () { return Number(to.value); });
  var rs = sw(f, 'Continue the last conversation on restart', c.resume_session);
  track('resume_session', !!c.resume_session, function () { return rs.checked; });

  f.appendChild(el('h3', '', 'MCP servers'));
  var mzone = el('div');
  mzone.id = 'mcpzone';
  f.appendChild(mzone);
  mcpSection(mzone);

  // where it is saved: this folder's godgpt.json or the user file (all folders)
  var src = c.config_sources || null, scope = '';
  if (src && !src.isolated) {
    f.appendChild(el('h3', '', 'Save for'));
    scope = src.save_default || 'user';
    var seg = el('div', 'seg'); f.appendChild(seg);
    var bp = el('button', '', 'this folder'), bu = el('button', '', 'all folders');
    bp.type = bu.type = 'button';
    function paint() { bp.classList.toggle('on', scope === 'project'); bu.classList.toggle('on', scope === 'user'); }
    bp.onclick = function () { scope = 'project'; paint(); };
    bu.onclick = function () { scope = 'user'; paint(); };
    seg.appendChild(bp); seg.appendChild(bu); paint();
    f.appendChild(el('div', 'info', 'this folder: ' + (src.project_file || 'godgpt.json') + ' · all folders: ' + (src.user_file || '~/.godgpt/config.json')));
  } else if (c.file) {
    f.appendChild(el('div', 'info', 'saved to ' + c.file));
  }
  var bar = el('div', 'row2'); bar.style.marginTop = '16px'; f.appendChild(bar);
  var save = el('button', 'btn main', 'Save'); save.type = 'submit'; bar.appendChild(save);
  var out = el('div', 'info'); out.id = 'setmsg'; f.appendChild(out);
  function msg(t, bad) { out.textContent = t; out.className = 'info' + (bad ? ' err' : ''); }
  save.onclick = function () {
    var body = {}, n = 0;
    Object.keys(get).forEach(function (k) {
      var v = get[k]();
      if (k === 'api_key' ? v : v !== orig[k]) { body[k] = v; n++; }
    });
    if (!n) { msg('nothing changed'); return; }
    if (scope) { body.scope = scope; }
    save.disabled = true; msg('saving…');
    api('POST', '/api/config', body).then(function (r) {
      save.disabled = false;
      if (!r.ok) { msg(r.error || 'could not save', true); return; }
      pool.forEach(function (x) { if (x.key) { x.key.value = ''; } });   // saved: no free key stays in the DOM
      fillSettings(f, r);
      var o = $('#setmsg');
      o.textContent = r.persist_error ? r.persist_error
        : 'saved' + (r.written ? ' to ' + r.written : '') + ': ' + (r.updated || []).join(', ');
      if (r.persist_error) { o.className = 'info err'; }
      refreshState();
    }).catch(function () { save.disabled = false; msg('could not reach the PC', true); });
  };
}
// ---- this chat's own model: /api/chat/<id>/model, never the project settings ----
var chatSheet = null;   // the form of the open 'This chat' sheet
function closeChatSheet() {
  var sh = $('#sheet');
  if (chatSheet && sh.contains(chatSheet)) { sh.classList.remove('open'); sh.innerHTML = ''; }
  chatSheet = null; sh.setAttribute('aria-label', 'Settings');
}
function openChatModel() {
  var id = chat, path = '/api/chat/' + encodeURIComponent(id) + '/model', sending = false, conf = {};   // id: fixed while the sheet is open
  var sh = $('#sheet'); sh.innerHTML = ''; sh.classList.add('open'); sh.setAttribute('aria-label', 'This chat');
  var top = el('div', 'top'), x = el('button', 'round', '✕'); x.setAttribute('aria-label', 'close');
  x.onclick = function () { closeChatSheet(); refreshState(); };
  top.appendChild(el('b', '', 'This chat')); top.appendChild(x); sh.appendChild(top);
  var f = el('form'); chatSheet = f; sh.appendChild(f);
  var body = el('div'); f.appendChild(body); body.appendChild(el('div', 'info', 'loading…'));
  var out = el('div', 'info'); out.id = 'cmmsg'; out.setAttribute('role', 'alert'); f.appendChild(out);
  f.appendChild(el('div', 'info', 'Applies to this chat only, from its next message'));
  var full = el('button', 'btn', 'All settings…'); full.type = 'button'; f.appendChild(full);
  full.onclick = function () { closeChatSheet(); openSettings(); };
  f.onsubmit = function (e) { e.preventDefault(); };
  function msg(t, bad) { out.textContent = t; out.className = 'info' + (bad ? ' err' : ''); }
  function why(r) {
    if (r._status === 409) { return 'chat is running — wait or stop it'; }
    return (r.error || 'HTTP ' + r._status) + (r._status === 404 ? ' (chat closed, or server too old: restart it)' : '');
  }
  function errText(e) { return /fetch|network/i.test(String(e && e.message)) ? 'could not reach the PC' : String((e && e.message) || e); }
  function shown() { return chatSheet === f && sh.contains(f); }
  // the sheet may be closed before the reply: then it goes to the chat log
  function tell(t, bad) {
    if (shown()) { msg(t, bad); return; }
    info('chat ' + id + (bad ? ': model not changed: ' : ': ') + t, bad ? 'info err' : 'info');
  }
  function apply(b) {
    if (sending) { return; }
    sending = true; msg('applying…');
    api('POST', path, b).then(function (r) {
      sending = false;
      if (!r.ok) { tell(why(r), true); return; }
      if (r.note) { if (shown()) { draw(r, conf); } tell(r.note); }   // stay open: the note is about this pick
      else if (shown()) { closeChatSheet(); }
      refreshState();
    }).catch(function (e) { sending = false; tell(errText(e), true); });
  }
  function row(label, small, on, go) {
    var b = el('button', 'item act' + (on ? ' on' : ''), (on ? '✓ ' : '') + label); b.type = 'button';
    if (small) { b.appendChild(el('small', '', small)); }
    b.onclick = go; body.appendChild(b); return b;
  }
  Promise.all([api('GET', path), api('GET', '/api/config')]).then(function (a) {
    if (chatSheet !== f) { return; }
    var d = a[0]; conf = a[1];
    body.innerHTML = '';
    if (!d.ok) { msg(why(d), true); return; }
    if (conf.ok === false) { msg(why(conf), true); } else { msg(d.note || ''); }
    draw(d, conf);
  }).catch(function (e) { if (chatSheet === f) { body.innerHTML = ''; msg(errText(e), true); } });
  function draw(d, c) {
    var def = d['default'] || {}, own = (c.profiles || []).filter(function (p) { return p.name === d.profile; })[0];
    // a profile with another model counts as custom
    var custom = !!d.override && (!d.profile || (!!own && (own.model || '') !== (d.model || '')));
    body.innerHTML = '';
    row('Project default', def.model || 'auto', !d.override, function () { apply({ reset: true }); });
    (c.profiles || []).forEach(function (p) {
      var off = c.claude_enabled === false && p.provider === 'claude-cli';
      var b = row(p.name, off ? 'claude-cli is disabled in Settings' : (p.model || p.provider), !!d.override && !custom && d.profile === p.name,
        function () { apply({ profile: p.name }); });
      if (off) { b.disabled = true; b.style.opacity = '.5'; }
    });
    var mi = fld(body, 'Custom model', mkInput('text', custom ? d.model : '',
      { placeholder: d.model || '', autocapitalize: 'off', autocorrect: 'off', spellcheck: 'false' }),
      'on ' + (d.provider || '?') + (d.base_url ? ' · ' + d.base_url : ''));
    var go = el('button', 'btn main', 'Apply'); go.type = 'submit'; body.appendChild(go);
    f.onsubmit = function (e) {
      e.preventDefault();
      var v = mi.value.trim(); if (!v) { msg('type a model name', true); return; }
      if (d.override && d.profile) { apply({ profile: d.profile, model: v }); return; }   // keeps that profile's key
      var b = { provider: d.provider, model: v }; if (d.base_url) { b.base_url = d.base_url; }
      apply(b);
    };
  }
}
$('#model').onclick = openChatModel;
$('#model').style.cursor = 'pointer';

function boot() { if (es) { es.close(); es = null; } showPlan([]); batches = {}; return refreshState().then(loadHistory).then(function () { connect(histSeq); }); }
// missed events are gone (ring overflow, restart, a slow tab lost some): rebuild
function resync() { if (es) { es.close(); es = null; } batches = {}; return loadHistory().then(refreshState).then(function () { connect(histSeq); }); }
// a phone suspends background tabs and their streams. Coming back never
// reloads the chat (that dropped the half-streamed reply and whatever arrived
// meanwhile): a dead or long-suspended stream reconnects from the last event
document.addEventListener('visibilitychange', function () {
  if (document.visibilityState !== 'visible') { hiddenAt = Date.now(); return; }
  refreshState();
  if (!es || es.readyState === 2 || Date.now() - hiddenAt > 15000) { connect(lastId || histSeq); }
});
boot();
</script>
</body></html>
"""
