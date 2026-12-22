"""Media helpers: detect, encode and (best effort) shrink images for the chat."""
from __future__ import annotations

import base64
import re
from pathlib import Path

MIME_BY_EXT = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".bmp": "image/bmp",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4", ".ogg": "audio/ogg", ".flac": "audio/flac",
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime", ".mkv": "video/x-matroska",
}
_SNIFF = [
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
]

MAX_IMAGE_EDGE = 1568     # most vision encoders cap around here
MAX_IMAGE_BYTES = 4_000_000
# image mimes we accept from CLIENT-supplied media (data URLs). A junk mime
# (or one with a comma) would poison llm.py's first-comma data URL split.
IMG_MIME_ALLOW = ("image/png", "image/jpeg", "image/gif", "image/webp")


def kind_of(path: Path | str) -> str:
    """'image' | 'audio' | 'video' | 'other' — sniff first, extension fallback."""
    p = Path(path)
    try:
        head = p.open("rb").read(16)
    except OSError:
        head = b""
    for sig, mime in _SNIFF:
        if head.startswith(sig):
            return mime.split("/")[0]
    if head[0:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image"
    mime = MIME_BY_EXT.get(p.suffix.lower(), "")
    return mime.split("/")[0] if mime else "other"


def sniff_mime(path: Path) -> str:
    try:
        head = path.open("rb").read(16)
    except OSError:
        head = b""
    for sig, mime in _SNIFF:
        if head.startswith(sig):
            return mime
    if head[0:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return MIME_BY_EXT.get(path.suffix.lower(), "application/octet-stream")


def transcribe_audio(data: bytes, name: str, cfg, lang: str | None = None,
                     prompt: str | None = None) -> str | None:
    """Transcribe audio bytes with an OpenAI-compatible speech endpoint
    (cfg.audio_transcription = {base_url, api_key, model}). Returns the text,
    "" when the endpoint answered but heard no speech, or None when
    unconfigured/failed — the caller keeps the stub note.
    lang (BCP-47 short code) pins the spoken language when the caller knows it."""
    at = getattr(cfg, "audio_transcription", None) or {}
    base = str(at.get("base_url") or "").rstrip("/")
    if not base:
        return None
    url = (base if base.endswith("/v1") else base + "/v1") + "/audio/transcriptions"
    boundary = "godgpt-audio-boundary"
    # strip path separators AND CR/LF: a client-supplied filename with \r\n
    # would inject extra headers/MIME parts into the multipart request that
    # carries the endpoint's api_key
    fn = re.sub(r"[\r\n/\\]", "_", str(name or "audio"))[:120] or "audio"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{fn}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode("utf-8")
    # RFC 2046: the CRLF before a boundary belongs to the delimiter, so each
    # field value must NOT end with \r\n — the next part's (or the closing
    # delimiter's) leading CRLF terminates it. A trailing \r\n here would land
    # inside the value: endpoints then see model "whisper-1\r\n".
    body += data + f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n{at.get('model', 'whisper-1')}".encode("utf-8")
    lang = re.sub(r"[^A-Za-z0-9_-]", "", str(lang or ""))[:16]
    if lang:
        body += f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"language\"\r\n\r\n{lang}".encode("utf-8")
    prompt = re.sub(r"\s+", " ", str(prompt or "")).strip()[:240]
    if prompt:
        body += f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"prompt\"\r\n\r\n{prompt}".encode("utf-8")
    body += f"\r\n--{boundary}--\r\n".encode("utf-8")
    try:
        import json as _json
        import urllib.request
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
        if at.get("api_key"):
            req.add_header("Authorization", f"Bearer {at['api_key']}")
        with urllib.request.urlopen(req, timeout=120) as r:
            txt = _json.loads(r.read().decode("utf-8", "replace"))["text"]
        if not isinstance(txt, str):
            return None     # malformed answer: a failure, not silence
        # whisper answers silence with "Thank you." — the CLI /audio attach
        # path must not feed that to the model either (lazy import: stt
        # imports media lazily too, so no import cycle)
        from .stt import strip_hallucination
        return strip_hallucination(txt.strip())
    except Exception:
        return None


def sanitize_image_mime(mime: str, ext: str = "") -> str:
    """Allowlisted image mime for client-supplied data: keep it only if it is
    exactly one of IMG_MIME_ALLOW, otherwise fall back to the extension's
    mapping (if allowlisted) or image/png. Never returns client junk."""
    mime = str(mime or "").lower().strip()
    if mime in IMG_MIME_ALLOW:
        return mime
    mapped = MIME_BY_EXT.get(str(ext or "").lower(), "")
    return mapped if mapped in IMG_MIME_ALLOW else "image/png"


def shrink_image(data: bytes, max_edge: int = MAX_IMAGE_EDGE):
    """(mime, bytes) of `data` re-encoded to fit the attachment limits, or None
    when Pillow is missing or cannot read it. PNG is kept while it fits (text
    stays sharp), JPEG otherwise."""
    try:
        from io import BytesIO
        from PIL import Image, ImageOps         # optional dependency
        with Image.open(BytesIO(data)) as im:
            im.load()
            # honour the EXIF orientation flag BEFORE resizing: the re-encode
            # below drops EXIF, so portrait phone photos would arrive sideways
            photo = im.format == "JPEG"
            im = ImageOps.exif_transpose(im) or im
            if max(im.size) > max_edge:
                r = max_edge / float(max(im.size))
                im = im.convert("RGBA" if im.mode in ("P", "LA", "PA") else im.mode)
                im = im.resize((max(1, int(im.width * r)), max(1, int(im.height * r))))
            if not photo:
                buf = BytesIO()
                im.save(buf, "PNG", optimize=True)
                if buf.tell() <= MAX_IMAGE_BYTES:
                    return "image/png", buf.getvalue()
            buf = BytesIO()
            im.convert("RGB").save(buf, "JPEG", quality=85)
            return "image/jpeg", buf.getvalue()
    except Exception:
        return None


def compress_image(path: Path, max_edge: int = MAX_IMAGE_EDGE):
    """Returns (mime, bytes). Uses Pillow if installed and the file is big;
    otherwise passes the file through unchanged."""
    mime = sniff_mime(path)
    # stat FIRST: a 1.5 GB attach must never be read into RAM whole just to
    # discover it is oversize. When Pillow is available, downscale instead of
    # reading; when it is not, refuse before read_bytes().
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    if size > MAX_IMAGE_BYTES:
        try:
            from PIL import Image  # noqa: F401  (optional dependency)
        except ImportError:
            raise ValueError(f"image too large to attach ({size // 1_000_000} MB > "
                             f"{MAX_IMAGE_BYTES // 1_000_000} MB limit) and Pillow is not "
                             f"installed to shrink it — convert it to jpg/png first")
    data = path.read_bytes()
    if mime == "image/bmp":             # no vision endpoint takes BMP
        return shrink_image(data, max_edge) or (mime, data)
    if mime != "image/png" and mime != "image/jpeg" and mime != "image/webp":
        return mime, data
    if max(len(data), 0) <= MAX_IMAGE_BYTES:
        small = True
    else:
        small = False
    try:
        from PIL import Image  # optional dependency
    except ImportError:
        Image = None
    if Image is None:
        return mime, data
    if small and max_edge >= MAX_IMAGE_EDGE and len(data) <= MAX_IMAGE_BYTES and mime in ("image/jpeg", "image/png"):
        # cheap edge check
        try:
            with Image.open(path) as im:
                if max(im.size) <= max_edge:
                    return mime, data
        except Exception:
            return mime, data
    try:
        from io import BytesIO
        with Image.open(path) as im:
            im.load()
            # honour the EXIF orientation flag BEFORE resizing: the re-encode
            # below drops EXIF, so portrait phone photos would arrive sideways
            try:
                from PIL import ImageOps
                im = ImageOps.exif_transpose(im) or im
            except Exception:
                pass
            if max(im.size) > max_edge:
                r = max_edge / float(max(im.size))
                im = im.resize((max(1, int(im.width * r)), max(1, int(im.height * r))))
            if im.mode in ("RGBA", "P", "LA") and mime == "image/png":
                buf = BytesIO()
                im.save(buf, "PNG", optimize=True)
                if buf.tell() <= MAX_IMAGE_BYTES:
                    return "image/png", buf.getvalue()
                im = im.convert("RGB")
            elif im.mode not in ("RGB",):
                im = im.convert("RGB")
            buf = BytesIO()
            im.save(buf, "JPEG", quality=85)
            return "image/jpeg", buf.getvalue()
    except Exception:
        return mime, data


def image_part(path: Path | str, max_edge: int = MAX_IMAGE_EDGE) -> dict:
    """An image content part for the message history (base64 data URL)."""
    p = Path(path)
    mime, data = compress_image(p, max_edge)
    if len(data) > MAX_IMAGE_BYTES:
        # compress_image is best-effort (gif/bmp pass through, Pillow-less
        # installs too): a 1.5 GB attach must not base64-encode into history
        # and OOM the process. Refuse instead.
        raise ValueError(f"image too large to attach ({len(data) // 1_000_000} MB "
                         f"after best-effort shrink; limit {MAX_IMAGE_BYTES // 1_000_000} MB) — "
                         f"convert it to jpg/png or crop it first")
    b64 = base64.b64encode(data).decode("ascii")
    return {"type": "image", "data_url": f"data:{mime};base64,{b64}", "name": p.name, "bytes": len(data)}


MAX_VIDEO_BYTES = 64_000_000
VIDEO_FRAME_MAX = 4           # frames per attached video; more floods history
VIDEO_BUDGET_S = 120          # wall-clock cap for one video_parts call: ffmpeg
                              # extract + frames + stt must not blow worker timeouts


def video_parts(raw: bytes, name: str, cfg=None) -> list:
    """Video -> message parts: up to VIDEO_FRAME_MAX stills (ffmpeg, evenly
    spaced) + a transcription of its audio track when one is present.
    No ffmpeg (or a corrupt file) -> a single text note, never an exception."""
    import shutil
    import subprocess
    import tempfile
    import time

    def note(msg):
        return [{"type": "text", "text": f"[video {name} — {msg}]"}]

    t0 = time.monotonic()

    def over_budget():
        # worst case is minutes of synchronous ffmpeg + stt; cap it so a
        # worker/HTTP timeout cannot fire mid-call
        return time.monotonic() - t0 >= VIDEO_BUDGET_S

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return note("ffmpeg not installed — frames could not be extracted")
    try:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / ("src" + (Path(name).suffix or ".mp4"))
            src.write_bytes(raw)
            frames = []
            # duration first: space frames evenly instead of grabbing the head
            dur = 0.0
            try:
                out = subprocess.run(
                    [ffmpeg, "-i", str(src), "-hide_banner"], capture_output=True,
                    text=True, timeout=30).stderr
                import re as _re
                m = _re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", out)
                if m:
                    dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
            except Exception:
                pass
            truncated = False
            for i in range(VIDEO_FRAME_MAX):
                if over_budget():
                    truncated = True
                    break
                ts = (dur * (i + 0.5) / VIDEO_FRAME_MAX) if dur > 0 else i * 2
                dst = Path(td) / f"f{i}.jpg"
                try:
                    r = subprocess.run(
                        [ffmpeg, "-y", "-ss", str(ts), "-i", str(src),
                         "-frames:v", "1", "-vf", f"scale='min({MAX_IMAGE_EDGE},iw)':-2",
                         "-q:v", "4", str(dst)],
                        capture_output=True, timeout=60)
                except Exception:
                    continue
                if r.returncode == 0 and dst.is_file() and dst.stat().st_size:
                    frames.append(dst.read_bytes())
            parts = [{"type": "text",
                      "text": f"[video {name} — {len(frames)} frame(s) below, "
                              f"evenly spaced over {dur:.0f}s]"}] if frames else []
            for i, fb in enumerate(frames):
                parts.append({"type": "image",
                              "data_url": "data:image/jpeg;base64,"
                                          + base64.b64encode(fb).decode("ascii"),
                              "name": f"{name} frame {i + 1}"})
            if cfg is not None and not truncated and not over_budget():
                wav = Path(td) / "audio.wav"
                try:
                    r = subprocess.run(
                        [ffmpeg, "-y", "-i", str(src), "-vn", "-ac", "1",
                         "-ar", "16000", str(wav)], capture_output=True, timeout=120)
                except Exception:
                    r = None
                if r is not None and r.returncode == 0 and wav.is_file() and wav.stat().st_size > 44:
                    if over_budget():
                        truncated = True
                    else:
                        from . import stt
                        txt, _b, _e = stt.transcribe(wav.read_bytes(), "audio/wav", name, cfg)
                        if txt:
                            parts.append({"type": "text",
                                          "text": f"[transcription of video {name} audio]\n{txt}"})
            if truncated:
                parts.append({"type": "text",
                              "text": f"[video processing stopped: time budget exhausted "
                                      f"after {int(time.monotonic() - t0)}s — try a shorter clip]"})
            return parts or note("no frames extracted")
    except Exception as e:
        return note(f"frame extraction failed: {e}")


def media_note(path: Path | str, shown: bool) -> str:
    p = Path(path)
    k = kind_of(p)
    state = "attached to this message" if shown else "NOT shown to the model (no vision in prompt/text mode — set vision:true and tool_mode native)"
    return f"[{k} {p.name}, {p.stat().st_size // 1024} KB — {state}]"
