"""Live dictation through the recognizer built into Windows (WinRT
Windows.Media.SpeechRecognition), listening to THIS PC's microphone.

Stdlib only, cheap to import, inert off Windows. One powershell.exe child at
most runs the embedded script below and prints one UTF-8 JSON line per event:
  {"event":"listening"} {"event":"final","text":...}
  {"event":"error","code":...,"message":...} {"event":"done"}

start/poll/stop return the /api/dictate response dicts (see serve.py). The mic
must never stay hot, so the child ends on: stop, a new start, POLL_TIMEOUT
without a poll, MAX_SECONDS in total, shutdown(), and - without any help from
this process - on EOF of its stdin or the exit of its parent (os._exit, crash).

Nothing a client sends reaches the script: the language goes through a
whitelist and travels in an environment variable.

Tests: set CHILD_COMMAND to an argv list to run a fake child instead of
PowerShell; the timing constants are module globals read at call time.
"""
from __future__ import annotations

import atexit
import base64
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time

CHILD_COMMAND = None    # tests: argv list that replaces the PowerShell child
POLL_TIMEOUT = 30.0     # seconds without a poll before the child is ended;
                        # browsers throttle tab timers to ~1/min in background
                        # tabs, so 10s killed a session on a mere tab switch
END_RETRIES = 5         # extra _end() rounds the watchdog makes when the
                        # child survives kill()+wait() (worst case ~4s each)
MAX_SECONDS = 300.0     # hard cap for one session
START_TIMEOUT = 25.0    # the child must be listening by then
STOP_GRACE = 2.5        # stop: time to hand over the last utterance
QUIT_GRACE = 0.7        # stdin closed: time to exit before it is killed
_TICK = 0.2

