"""Speech-to-text chain for dictation: endpoint -> local whisper -> Groq.

transcribe() is the single entry point (POST /api/transcribe and the audio
attachment branch in serve.py). Tries, in order: cfg.audio_transcription (any
OpenAI-compatible /v1/audio/transcriptions server, via media.transcribe_audio),
then a local faster-whisper model (cfg.stt) — the default backend, so a take
stays on this machine. The Groq leg (free_keys.groq or GROQ_API_KEY,
whisper-large-v3-turbo) is OFF unless cfg.stt sets "groq": true: holding a key
is not consent to upload the user's voice. Stdlib-only at import time —
faster_whisper is imported lazily so machines without it never pay at startup.
"""
from __future__ import annotations

import io
import json
import os
import re
import threading
import urllib.error
import urllib.request

# module-level so the selftest can point the Groq leg at a mock server
GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_MODEL = "whisper-large-v3-turbo"   # retried once with the base name below

_models: dict = {}          # model name -> WhisperModel (local, lazily loaded)
_models_lock = threading.Lock()

# detected language of the last local transcription ({lang, prob}) — the
# /api/transcribe handler returns it so the client can pin it for the rest of
# the take (short 4 s slices make whisper's auto-detect flip languages)
last_info: dict = {}


def _sanitize_name(name: str) -> str:
    # strip path separators AND CR/LF: a client-supplied filename with \r\n
    # would inject extra headers/MIME parts into the multipart request that
    # carries the api key (same guard as media.transcribe_audio)
    return re.sub(r"[\r\n/\\]", "_", str(name or "audio"))[:120] or "audio"


def _sanitize_mime(mime: str) -> str:
    # the mime arrives straight from the client's request body; only token
    # characters may reach the multipart Content-Type header
    m = re.sub(r"[^A-Za-z0-9.+-/]", "", str(mime or "").split(";")[0].strip())
    return m if "/" in m else "application/octet-stream"


# Whisper's signature hallucinations on silence or near-silence: a dictation
# slice cut at a pause comes back as one of these canned sentences ("Thank
# you." from local faster-whisper, "Thanks for watching." from whisper-1), so
# every take ends with a polite word the user never spoke. When a slice's
# WHOLE text is one of them it heard nothing; a real sentence that merely
# contains the phrase ("call john, thank you.") is kept.
_NOISE = {
    "thank you", "thanks", "thank you so much", "thank you very much",
    "thanks a lot", "thanks everyone", "thank you everyone", "thank you all",
    "thanks for watching", "thank you for watching",
    "thanks for listening", "thank you for listening",
    "thank you for your attention", "thank you for your time",
    "you're welcome", "you are welcome",
    "goodbye", "bye bye", "see you", "see you soon", "see you next time",
    "grazie", "grazie mille", "grazie a tutti", "grazie per l'ascolto",
    "grazie per avermi ascoltato", "prego", "a presto", "arrivederci",
}


def strip_hallucination(text: str) -> str:
    """`text` with every all-noise sentence removed; "" when nothing real was
    heard. Sentence-level only, so mid-sentence "thanks" survives."""
    if not text:
        return text
    out = []
    for sent in re.split(r"(?<=[.!?])\s+", str(text).strip()):
        norm = re.sub(r"[^a-z0-9' ]+", " ", sent.lower())
        norm = re.sub(r"\s+", " ", norm).strip()
        if not norm or norm in _NOISE:
            continue
        out.append(sent.strip())
    return " ".join(out).strip()


