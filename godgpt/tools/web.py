"""web_fetch + web_search: read a web page / search the web as plain text.

Deliberately dumb: urllib with a timeout, a real User-Agent, a crude regex
HTML-to-text pass. No JS, no cookies, no retries — enough for docs and APIs.
"""
from __future__ import annotations

import base64
import html as _html
import re
import urllib.error
import urllib.parse
import urllib.request

from . import Tool

_TIMEOUT = 20.0
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 godgpt-web-fetch/1.0")


def _trunc(s: str, cap: int) -> str:
    if len(s) > cap:
        return s[:cap] + f"\n...[truncated, {len(s) - cap} more chars]"
    return s


def _strip_html(raw: str) -> str:
    t = re.sub(r"(?is)<(script|style|noscript|template)[^>]*>.*?</\1>", " ", raw)
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    t = _html.unescape(t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n\s*\n\s*", "\n\n", t)
    return t.strip()


def _safe_redirect(opener):
    """Refuse redirects that leave http/https: urllib's default opener happily
    follows http://evil -> file:///C:/Users/…/.env (and gopher/data variants),
    turning a fetched page into an arbitrary local-file read."""
    class _NoSchemeEscape(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            ns = newurl.split(":", 1)[0].lower() if ":" in newurl.split("/", 1)[0] else ""
            if ns not in ("http", "https"):
                raise urllib.error.URLError(f"redirect to '{ns or newurl}' refused")
            host = (urllib.parse.urlsplit(newurl).hostname or "").lower()
            if host == "169.254.169.254":
                raise urllib.error.URLError("redirect to cloud metadata refused")
            return super().redirect_request(req, fp, code, msg, headers, newurl)
    return _NoSchemeEscape


def t_fetch(args, ctx):
    url = str(args.get("url") or "").strip()
    if not url:
        return "ERROR: missing 'url'"
    scheme = url.split(":", 1)[0].lower() if ":" in url.split("/", 1)[0] else ""
    if scheme not in ("http", "https"):
        return f"ERROR: only http/https URLs are allowed (got '{scheme or url}')"
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host == "169.254.169.254":
        return "ERROR: cloud metadata endpoints are not fetchable"
    try:
        max_bytes = int(args.get("max_bytes") or 20000)
    except (TypeError, ValueError):
        max_bytes = 20000
    max_bytes = min(max(500, max_bytes), 200_000)
    interrupt = getattr(ctx, "interrupt", None)
    if interrupt is not None and interrupt.is_set():
        return "[stopped by user] (fetch not started)"
    req = urllib.request.Request(url, headers={"User-Agent": _UA,
                                               "Accept": "text/html,text/plain,*/*"})
    opener = urllib.request.build_opener(_safe_redirect(None))
    try:
        with opener.open(req, timeout=_TIMEOUT) as resp:
            ctype = resp.headers.get("Content-Type", "")
            raw = resp.read(max_bytes + 1)
            status = resp.status
    except urllib.error.HTTPError as e:
        return f"ERROR: HTTP {e.code} {e.reason} for {url}"
    except urllib.error.URLError as e:
        return f"ERROR: cannot fetch {url}: {e.reason}"
    except Exception as e:  # socket timeouts, bad gzip, protocol errors
        return f"ERROR: cannot fetch {url}: {type(e).__name__}: {e}"
    cut = len(raw) > max_bytes
    text = raw[:max_bytes].decode("utf-8", "replace")
    if "html" in ctype.lower() or text.lstrip()[:200].lower().startswith(("<!doctype html", "<html")):
        text = _strip_html(text)
    out = f"{status} {url}\n" + _trunc(text, max_bytes)
    if cut:
        out += f"\n(note: page cut at {max_bytes} bytes; pass a larger max_bytes= for more)"
    return out


def _bing_unwrap(href: str) -> str:
    """Bing wraps result URLs as /ck/a?...&u=a1<base64>&... — decode back to the real URL."""
    href = _html.unescape(href)
    if not href.startswith(("http://", "https://")):
        return href
    if "/ck/a" in href:
        m = re.search(r"[?&]u=a1([^&]+)", href)
        if m:
            b64 = m.group(1)
            try:
                real = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)).decode(
                    "utf-8", "replace")
                if real.startswith(("http://", "https://")):
                    return real
            except Exception:
                pass
    return href


def _snippet(raw: str, cap: int = 220) -> str:
    t = re.sub(r"(?s)<[^>]+>", " ", raw)
    t = re.sub(r"\s+", " ", _html.unescape(t)).strip()
    t = re.sub(r"\s+([,.;:!?])", r"\1", t)   # <b>word</b>, leaves "word ,"
    return t[:cap] + "…" if len(t) > cap else t


def t_search(args, ctx):
    query = str(args.get("query") or "").strip()
    if not query:
        return "ERROR: missing query"
    try:
        n = int(args.get("max_results") or 5)
    except (TypeError, ValueError):
        n = 5
    n = min(max(1, n), 10)
    interrupt = getattr(ctx, "interrupt", None)
    if interrupt is not None and interrupt.is_set():
        return "[stopped by user] (search not started)"
    url = ("https://www.bing.com/search?q=" + urllib.parse.quote_plus(query)
           + f"&count={n}&setlang=en")
    req = urllib.request.Request(url, headers={"User-Agent": _UA,
                                               "Accept-Language": "en-US,en;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            body = resp.read(400_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return f"ERROR: HTTP {e.code} {e.reason} from Bing"
    except urllib.error.URLError as e:
        return f"ERROR: search failed: {e.reason}"
    except Exception as e:
        return f"ERROR: search failed: {type(e).__name__}: {e}"
    blocks = re.findall(r'<li class="b_algo".*?</li>', body, re.S)
    results = []
    for m in blocks:
        a = re.search(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', m, re.S)
        if not a:
            continue
        link = _bing_unwrap(a.group(1))
        if not link.startswith(("http://", "https://")):
            continue
        title = _snippet(a.group(2), 300)
        p = re.search(r'<p[^>]*>(.*?)</p>', m, re.S)
        snip = _snippet(p.group(1)) if p else ""
        results.append((title, link, snip))
        if len(results) >= n:
            break
    if not results:
        return ("ERROR: no results parsed (Bing layout may have changed) — "
                "try web_fetch on a known URL instead")
    lines = [f"web search: {query} ({len(results)} results, source: bing)"]
    for i, (title, link, snip) in enumerate(results, 1):
        lines.append(f"{i}. {title}")
        lines.append(f"   {link}")
        if snip:
            lines.append(f"   {snip}")
    return "\n".join(lines)


TOOLS = [
    Tool("web_fetch", "Fetch a web page (http/https) and return its text (HTML tags stripped). "
                      "No JavaScript — for docs and plain endpoints, not apps.",
         {"type": "object", "properties": {
             "url": {"type": "string", "description": "full http(s) URL"},
             "max_bytes": {"type": "integer", "description": "bytes to read (default 20000)"}},
          "required": ["url"]}, t_fetch, "read"),
    Tool("web_search", "Search the web (Bing) and return titles, URLs and snippets. "
                       "No JavaScript — use web_fetch to read a result in full.",
         {"type": "object", "properties": {
             "query": {"type": "string", "description": "search query"},
             "max_results": {"type": "integer",
                             "description": "results to return (default 5, max 10)"}},
          "required": ["query"]}, t_search, "read"),
]