_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$out = [Console]::OpenStandardOutput()
$utf8 = New-Object System.Text.UTF8Encoding($false)
function Emit($h) {
  $b = $utf8.GetBytes((ConvertTo-Json $h -Compress) + "`n")
  $out.Write($b, 0, $b.Length); $out.Flush()
}
$script:quit = $false; $script:stop = $false
$clock = [Diagnostics.Stopwatch]::StartNew()
$limit = [double]::Parse($env:GODGPT_WS_LIMIT, [Globalization.CultureInfo]::InvariantCulture)
$parent = $null
try { $parent = [Diagnostics.Process]::GetProcessById([int]$env:GODGPT_WS_PARENT) } catch { $script:quit = $true }
$stdin = [Console]::OpenStandardInput()
$buf = New-Object byte[] 64
$script:rd = $stdin.ReadAsync($buf, 0, 64)
function Check-Control {
  if ($script:rd.IsCompleted) {
    $n = 0
    try { $n = $script:rd.Result } catch { }
    if ($n -le 0) { $script:quit = $true }
    else { $script:stop = $true; $script:rd = $stdin.ReadAsync($buf, 0, 64) }
  }
  if ($clock.Elapsed.TotalSeconds -gt $limit) { $script:quit = $true }
  if ($parent -and $parent.HasExited) { $script:quit = $true }
}
$rec = $null
try {
  Add-Type -AssemblyName System.Runtime.WindowsRuntime
  $null = [Windows.Media.SpeechRecognition.SpeechRecognizer, Windows.Media.SpeechRecognition, ContentType = WindowsRuntime]
  $null = [Windows.Globalization.Language, Windows.Globalization, ContentType = WindowsRuntime]
  $asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' } | Select-Object -First 1
  function To-Task($op, $type) { $asTask.MakeGenericMethod($type).Invoke($null, @($op)) }

  if ($env:GODGPT_WS_LANG) {
    $lang = New-Object Windows.Globalization.Language($env:GODGPT_WS_LANG)
    $rec = New-Object Windows.Media.SpeechRecognition.SpeechRecognizer($lang)
  } else {
    $rec = New-Object Windows.Media.SpeechRecognition.SpeechRecognizer
  }
  $t = To-Task ($rec.CompileConstraintsAsync()) ([Windows.Media.SpeechRecognition.SpeechRecognitionCompilationResult])
  while (-not $t.IsCompleted -and -not $script:quit -and -not $script:stop) {
    Start-Sleep -Milliseconds 50; Check-Control
  }
  $ready = $false
  if (-not $script:quit -and -not $script:stop) {
    $st = [string]$t.GetAwaiter().GetResult().Status
    if ($st -eq 'Success') { $ready = $true }
    else { Emit @{ event = 'error'; code = $st; message = 'dictation constraints did not compile' } }
  }
  if ($ready -and $env:GODGPT_WS_CHECK -eq '1') {
    # self-check: everything up to, but never including, the microphone
    Emit @{ event = 'compiled'; lang = $rec.CurrentLanguage.LanguageTag }
    $ready = $false
  }
  $said = $false; $bad = 0
  while ($ready -and -not $script:quit -and -not $script:stop) {
    $t = To-Task ($rec.RecognizeAsync()) ([Windows.Media.SpeechRecognition.SpeechRecognitionResult])
    $turn = [Diagnostics.Stopwatch]::StartNew()
    $stopAt = $null
    while (-not $t.IsCompleted) {
      Start-Sleep -Milliseconds 50
      Check-Control
      if ($script:quit) { break }
      if (-not $said -and -not $t.IsCompleted -and
          ([string]$rec.State -ne 'Idle' -or $turn.ElapsedMilliseconds -gt 700)) {
        $said = $true; Emit @{ event = 'listening' }
      }
      if ($script:stop) {
        if ($null -eq $stopAt) {
          $stopAt = $clock.ElapsedMilliseconds + 2000
          try { $null = $rec.StopRecognitionAsync() } catch { }
        } elseif ($clock.ElapsedMilliseconds -gt $stopAt) { break }
      }
    }
    if ($script:quit -or -not $t.IsCompleted) { break }
    $r = $t.GetAwaiter().GetResult()
    $st = [string]$r.Status
    if ($st -eq 'Success') {
      $bad = 0
      if ($r.Text -and [string]$r.Confidence -ne 'Rejected') { Emit @{ event = 'final'; text = [string]$r.Text } }
    } elseif ($st -eq 'TimeoutExceeded') {
      $bad = 0
    } elseif (-not $script:stop) {
      $bad++
      if ($bad -ge 5 -or $st -eq 'MicrophoneUnavailable' -or $st -eq 'TopicLanguageNotSupported') {
        Emit @{ event = 'error'; code = $st; message = 'speech recognition failed' }
        break
      }
      Start-Sleep -Milliseconds 200
    }
  }
  Emit @{ event = 'done' }
} catch {
  $e = $_.Exception
  while ($e.InnerException) { $e = $e.InnerException }
  try { Emit @{ event = 'error'; code = ('0x{0:X8}' -f $e.HResult); message = [string]$e.Message } } catch { }
} finally {
  if ($rec) { try { $rec.Dispose() } catch { } }
}
# not [Environment]::Exit: its teardown takes 2 s, and the recognizer is closed
[Diagnostics.Process]::GetCurrentProcess().Kill()
'''

_PRIVACY = ("Windows online speech recognition is off: turn it on in Settings > "
            "Privacy & security > Speech, then try again")
_MIC_DENIED = ("Windows blocks the microphone for desktop apps: in Settings > Privacy & "
               "security > Microphone turn on 'Microphone access' and 'Let desktop apps "
               "access your microphone'")
_NO_MIC = ("no working microphone: connect one, or choose it in Settings > System > "
           "Sound > Input")
_NO_LANG = ("Windows has no speech recognition for this language: add its speech pack in "
            "Settings > Time & language > Language & region")
_ERRORS = {
    "0x80045509": _PRIVACY,         # speech privacy policy not accepted
    "0x80070005": _MIC_DENIED,      # E_ACCESSDENIED
    "0xC00DABE0": _NO_MIC,          # MF_E_NO_CAPTURE_DEVICES_AVAILABLE
    "MicrophoneUnavailable": _NO_MIC,
    "TopicLanguageNotSupported": _NO_LANG,
    "GrammarLanguageMismatch": _NO_LANG,
    "0x800455BC": _NO_LANG,         # SPERR language not supported
    "NetworkFailure": "Windows speech recognition could not reach its online service: "
                      "check the internet connection",
}

_lock = threading.RLock()        # guards _current and every session field
_start_lock = threading.Lock()   # one start/shutdown at a time: never two children
_current = None
_atexit_done = False


class _Session:
    def __init__(self, lang: str):
        self.id = secrets.token_urlsafe(12)
        self.lang = lang
        self.state = "starting"
        self.error = ""
        self.texts: list = []
        self.stopping = False
        self.started = self.last_poll = time.monotonic()
        self.proc = None
        self.reader = None

    def active(self) -> bool:
        return self.state in ("starting", "listening")

    def take(self) -> str:
        text = " ".join(self.texts)
        self.texts.clear()
        return text


def _powershell() -> str:
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    return os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")


def available() -> bool:
    """This PC can run the recognizer (Windows 10+ with Windows PowerShell).
    Says nothing about privacy settings: those surface as a session error."""
    if CHILD_COMMAND:
        return True
    if os.name != "nt":
        return False
    return sys.getwindowsversion().major >= 10 and os.path.isfile(_powershell())


def _map_lang(language):
    """Client language -> BCP-47 tag, '' = system speech language, None = refused."""
    s = str(language or "").strip().lower()
    if not s:
        return ""
    for short, tag in (("it", "it-IT"), ("en", "en-US")):
        if re.fullmatch(short + r"([-_][a-z0-9_-]*)?", s):
            return tag
    return None


def _command() -> list:
    if CHILD_COMMAND:
        return list(CHILD_COMMAND)
    enc = base64.b64encode(_SCRIPT.encode("utf-16-le")).decode("ascii")
    return [_powershell(), "-NoLogo", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc]


def _spawn(lang: str, check: bool = False):
    env = dict(os.environ, GODGPT_WS_LANG=lang, GODGPT_WS_PARENT=str(os.getpid()),
               GODGPT_WS_LIMIT=str(float(MAX_SECONDS)), GODGPT_WS_CHECK="1" if check else "")
    return subprocess.Popen(_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env=env,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _readable(code: str, message: str) -> str:
    known = _ERRORS.get(code)
    if known:
        return known
    if "privacy" in message.lower():
        return _PRIVACY
    message = " ".join(message.split())[:300] or "unknown error"
    return f"Windows speech recognition failed: {message}" + (f" ({code})" if code else "")


def _read(s: _Session) -> None:
    """Reader thread: the child's events until its stdout closes."""
    try:
        for raw in s.proc.stdout:
            try:
                ev = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            kind = ev.get("event")
            with _lock:
                if kind == "listening" and s.state == "starting":
                    s.state = "listening"
                elif kind == "final":
                    text = str(ev.get("text") or "").strip()
                    if text:
                        s.texts.append(text)
                elif kind == "error" and s.active():
                    code = str(ev.get("code") or "")
                    if s.stopping and code not in _ERRORS:
                        s.state = "done"     # the stop itself aborted the recognizer
                    else:
                        s.state = "error"
                        s.error = _readable(code, str(ev.get("message") or ""))
                elif kind == "done" and s.active():
                    s.state = "done"
    except (OSError, ValueError):
        pass
    _end(s)
    with _lock:
        if s.active():
            if s.stopping:
                s.state = "done"
            else:
                s.state = "error"
                s.error = ("the Windows speech helper ended unexpectedly "
                           f"(exit code {s.proc.poll()})")


def _end(s: _Session) -> bool:
    """End the child for certain: close its stdin (it quits and releases the
    mic by itself), then kill it. True = it is gone. Safe to call repeatedly."""
    p = s.proc
    if p is None:
        return True
    try:
        p.stdin.close()
    except (OSError, ValueError):
        pass
    try:
        p.wait(QUIT_GRACE)
        return True
    except subprocess.TimeoutExpired:
        pass
    try:
        p.kill()
    except OSError:
        pass
    try:
        p.wait(3)
    except subprocess.TimeoutExpired:
        return False
    return True


def _ask_stop(s: _Session) -> None:
    """Ask the child to finish the utterance it is hearing and quit."""
    with _lock:
        s.stopping = True
    try:
        s.proc.stdin.write(b"stop\n")
        s.proc.stdin.flush()
    except (OSError, ValueError):
        pass


def _watch(s: _Session) -> None:
    """Watchdog thread: enforces the poll timeout and the total cap."""
    asked = False
    ends = 0
    while s.proc.poll() is None:
        now = time.monotonic()
        with _lock:
            idle = now - s.last_poll
            stuck = s.state == "starting" and now - s.started > START_TIMEOUT
            if stuck:
                s.state = "error"
                s.error = "Windows speech recognition did not start in time"
        age = now - s.started
        if stuck or idle > POLL_TIMEOUT or age > MAX_SECONDS:
            with _lock:
                s.stopping = True
            if _end(s):
                return
            # kill()+wait() did not take: a child holding the mic must not be
            # orphaned unwatched, so stay and re-end every tick (start()
            # refuses while this goes on, exactly like its _end False case)
            ends += 1
            if ends >= END_RETRIES:
                print("winspeech: dictation child survived every kill attempt;"
                      " it should still exit when this process does",
                      file=sys.stderr)
                return
            time.sleep(_TICK)
            continue
        if not asked and age > MAX_SECONDS - STOP_GRACE:
            asked = True
            _ask_stop(s)     # the last words still make it before the cap
        time.sleep(_TICK)


def start(lang="") -> dict:
    """Open a session (replacing any other): {ok, id, lang} or {ok: False, error}.
    lang in the answer is the BCP-47 tag in use, '' = the system speech language."""
    global _current, _atexit_done
    tag = _map_lang(lang)
    if tag is None:
        return {"ok": False, "error": "unsupported dictation language (use it, en or empty)"}
    if not available():
        return {"ok": False, "error": "Windows speech recognition is not available on this PC"}
    with _start_lock:
        with _lock:
            old, _current = _current, None
            if old is not None:
                old.stopping = True
        if old is not None and not _end(old):
            with _lock:
                _current = old
            return {"ok": False, "error": "the previous dictation is still closing: try again"}
        s = _Session(tag)
        try:
            s.proc = _spawn(tag)
        except OSError as e:
            return {"ok": False, "error": f"could not start Windows speech recognition: {e}"}
        if not _atexit_done:
            _atexit_done = True
            atexit.register(shutdown)
        with _lock:
            _current = s
        s.reader = threading.Thread(target=_read, args=(s,), daemon=True, name="winspeech-read")
        s.reader.start()
        threading.Thread(target=_watch, args=(s,), daemon=True, name="winspeech-watch").start()
    return {"ok": True, "id": s.id, "lang": tag}


def _find(sid):
    s = _current
    return s if s is not None and s.id == str(sid or "") else None


def poll(sid) -> dict:
    """State plus the final text heard since the last poll."""
    with _lock:
        s = _find(sid)
        if s is None:
            return {"ok": False, "error": "no such dictation session"}
        s.last_poll = time.monotonic()
        res = {"ok": True, "state": s.state, "text": s.take()}
        if s.error:
            res["error"] = s.error
        return res


def stop(sid) -> dict:
    """End the session and hand over what is left. The child is gone on return."""
    with _lock:
        s = _find(sid)
        if s is None:
            return {"ok": False, "error": "no such dictation session"}
        s.last_poll = time.monotonic()
    if s.proc.poll() is None:
        _ask_stop(s)
        try:
            s.proc.wait(STOP_GRACE)
        except subprocess.TimeoutExpired:
            pass
    _end(s)
    if s.reader is not None:
        s.reader.join(2)     # its last lines are in s.texts now
    with _lock:
        if s.state == "error":     # it had failed: the user must still learn why
            return {"ok": True, "state": "error", "text": s.take(), "error": s.error}
        s.state = "done"
        return {"ok": True, "state": "done", "text": s.take()}


def shutdown() -> None:
    """Server exit: end the child, forget the session. A later start works."""
    global _current
    with _start_lock:
        with _lock:
            s, _current = _current, None
            if s is not None:
                s.stopping = True
        if s is not None:
            _end(s)