def _multipart(data: bytes, name: str, mime: str, fields: dict) -> tuple[str, bytes]:
    """(boundary, body) for an OpenAI-style /audio/transcriptions POST with
    the file part carrying the REAL content type (built by hand like
    media.py:57-84 — stdlib urllib has no multipart encoder)."""
    boundary = "godgpt-stt-boundary"
    fn = _sanitize_name(name)
    ct = _sanitize_mime(mime)
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"{fn}\"\r\nContent-Type: {ct}\r\n\r\n").encode("utf-8")
    body += data
    # RFC 2046: the CRLF before a boundary belongs to the delimiter, not the
    # part. A trailing \r\n after each field value therefore lands INSIDE the
    # value — Groq then 404s the model "whisper-large-v3-turbo\r\n". The next
    # part's leading \r\n (or the closing delimiter's) is the part terminator.
    for k, v in fields.items():
        body += (f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n"
                 f"{v}").encode("utf-8")
    body += f"\r\n--{boundary}--\r\n".encode("utf-8")
    return boundary, body


def _post_json(url: str, boundary: str, body: bytes, key: str) -> str:
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    # Groq sits behind Cloudflare, which answers HTTP 403 ("error code: 1010")
    # to urllib's default "Python-urllib/3.x" agent — a generic agent passes.
    req.add_header("User-Agent", "godgpt/1.0 (+https://github.com/sergioparadiso/GodGPT-2.0)")
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    with urllib.request.urlopen(req, timeout=90) as r:
        return str(json.loads(r.read().decode("utf-8", "replace")).get("text") or "").strip()


def _groq(data: bytes, mime: str, name: str, key: str, cfg,
          lang: str | None = None,
          context: str | None = None) -> tuple[str | None, str | None]:
    """Groq's OpenAI-compatible endpoint (free tier). Returns (text, err)."""
    stt = getattr(cfg, "stt", None) or {}
    fields = {"model": GROQ_MODEL}
    lang = str(lang or stt.get("language") or "").strip()
    if lang:
        fields["language"] = lang
    if context:
        fields["prompt"] = context   # OpenAI-style continuation hint
    boundary, body = _multipart(data, name, mime, fields)
    try:
        return _post_json(GROQ_URL, boundary, body, key), None
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        # a 4xx naming the model: the deployment may not carry the -turbo
        # checkpoint yet — retry once with the plain name
        if 400 <= e.code < 500 and re.search(r"\bmodel\b|\bname\b", detail, re.I):
            fields["model"] = "whisper-large-v3"
            boundary, body = _multipart(data, name, mime, fields)
            try:
                return _post_json(GROQ_URL, boundary, body, key), None
            except Exception as e2:
                return None, f"groq retry: {e2}"
        return None, f"groq HTTP {e.code}"
    except Exception as e:
        return None, f"groq: {e}"


def _local(data: bytes, cfg, lang: str | None = None,
           context: str | None = None) -> tuple[str | None, str | None]:
    """faster-whisper on this machine. Returns (text, err); ImportError ->
    skip note so the caller reports 'no speech backend' instead of crashing."""
    global last_info
    stt = getattr(cfg, "stt", None) or {}
    model = str(stt.get("model") or "base").strip()
    lang = str(lang or stt.get("language") or "").strip() or None
    try:
        from faster_whisper import WhisperModel      # optional dependency
    except ImportError:
        return None, "faster-whisper not installed"
    try:
        with _models_lock:    # one loaded model per name; loading is slow and not thread-safe
            wm = _models.get(model)
            if wm is None:
                wm = WhisperModel(model, device=str(stt.get("device") or "cpu"),
                                  compute_type=str(stt.get("compute_type") or "int8"))
                _models[model] = wm
        segments, info = wm.transcribe(io.BytesIO(data),
                                       language=lang,
                                       initial_prompt=context or None,
                                       vad_filter=True)
        # a segment whisper marks no-speech is its hallucination on a silent
        # stretch (the "Thank you." on a pause): keep only real segments
        def _real(s):
            if not (s.text and s.text.strip()):
                return False
            nsp = float(getattr(s, "no_speech_prob", 0.0) or 0.0)
            alp = float(getattr(s, "avg_logprob", 0.0) or 0.0)
            return not (nsp > 0.6 and alp < -0.8)
        txt = " ".join(s.text.strip() for s in segments if _real(s)).strip()
        last_info = {"lang": str(getattr(info, "language", "") or ""),
                     "prob": round(float(getattr(info, "language_probability", 0.0) or 0.0), 3)}
        return txt, None      # "" = it ran and heard no speech, which is not a failure
    except Exception as e:
        return None, f"local whisper: {e}"


