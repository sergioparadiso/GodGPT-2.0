/* GodGPT2 chat webview — voice.js. microphone dictation: record in the composer, the server transcribes (Web Speech as fallback).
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

    // engine: "local" keeps the take on this machine (whisper on this PC),
    // "groq" sends the audio to Groq's free whisper-large-v3-turbo (much
    // better quality, ~1 s per slice; picking it here is the consent),
    // "auto" follows the server config chain.
    var ENG_KEY = 'godgpt.mic.engine';
    var engSel = mkSel([['', 'auto (server config)'], ['local', 'this device (private)'], ['groq', 'groq cloud (better)']]);
    engSel.classList.add('setin');
    setRow('dictation engine', engSel,
      'this device: whisper runs on this PC, audio never leaves it. groq: free cloud whisper-large-v3-turbo, noticeably better — using it here sends your voice to Groq. auto: the server config chain (stt.groq)');
    try { langSel.value = localStorage.getItem(LANG_KEY) || ''; } catch (e) {}
    try { engSel.value = localStorage.getItem(ENG_KEY) || ''; } catch (e) {}
    langSel.addEventListener('change', function () {
      try { localStorage.setItem(LANG_KEY, langSel.value); } catch (e) {}
    });
    engSel.addEventListener('change', function () {
      try { localStorage.setItem(ENG_KEY, engSel.value); } catch (e) {}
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
    var gotText = false, failedNote = false;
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
      var pre = ta.value.slice(0, ta.selectionStart);
      if (pre && !/[\s(\[]$/.test(pre) && !/^[,.;:!?)\]]/.test(text)) { text = ' ' + text; }
      ta.setRangeText(text, ta.selectionStart, ta.selectionEnd, 'end');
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
      var live = '', pos = -1, finals = '';
      // rewrite the interim span in place; a final replaces it and the next
      // utterance starts fresh at the caret
      function paint(txt) {
        if (pos < 0) { pos = ta.selectionStart; }
        ta.value = ta.value.slice(0, pos) + txt + ta.value.slice(pos + live.length);
        live = txt;
        ta.setSelectionRange(pos + txt.length, pos + txt.length);
        ta.dispatchEvent(new Event('input', { bubbles: true }));
      }
      sr.onresult = function (ev) {
        var interim = '';
        for (var i = ev.resultIndex; i < ev.results.length; i++) {
          var t = ev.results[i][0].transcript || '';
          if (ev.results[i].isFinal) { finals += t; } else { interim += t; }
        }
        paint(interim);
      };
      sr.onend = function () {
        var fin = finals.trim();
        if (fin) { paint(live && !live.endsWith(' ') ? ' ' + fin : fin); }
        live = ''; pos = -1; finals = '';
        sr = null;
        stopStream();
        setLive(false);
      };
      sr.onerror = function (ev) {
        sr = null;
        stopStream();
        setLive(false);
        toast('speech recognition failed: ' + ((ev && ev.error) || 'unknown'), 'err');
      };
      try {
        sr.start();
        setLive(true);   // the pulsing ring means "listening", either engine
        // best-effort waveform for the fallback too: a second capture used
        // only for the meter; if it is blocked, the ring alone still shows it
        if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {
          navigator.mediaDevices.getUserMedia({ audio: true }).then(function (s) {
            if (sr) { stream = s; meterStart(s); }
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
    function uploadSeg(blob) {
      if (!blob || blob.size < 500) { return; }   // a click-blip: nothing to read
      chain = chain.then(function () {
        if (failedNote) { return; }
        return new Promise(function (done) {
          var fr = new FileReader();
          fr.onerror = function () { done(); };
          fr.onload = function () {
            var b64 = String(fr.result).split(',')[1] || '';   // strip the data: prefix
            var req = { audio: b64, name: 'voice.webm', mime: blob.type || 'audio/webm' };
            if (segLang()) { req.language = segLang(); }
            if (engSel.value) { req.backend = engSel.value; }
            if (takeTxt) { req.context = takeTxt.slice(-200); }
            post('/api/transcribe', req)
              .then(function (r) { return r.json().catch(function () { return {}; }); })
              .then(function (d) {
                if (d && d.ok && d.text) {
                  gotText = true;
                  // sticky auto-detect: keep the first confident guess for this take
                  if (!langSel.value && !takeLang && d.lang && d.lang_prob >= 0.6 &&
                      (d.lang === 'en' || d.lang === 'it')) { takeLang = d.lang; }
                  var seg = cleanSeg(d.text);
                  if (seg) { takeTxt += (takeTxt && !/[\s(\[]$/.test(takeTxt) && !/^[,.;:!?)\]]/.test(seg) ? ' ' : '') + seg; insertAtCursor(seg); }
                  return;
                }
                if (d && d.ok) { return; }   // a silent slice (a pause): keep listening
                if (d && d.fallback === 'webspeech') {   // no server backend: hand over
                  failedNote = true; stopTake(); startSpeech(); return;
                }
                failedNote = true;   // 400/413/server failure: stop the take, one toast
                toast('transcription failed: ' + ((d && d.error) || 'the server returned no text'), 'err');
                stopTake();
              })
              .catch(function () {
                failedNote = true;
                toast('cannot reach the server at ' + API + ' to transcribe', 'err');
                stopTake();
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
      var mr = recMime ? new MediaRecorder(stream, { mimeType: recMime }) : new MediaRecorder(stream);
      var my = [];                     // this slice's chunks only: the previous
      rec = mr;                        // recorder's final blob must not leak in
      mr.ondataavailable = function (ev) { if (ev.data && ev.data.size) { my.push(ev.data); } };
      mr.onstop = function () {
        var blob = new Blob(my, { type: recMime || 'audio/webm' });
        if (rec === mr) { rec = null; }   // never clobber a newer slice
        uploadSeg(blob);
        if (finishing) {                 // the user stopped: this was the last slice
          finishing = false;
          chain.then(function () {
            if (!gotText && !failedNote) { toast('no speech heard', 'err'); }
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
      if (rec) { stopTake(); return; }
      if (sr) {   // Web Speech fallback is live: this click stops it
        try { sr.stop(); } catch (e) { stopStream(); sr = null; setLive(false); }
        return;
      }
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia ||
          typeof MediaRecorder === 'undefined') {
        startSpeech();   // no recording engine here: go straight to the fallback
        return;
      }
      pending = true;
      btn.title = 'waiting for the microphone…';
      navigator.mediaDevices.getUserMedia({ audio: true }).then(function (s) {
        if (pending === 'cancel') {   // user cancelled while the prompt was open
          pending = false;
          s.getTracks().forEach(function (t) { t.stop(); });
          setLive(false);
          btn.title = 'Dictate: speak, and your words land in the composer';
          return;
        }
        pending = false;
        stream = s;
        gotText = false; failedNote = false; finishing = false; takeLang = '';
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
        rec = null;
        pending = false;
        stopStream();
        setLive(false);
        // blocked or absent mic: webspeech if the webview has it, else the toast
        if (e && (e.name === 'NotAllowedError' || e.name === 'PermissionDeniedError' ||
                  e.name === 'NotFoundError')) {
          startSpeech();
        } else {
          toast('microphone failed: ' + ((e && e.message) || e), 'err');
        }
      });
    });
  })();
