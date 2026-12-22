/* GodGPT2 chat webview — voice.js. microphone dictation: record in the composer, the server transcribes (Windows dictation or Web Speech as fallback).
 * Plain classic script (no build step): top-level vars/functions are globals
 * shared with the other webview/*.js files, loaded in order after md.js. */
'use strict';

  // IIFE on purpose: the mic state machine is private, it adds no globals and
  // cannot collide with the other files' top-level names.
  (function () {
    var row = document.querySelector('.composer .row');
    var ta = document.querySelector('.composer textarea');
    if (!row || !ta) { return; }   // settings/agents pages have no composer: no mic

    var btn = el('button', 'hbtn icon micbtn', '\uD83C\uDF99');
    btn.type = 'button';
    btn.title = 'Dictate: speak, and your words land in the composer';
    btn.setAttribute('aria-label', 'Dictate: speak, and your words land in the composer');
    // right after the textarea, before steer/send (first .send in the row)
    row.insertBefore(btn, row.querySelector('.send') || null);

    // live waveform: a tiny canvas between the mic and send, visible only
    // while recording, so "it is listening right now" is unmistakable
    var wave = el('canvas', 'micwave');
    wave.width = 84; wave.height = 24;
    wave.setAttribute('aria-hidden', 'true');
    row.insertBefore(wave, row.querySelector('.send') || null);

    // ---------- dictation settings: language + engine ------------------------
    // Both pickers live in the settings tab (a row each, wired here from
    // voice.js); the mic reads them at take start. Persisted in localStorage
    // so they work without a config round-trip and apply on /m too (own keys).
    var LANG_KEY = 'godgpt.mic.lang';
    var langSel = mkSel([['', 'auto'], ['en', 'English'], ['it', 'Italian']]);
    langSel.classList.add('setin');
    setRow('dictation language', langSel,
      'spoken language for the mic: auto detects on the first words and sticks for the take; pin it for best accuracy');
    // language detected on this take's first slice (only used while "auto")
    var takeLang = '';
    function segLang() { return langSel.value || takeLang; }

    // engine: "local" keeps the take on this machine (whisper on this PC) and
    // never hands over to another engine, "device" is Windows' own recognizer
    // run by the server on the PC's microphone, "groq" sends the audio to
    // Groq's free whisper-large-v3-turbo (much better quality, ~1 s per slice;
    // picking it here is the consent), "auto" follows the server config chain.
    var ENG_KEY = 'godgpt.mic.engine';
    var engSel = mkSel([['', 'auto (server config)'], ['local', 'whisper on this PC (private)'], ['device', 'device built-in (Windows)'], ['groq', 'groq cloud (better)']]);
    // engines ('' = auto) whose transcription failed on this page: their next
    // takes go straight to startDevice(), with Web Speech if that is refused
    var deviceFirst = {};
    engSel.classList.add('setin');
    setRow('dictation engine', engSel,
      'whisper on this PC: audio never leaves it; needs faster-whisper installed. device built-in: Windows dictation on the PC\'s own microphone, nothing to install, but Windows may send the audio to Microsoft\'s online speech service. groq: free cloud whisper-large-v3-turbo, noticeably better — using it here sends your voice to Groq. auto: the server config chain (stt.groq). If transcription is unavailable, both auto and groq can hand over to Windows dictation or the browser\'s speech recognition, and either may use an online service');
    try { langSel.value = localStorage.getItem(LANG_KEY) || ''; } catch (e) {}
    try { engSel.value = localStorage.getItem(ENG_KEY) || ''; } catch (e) {}
    langSel.addEventListener('change', function () {
      try { localStorage.setItem(LANG_KEY, langSel.value); } catch (e) {}
    });
    engSel.addEventListener('change', function () {
      try { localStorage.setItem(ENG_KEY, engSel.value); } catch (e) {}
      deviceFirst = {};   // a deliberate pick gets a fresh try
    });
    // setRow appends at the very end — after the save-button row; slide both
    // rows up so the form still ends with Save
    if (typeof setAct !== 'undefined' && setAct && setAct.parentNode === setForm) {
      setForm.insertBefore(langSel.closest('.setrow'), setAct);
      setForm.insertBefore(engSel.closest('.setrow'), setAct);
    }

    var rec = null, stream = null, chunks = [], recMime = '', autoStop = null;
    // live dictation: the take is cut into SEG_MS segments on the SAME mic
    // stream; every finished segment is transcribed while you keep talking, so
    // the words land in the composer during the recording, not after the stop.
    var SEG_MS = 4000, segTimer = null, finishing = false, chain = Promise.resolve();
    // the current take: {engine, got, failed, dead}. Recorder and upload handlers
    // keep their own reference, so a late one from an old take can tell it is
    // stale (tk !== take) and leaves the newer session's button state alone.
    var take = null;
    // what this take has heard so far: sent back as context so the next slice
    // continues the sentence (no seam periods, no repeated words), and used
    // to clean those artifacts when the backend still produces them.
    var takeTxt = '';
    function cleanSeg(txt) {
      txt = String(txt || '').replace(/^\s+/, '');
      if (!txt) { return ''; }
      var prev = takeTxt;
      while (prev && !/[.!?]$/.test(prev) && /^[.,;:!?]+\s/.test(txt)) { txt = txt.replace(/^[.,;:!?]+\s*/, ''); }
      var pm = prev.match(/([\w'-]+)[\s.,;:!?]*$/), tm = txt.match(/^([\w'-]+)\s/i);
      if (pm && tm && pm[1].toLowerCase() === tm[1].toLowerCase() && txt.length > tm[1].length) { txt = txt.slice(tm[1].length).replace(/^\s+/, ''); }
      return txt;
    }
    // pending-start guard: getUserMedia is async and the permission prompt can
    // hang for seconds. Without this the first click looks dead, a second click
    // starts a second recorder, and stop lands on the wrong one ("it listens
    // when I stop it"). 'cancel' means the user clicked again while starting.
    var pending = false;

    function setLive(on) {
      btn.classList.toggle('rec', on);
      btn.title = on ? 'stop and transcribe'
        : 'Dictate: speak, and your words land in the composer';
    }
    function stopStream() {
      if (autoStop) { clearTimeout(autoStop); autoStop = null; }
      if (segTimer) { clearInterval(segTimer); segTimer = null; }
      if (stream) { stream.getTracks().forEach(function (t) { t.stop(); }); stream = null; }
      meterStop();
    }

    // ---------- live meter: AnalyserNode -> canvas, rAF while recording -----
    var actx = null, analyser = null, raf = 0, waveOn = false;
    function meterStart(s) {
      meterStop();
      try {
        var AC = window.AudioContext || window.webkitAudioContext;
        if (!AC) { return; }
        actx = new AC();
        analyser = actx.createAnalyser();
        analyser.fftSize = 512;
        actx.createMediaStreamSource(s).connect(analyser);
        var buf = new Uint8Array(analyser.fftSize);
        var g = wave.getContext('2d');
        waveOn = true;
        wave.classList.add('on');
        var tick = function () {
          if (!waveOn) { return; }
          raf = requestAnimationFrame(tick);
          analyser.getByteTimeDomainData(buf);
          var w = wave.width, h = wave.height, i;
          g.clearRect(0, 0, w, h);
          g.strokeStyle = getComputedStyle(btn).color || '#e51400';
          g.lineWidth = 1.6;
          g.beginPath();
          var step = Math.max(1, Math.floor(buf.length / w));
          for (var x = 0; x < w; x++) {
            var v = (buf[x * step] - 128) / 128;
            var y = h / 2 + v * (h / 2 - 2);
            if (x) { g.lineTo(x, y); } else { g.moveTo(x, y); }
          }
          g.stroke();
        };
        tick();
      } catch (e) { /* meter is optional; the pulsing ring still says recording */ }
    }
    function meterStop() {
      waveOn = false;
      if (raf) { cancelAnimationFrame(raf); raf = 0; }
      if (actx) { try { actx.close(); } catch (e) {} actx = null; }
      analyser = null;
      wave.classList.remove('on');
    }

    // transcript lands at the caret, and the input event keeps draft
    // persistence + the send-button enable logic (core.js/send.js) in sync.
    // Segments arrive one per slice: glue a space between them (never before
    // punctuation) so "…on" + "…the device" cannot fuse into "onthe device".
    function insertAtCursor(text) {
      if (!text) { return; }
      var at = ta.selectionEnd;   // after a selection, never over it
      var pre = ta.value.slice(0, at);
      if (pre && !/[\s(\[]$/.test(pre) && !/^[,.;:!?)\]]/.test(text)) { text = ' ' + text; }
      ta.setRangeText(text, at, at, 'end');
      ta.focus();
      ta.dispatchEvent(new Event('input', { bubbles: true }));
    }

    // ---------- Web Speech fallback: interim text lives at the caret -------
    var sr = null;
    function startSpeech() {
      var SR = window.SpeechRecognition || window.webkitSpeechRecognition;
      if (!SR) {
        toast('microphone blocked in this webview — use the /m page in a real browser', 'err');
        return;
      }
      if (sr) { return; }
      take = null;   // late handlers of an earlier take must not touch this one
      try {
        sr = new SR();
        sr.lang = segLang() || navigator.language || 'en-US';
        sr.continuous = true;
        sr.interimResults = true;
      } catch (e) {
        sr = null;
        toast('speech recognition unavailable: ' + ((e && e.message) || e), 'err');
        return;
      }
      var me = sr;   // a late event of this recognizer must not touch a newer one
      var live = '', pos = -1, finals = '';
      // rewrite the interim span in place; a final replaces it and the next
      // utterance starts fresh at the caret
      function paint(txt) {
        if (pos < 0) { pos = ta.selectionEnd; }
        if (live && ta.value.slice(pos, pos + live.length) !== live) {
          // the user typed while this interim span was live: splicing at the
          // old pos would clobber or duplicate — drop the stale span and
          // re-anchor the next one at the caret
          pos = ta.selectionEnd; live = '';
        }
        ta.value = ta.value.slice(0, pos) + txt + ta.value.slice(pos + live.length);
        live = txt;
        ta.setSelectionRange(pos + txt.length, pos + txt.length);
        ta.dispatchEvent(new Event('input', { bubbles: true }));
      }
      sr.onresult = function (ev) {
        if (sr !== me) { return; }
        var interim = '';
        for (var i = ev.resultIndex; i < ev.results.length; i++) {
          var t = ev.results[i][0].transcript || '';
          if (ev.results[i].isFinal) { finals += t; } else { interim += t; }
        }
        paint(interim);
      };
      function ended() {
        if (sr !== me) { return false; }
        var fin = finals.trim();
        if (fin) { paint(live && !live.endsWith(' ') ? ' ' + fin : fin); }
        sr = null;
        stopStream();
        setLive(false);
        return true;
      }
      sr.onend = ended;
      sr.onerror = function (ev) {
        if (ended()) { toast('speech recognition failed: ' + ((ev && ev.error) || 'unknown'), 'err'); }
      };
      try {
        sr.start();
        setLive(true);   // the pulsing ring means "listening", either engine
        // never hot-mic forever (stopStream clears this timer)
        autoStop = setTimeout(function () { try { me.stop(); } catch (e) { ended(); } }, 5 * 60000);
        // best-effort waveform for the fallback too: a second capture used
        // only for the meter; if it is blocked, the ring alone still shows it
        if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {
          navigator.mediaDevices.getUserMedia({ audio: true }).then(function (s) {
            if (sr === me) { stream = s; meterStart(s); }
            else { s.getTracks().forEach(function (t) { t.stop(); }); }
          }).catch(function () {});
        }
      } catch (e) {
        sr = null;
        toast('speech recognition could not start: ' + ((e && e.message) || e), 'err');
      }
    }

    // ---------- segment upload: blob -> base64 -> /api/transcribe ------------
    // one segment's result lands at the caret; segments upload in order (chain)
    // so the transcript reads in the order it was spoken. Silence segments
    // simply return no text. A dead backend stops the whole take once and
    // says so a single time.
    function uploadSeg(blob, tk) {
      if (!blob || blob.size < 500) { return; }   // a click-blip: nothing to read
      chain = chain.then(function () {
        if (tk.failed || tk.dead || tk !== take) { return; }
        return new Promise(function (done) {
          var fr = new FileReader();
          fr.onerror = function () { done(); };
          fr.onload = function () {
            var b64 = String(fr.result).split(',')[1] || '';   // strip the data: prefix
            var req = { audio: b64, name: 'voice.webm', mime: blob.type || 'audio/webm' };
            if (segLang()) { req.language = segLang(); }
            if (tk.engine) { req.backend = tk.engine; }
            if (takeTxt) { req.context = takeTxt.slice(-200); }
            post('/api/transcribe', req)
              .then(function (r) { return r.json().catch(function () { return {}; }); })
              .then(function (d) {
                if (d && d.ok && d.text) {
                  tk.got = true;
                  // sticky auto-detect: keep the first confident guess for this take
                  if (!langSel.value && !takeLang && d.lang && d.lang_prob >= 0.6 &&
                      (d.lang === 'en' || d.lang === 'it')) { takeLang = d.lang; }
                  var seg = cleanSeg(d.text);
                  if (seg) { takeTxt += (takeTxt && !/[\s(\[]$/.test(takeTxt) && !/^[,.;:!?)\]]/.test(seg) ? ' ' : '') + seg; insertAtCursor(seg); }
                  return;
                }
                if (d && d.ok) { return; }   // a silent slice (a pause): keep listening
                tk.failed = true;
                // no server backend: hand over, except from "local", which promised
                // to stay on this PC (the other engines may use a cloud service)
                if (d && d.fallback === 'webspeech' && tk.engine !== 'local' && engSel.value !== 'local') {
                  handOver(tk, d); return;
                }
                // 400/413/server failure: stop the take, one toast
                toast('transcription failed: ' + ((d && d.error) || 'the server returned no text'), 'err');
                if (tk === take) { stopTake(); }
              })
              .catch(function () {
                tk.failed = true;
                toast('cannot reach the server at ' + API + ' to transcribe', 'err');
                if (tk === take) { stopTake(); }
              })
              .then(done, done);
          };
          fr.readAsDataURL(blob);
        });
      });
    }

    // ---------- take = a run of segments on one mic stream -------------------
    // MediaRecorder cannot be paused-then-stopped into separate files cleanly
    // across engines, so each SEG_MS slice gets a FRESH recorder over the same
    // stream. Rotation stitches are whisper's problem, not ours: segments are
    // transcribed in order and joined with a space.
    function startSeg() {
      var tk = take;
      var mr = recMime ? new MediaRecorder(stream, { mimeType: recMime }) : new MediaRecorder(stream);
      var my = [];                     // this slice's chunks only: the previous
      rec = mr;                        // recorder's final blob must not leak in
      mr.ondataavailable = function (ev) { if (ev.data && ev.data.size) { my.push(ev.data); } };
      mr.onstop = function () {
        if (tk.dead) { return; }          // handed over: another session owns the button
        var blob = new Blob(my, { type: recMime || 'audio/webm' });
        if (rec === mr) { rec = null; }   // never clobber a newer slice
        uploadSeg(blob, tk);
        if (finishing) {                 // the user stopped: this was the last slice
          finishing = false;
          chain.then(function () {
            if (tk === take && !tk.got && !tk.failed) { toast('no speech heard', 'err'); }
          });
          stopStream();
          setLive(false);
        }
        // otherwise the mic stays hot: the next slice started already
      };
      mr.start();
      if (!finishing) {
        segTimer = setTimeout(function () {
          if (rec && !finishing) { try { rec.stop(); } catch (e) {} }
          if (stream && !finishing) { startSeg(); }
        }, SEG_MS);
      }
    }
    function stopTake() {
      finishing = true;
      if (segTimer) { clearTimeout(segTimer); segTimer = null; }
      if (rec) { try { rec.stop(); } catch (e) { finishing = false; stopStream(); setLive(false); } }
      else { stopStream(); setLive(false); }
    }

    // end a take without uploading its last slice and release the browser mic
    // now, so the next engine can have it; the recorder's late onstop is a no-op
    function dropTake() {
      var mr = rec;
      if (take) { take.dead = true; take = null; }
      rec = null; finishing = false;
      if (mr) { try { mr.stop(); } catch (e) {} }
      stopStream();
      setLive(false);
    }
    // the server has no transcription backend: a live take continues with Windows
    // dictation, or Web Speech if the server refuses that. d.device only picks the
    // wording: an attached server says false although dictation works
    function handOver(tk, d) {
      deviceFirst[tk.engine] = true;
      if (tk !== take) { return; }      // the user already started something else
      var live = !!stream && !finishing;
      dropTake();
      if (live) {
        // which fallback takes over is not known yet (startDevice may still
        // fail into startSpeech): promise no engine-specific wording
        startDevice({ note: 'switched to a local fallback: please repeat your first words', onFail: startSpeech });
      } else {   // already stopped by the user: do not reopen a mic behind their back
        toast('no transcription engine on the server: the mic now uses Windows dictation' +
          (d.device ? '' : ' or browser recognition') + ', click it and repeat', 'err');
      }
    }

    // ---------- Windows dictation: the server listens to the PC microphone ----
    // POST /api/dictate start -> poll -> stop. No getUserMedia here. The server
    // ends a session by itself after 10 s without a poll, so a lost page or a
    // lost stop cannot leave the microphone on.
    // q holds one {txt} per request in the order sent (txt null: no reply yet), so
    // a reply that comes after its timeout still lands before the later ones; if
    // its entry was already flushed, the late reply appends at the caret instead
    var dev = null;   // {id, live, got, busy, stopping, closing, over, miss, timer, limit, q}
    function devPost(body, ms, late) {
      return new Promise(function (ok, no) {
        var timedOut = false;
        var t = setTimeout(function () { timedOut = true; no(new Error('timeout')); }, ms);
        post('/api/dictate', body)
          .then(function (r) { return r.json().catch(function () { return {}; }); })
          .then(function (d) {
            clearTimeout(t);
            if (timedOut) { if (late) { late(d || {}); } return; }
            ok(d || {});
          }, function (e) { clearTimeout(t); if (timedOut && late) { late({}); } no(e); });
      });
    }
    function devKill(id) { devPost({ action: 'stop', id: id }, 10000).catch(function () {}); }
    function devEnd(s, err) {
      if (s.over) { return; }
      s.over = true;
      devFlush(s, true);   // nothing more will come: release what was held back
      clearTimeout(s.timer); clearTimeout(s.limit);
      if (dev === s) { dev = null; setLive(false); }
      if (err) { toast(err, 'err'); }
    }
    function devFlush(s, all) {
      while (s.q.length && (all || s.q[0].txt !== null)) { insertAtCursor(s.q.shift().txt); }
    }
    function devText(s, d, e) {
      e.txt = String(d.text || '').trim();
      if (e.txt) { s.got = true; }
      devFlush(s);
    }
    // true when this poll reply ended the session
    function devFinal(s, d) {
      if (!d.ok || d.state === 'error') { devEnd(s, 'Windows dictation failed: ' + (d.error || 'unknown error')); }
      else if (d.state === 'done') { devEnd(s, s.got || s.stopping ? '' : 'no speech heard'); }
      return !!s.over;
    }
    // opts.note: shown once it really listens; opts.onFail: runs instead of the
    // toast when the server answers that it cannot start
    function startDevice(opts) {
      if (dev) { return; }
      opts = opts || {};
      take = null;   // late handlers of an earlier take must not touch this one
      var s = dev = { id: null, note: opts.note || '', miss: 0, q: [] };
      btn.title = 'starting Windows dictation…';
      var orphan = function (d) { if (d.ok && d.id != null) { devKill(d.id); } };
      devPost({ action: 'start', language: segLang() || langSel.value }, 20000, orphan).then(function (d) {
        if (s.over) { orphan(d); return; }
        if (!d.ok || d.id == null) {
          deviceFirst = {};   // not usable after all: next take tries the chain again
          if (s.stopping) { devEnd(s); return; }
          devEnd(s, opts.onFail ? '' : 'Windows dictation could not start: ' + (d.error || 'the server does not support it'));
          if (opts.onFail) { opts.onFail(); }
          return;
        }
        s.id = d.id;
        if (s.stopping) { devClose(s); return; }   // clicked again while starting
        s.limit = setTimeout(stopDevice, 5 * 60000);   // never hot-mic forever
        devPoll(s);
      }, function () {
        devEnd(s, s.stopping ? '' : 'cannot reach the server at ' + API + ' to dictate');
      });
    }
    // one request at a time: the next poll is scheduled by the previous reply
    function devPoll(s) {
      if (s.over || s.stopping) { return; }
      s.busy = true;
      var e = { txt: null };
      s.q.push(e);
      devPost({ action: 'poll', id: s.id }, 4000, function (d) {   // reply after the timeout
        if (s.over) { return; }
        if (e.txt !== null) {   // entry already flushed out of q: append the late words directly
          var txt = String(d.text || '').trim();
          if (txt) { s.got = true; insertAtCursor(txt); }
        } else {
          devText(s, d, e);
        }
        if (!d.ok) { return; }
        s.miss = 0;
        if (!s.closing) { devFinal(s, d); }
      }).then(function (d) {
        s.busy = false; s.miss = 0;
        if (s.over) { return; }
        devText(s, d, e);
        if (devFinal(s, d)) { return; }
        if (s.stopping) { devClose(s); return; }
        if (d.state === 'listening' && !s.live) {   // the ring means "speak now"
          s.live = true;
          setLive(true);
          if (s.note) { toast(s.note, 'good'); }
        }
        s.timer = setTimeout(function () { devPoll(s); }, 500);
      }, function (err) {
        s.busy = false;
        if (s.over) { return; }
        if (err.message !== 'timeout') { devText(s, {}, e); }   // failed for good: hold nothing back
        if (s.stopping) { devClose(s); return; }
        if (++s.miss < 2) { s.timer = setTimeout(function () { devPoll(s); }, 500); return; }
        devKill(s.id);
        devEnd(s, 'cannot reach the server at ' + API + ' to dictate');
      });
    }
    // a stop waits for the reply in flight, so the last words stay in order
    function stopDevice() {
      var s = dev;
      if (!s) { return; }
      if (s.stopping) {   // clicked again: the mic must die now, not when the poll in flight replies
        clearTimeout(s.timer); clearTimeout(s.limit);
        if (s.id != null) { devClose(s); }
        return;
      }
      s.stopping = true;
      btn.title = 'stopping…';
      clearTimeout(s.timer);
      if (s.id != null && !s.busy) { devClose(s); }
    }
    function devClose(s) {
      if (s.over || s.closing) { return; }
      s.closing = true;
      var e = { txt: null };
      s.q.push(e);
      devPost({ action: 'stop', id: s.id }, 10000).then(function (d) {
        if (s.over) { return; }
        devText(s, d, e);
        if (!d.ok || d.state === 'error') { devEnd(s, 'Windows dictation failed: ' + (d.error || 'unknown error')); return; }
        devEnd(s, s.live && !s.got ? 'no speech heard' : '');
      }, function () {
        devEnd(s, 'cannot reach the server at ' + API + ' to dictate');
      });
    }
    // keepalive lets the stop outlive the page; if it is lost, the server's own
    // 10 s limit ends the session
    window.addEventListener('pagehide', function () {
      // a browser MediaRecorder take must die with the page too: dropTake
      // stops recorder and mic silently and marks the take dead, so the late
      // onstop cannot try to upload
      if (rec) { dropTake(); } else if (stream) { stopStream(); }
      var s = dev;
      if (!s) { return; }
      devEnd(s);
      if (s.id == null) { return; }
      try {
        fetch(API + '/api/dictate', {
          method: 'POST', keepalive: true,
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ action: 'stop', id: s.id })
        }).catch(function () {});
      } catch (e) {}
    });

    // no usable browser microphone: what each engine may do instead
    function noBrowserMic(eng) {
      if (eng === 'local') {
        toast('whisper on this PC needs the browser microphone, which is blocked or missing here', 'err');
      } else if (!eng) {
        startDevice({ onFail: startSpeech });
      } else {
        startSpeech();
      }
    }

    // ---------- click: start / stop ------------------------------------------
    btn.addEventListener('click', function () {
      if (pending) {
        // clicked while the permission prompt / getUserMedia was still in
        // flight: treat it as "cancel", so the first click is never dead and a
        // late-granted prompt cannot hot-mic the user after they gave up
        pending = 'cancel';
        btn.title = 'cancelling…';
        return;
      }
      if (dev) { stopDevice(); return; }
      if (rec) { stopTake(); return; }
      if (sr) {   // Web Speech fallback is live: this click stops it
        try { sr.stop(); } catch (e) { stopStream(); sr = null; setLive(false); }
        return;
      }
      var eng = engSel.value;
      if (eng === 'device') { startDevice(); return; }
      if (deviceFirst[eng]) { startDevice({ onFail: startSpeech }); return; }
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia ||
          typeof MediaRecorder === 'undefined') {
        noBrowserMic(eng);   // no recording engine here: go straight to the fallback
        return;
      }
      take = null;   // an earlier take still transcribing must not touch this one
      pending = true;
      btn.title = 'waiting for the microphone…';
      // a permission prompt that never answers leaves the promise unsettled
      // forever: this watchdog frees the button (cancel included), and a late
      // settlement sees settled and discards itself instead of hot-mic-ing
      var settled = false;
      var gumWatch = setTimeout(function () {
        if (settled) { return; }
        settled = true; pending = false;
        setLive(false);
        btn.title = 'Dictate: speak, and your words land in the composer';
      }, 15000);
      navigator.mediaDevices.getUserMedia({ audio: true }).then(function (s) {
        clearTimeout(gumWatch);
        if (settled) {   // the watchdog already gave up: hand the mic back
          s.getTracks().forEach(function (t) { t.stop(); });
          return;
        }
        if (pending === 'cancel') {   // user cancelled while the prompt was open
          pending = false;
          s.getTracks().forEach(function (t) { t.stop(); });
          setLive(false);
          btn.title = 'Dictate: speak, and your words land in the composer';
          return;
        }
        pending = false;
        stream = s;
        take = { engine: eng, got: false, failed: false, dead: false };
        finishing = false; takeLang = '';
        takeTxt = '';
        chain = Promise.resolve();
        recMime = ['audio/webm;codecs=opus', 'audio/webm'].filter(function (m) {
          return MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(m);
        })[0] || '';
        startSeg();
        meterStart(s);
        setLive(true);
        // never hot-mic forever: five minutes, then stop like a click did
        autoStop = setTimeout(stopTake, 5 * 60000);
      }).catch(function (e) {
        clearTimeout(gumWatch);
        if (settled) { return; }   // the watchdog already reset the button
        var cancelled = pending === 'cancel';
        rec = null;
        pending = false;
        stopStream();
        setLive(false);
        if (cancelled) { return; }   // the user gave up: do not open another engine
        // blocked or absent mic: another engine if this one allows it, else the toast
        if (e && (e.name === 'NotAllowedError' || e.name === 'PermissionDeniedError' ||
                  e.name === 'NotFoundError')) {
          noBrowserMic(eng);
        } else {
          toast('microphone failed: ' + ((e && e.message) || e), 'err');
        }
      });
    });
  })();