def transcribe(data: bytes, mime: str, name: str, cfg,
               lang: str | None = None,
               prefer: str | None = None,
               context: str | None = None) -> tuple[str | None, str | None, str | None]:
    """(text, backend, err): backend is "endpoint" | "groq" | "local" for the
    leg that produced the text, or (None, None, reason) when nothing worked.
    text "" means a backend ran and heard no speech (a pause in live dictation).
    lang pins the spoken language (BCP-47 short code); empty = auto-detect.
    prefer routes one request: "local" = never leave this machine, "groq" =
    cloud first then local (an explicit pick from the dictation UI is the
    user's consent for this take; the config gate stays for everyone else)."""
    errs = []
    lang = str(lang or "").strip() or None
    prefer = str(prefer or "").strip().lower() or None
    # carry-over: the tail of what this take already heard. Whisper continues
    # the sentence from it instead of treating every 4 s slice as a new one ?
    # that is what stops the mid-sentence periods, the repeated words at the
    # seams and a share of the mishearings.
    carry = re.sub(r"\s+", " ", str(context or "")).strip()[:240] or None
    stt = getattr(cfg, "stt", None) or {}
    key = (getattr(cfg, "free_keys", None) or {}).get("groq") or os.environ.get("GROQ_API_KEY")

    def try_groq() -> tuple[str | None, str | None, bool]:
        nonlocal errs
        if not key:
            return None, None, False
        txt, err = _groq(data, mime, name, str(key), cfg, lang=lang, context=carry)
        if txt is not None:
            return strip_hallucination(txt), "groq", True
        errs.append(err or "groq failed")
        return None, None, False

    def try_local() -> tuple[str | None, str | None, bool]:
        if not (stt.get("enabled", True) and
                str(stt.get("model") or "base").strip().lower() not in ("off", "none", "")):
            return None, None, False
        txt, err = _local(data, cfg, lang=lang, context=carry)
        if txt is not None:
            return strip_hallucination(txt), "local", True
        errs.append(err or "local whisper produced no text")
        return None, None, False

    if prefer == "groq":
        txt, backend, done = try_groq()
        if done:
            return txt, backend, None
        txt, backend, done = try_local()      # no key / cloud down: still deliver
        if done:
            return txt, backend, None
        reason = "groq unavailable (no key or request failed) and local whisper produced no text"
        if errs:
            reason += " (tried: " + "; ".join(errs) + ")"
        return None, None, reason
    if prefer == "local":
        txt, backend, done = try_local()
        if done:
            return txt, backend, None
        reason = "local whisper produced no text"
        if errs:
            reason += " (tried: " + "; ".join(errs) + ")"
        return None, None, reason

    at = getattr(cfg, "audio_transcription", None) or {}
    if str(at.get("base_url") or "").strip():
        from . import media
        try:
            txt = media.transcribe_audio(data, name, cfg, lang=lang, prompt=carry)
        except Exception as e:
            txt, err = None, f"endpoint: {e}"
            errs.append(err)
        if txt is not None:      # "" = it answered and heard no speech
            return strip_hallucination(txt), "endpoint", None
        if not errs:
            errs.append("audio_transcription endpoint failed")
    txt, backend, done = try_local()
    if done:
        return txt, backend, None
    # The server leg is opt-in: a groq key sitting in the config is not consent
    # to send the user's voice to someone else's API. stt {"groq": true} arms it.
    if stt.get("groq"):
        txt, backend, done = try_groq()
        if done:
            return txt, backend, None
    reason = ("no speech backend: pip install faster-whisper (local, default), "
              "or set audio_transcription, or stt {\"groq\": true} with a key")
    if errs:
        reason += " (tried: " + "; ".join(errs) + ")"
    return None, None, reason
