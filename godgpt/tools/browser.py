"""browser: drive a real headless Chromium through playwright (optional dep).

One browser + page per ctx, started lazily on the first call and reused until
action=close. Every playwright call runs on one dedicated thread per session:
the sync API is bound to the thread that started it, tool calls are not.
Without playwright the tool still registers and answers with an install hint,
so the model can tell the user what to run.
"""
from __future__ import annotations

import atexit
import importlib.util
import queue
import re
import threading
import time
import urllib.parse
from pathlib import Path

from . import Tool

INSTALL_HINT = ("ERROR: playwright is not installed - run: "
                "pip install playwright && python -m playwright install chromium")
ACTIONS = ("open", "snapshot", "click", "type", "screenshot", "back", "close")
_NAV_MS = 20000         # playwright default timeout per navigation/action
_CALL_S = 60            # the calling thread never waits longer than this
_TEXT_CAP = 6000
_MAX_ELEMS = 60
_LOCK = threading.Lock()

# visible interactive elements -> a selector the click/type actions accept
_JS_ELEMS = r"""
(max) => {
  const out = [];
  const q = 'a[href],button,input,textarea,select,[role=button],[onclick]';
  for (const e of document.querySelectorAll(q)) {
    const r = e.getBoundingClientRect();
    if (!r.width && !r.height) continue;
    const tag = e.tagName.toLowerCase();
    const type = (e.getAttribute('type') || '').toLowerCase();
    if (type === 'hidden') continue;
    const text = (e.innerText || e.value || e.getAttribute('aria-label') ||
                  e.getAttribute('placeholder') || '').trim().replace(/\s+/g, ' ').slice(0, 60);
    let sel;
    if (e.id) sel = '#' + CSS.escape(e.id);
    else if (e.getAttribute('name')) sel = tag + '[name="' + e.getAttribute('name') + '"]';
    else if (text && (tag === 'a' || tag === 'button')) sel = 'text=' + text;
    else sel = tag + ' >> nth=' + Array.prototype.indexOf.call(document.querySelectorAll(tag), e);
    out.push({tag, type, sel, text});
    if (out.length >= max) break;
  }
  return out;
}
"""


def _url_ok(url: str) -> str:
    """'' when url may be opened, else the refusal (same jail as web_fetch)."""
    scheme = url.split(":", 1)[0].lower() if ":" in url.split("/", 1)[0] else ""
    if scheme not in ("http", "https"):
        return f"ERROR: only http/https URLs are allowed (got '{scheme or url}')"
    if (urllib.parse.urlsplit(url).hostname or "").lower() == "169.254.169.254":
        return "ERROR: cloud metadata endpoints are not browsable"
    return ""


class _Session:
    """One playwright + chromium + page, owned by a dedicated thread."""

    def __init__(self):
        self.q: queue.Queue = queue.Queue()
        self.pw = self.browser = self.page = None
        self.th = threading.Thread(target=self._loop, name="godgpt-browser", daemon=True)
        self.th.start()
        atexit.register(self.close)

    def _loop(self):
        while True:
            item = self.q.get()
            if item is None:
                break
            fn, box, done = item
            try:
                box["r"] = fn(self)
            except Exception as e:      # handed back to the calling thread
                box["e"] = e
            done.set()
        self._shutdown()

    def call(self, fn):
        box: dict = {}
        done = threading.Event()
        self.q.put((fn, box, done))
        if not done.wait(_CALL_S):
            # the session thread is wedged inside fn: retire this session so the
            # next _session() spawns a fresh one instead of every later browser
            # action queueing behind the stuck call (and timing out too)
            self.dead = True
            self.q.put(None)        # if fn ever returns, the thread shuts chromium down
            raise TimeoutError(f"browser did not answer within {_CALL_S}s "
                               f"(session reset; the next browser call starts a fresh one)")
        if "e" in box:
            raise box["e"]
        return box["r"]

    def ensure(self):
        """Start playwright/chromium on first use (runs on the session thread)."""
        if self.page is None:
            from playwright.sync_api import sync_playwright
            try:
                self.pw = sync_playwright().start()
                self.browser = self.pw.chromium.launch(headless=True)
                self.page = self.browser.new_page()
                self.page.set_default_timeout(_NAV_MS)
            except Exception:
                self._shutdown()
                raise
        return self.page

    def _shutdown(self):
        for obj, meth in ((self.browser, "close"), (self.pw, "stop")):
            if obj is not None:
                try:
                    getattr(obj, meth)()
                except Exception:
                    pass
        self.pw = self.browser = self.page = None

    def close(self):
        if self.th.is_alive():
            self.q.put(None)
            self.th.join(15)


def _session(ctx) -> _Session:
    with _LOCK:
        s = getattr(ctx, "_browser_state", None)
        if s is None or getattr(s, "dead", False) or not s.th.is_alive():
            s = ctx._browser_state = _Session()
        return s


def _stem(name) -> str:
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(str(name or "")).stem).strip("._")[:60]
    return stem or time.strftime("shot-%Y%m%d-%H%M%S")


def _settle(page):
    try:
        page.wait_for_load_state("domcontentloaded", timeout=5000)
    except Exception:
        pass


def _left_jail(page) -> str:
    """A click can navigate anywhere; pull the page back if it left http(s)."""
    url = page.url or ""
    if url.startswith(("http://", "https://", "about:blank")):
        return ""
    page.goto("about:blank")
    return f"ERROR: navigation to '{url[:80]}' refused (http/https only); page reset to about:blank"


def _snapshot(page) -> str:
    try:
        text = page.inner_text("body")
    except Exception:
        text = ""
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    if len(text) > _TEXT_CAP:
        text = text[:_TEXT_CAP] + f"\n...[truncated, {len(text) - _TEXT_CAP} more chars]"
    lines = [f"page: {page.url}", f"title: {page.title()}", "--- text ---", text or "(no text)",
             "--- interactive elements (selector | tag | text) ---"]
    elems = page.evaluate(_JS_ELEMS, _MAX_ELEMS) or []
    for e in elems:
        kind = e.get("tag", "") + (f"[{e['type']}]" if e.get("type") else "")
        lines.append(f"{e.get('sel', '')} | {kind} | {e.get('text', '')}")
    if not elems:
        lines.append("(none)")
    return "\n".join(lines)


def _browser(args, ctx):
    action = str(args.get("action") or "").strip().lower()
    if action not in ACTIONS:
        return f"ERROR: unknown action '{action}' - use one of: {', '.join(ACTIONS)}"
    if action == "close":
        s = getattr(ctx, "_browser_state", None)
        if s is None:
            return "no browser open"
        s.close()
        ctx._browser_state = None
        return "browser closed"
    url = str(args.get("url") or "").strip()
    selector = str(args.get("selector") or "").strip()
    if action == "open":
        if not url:
            return "ERROR: open needs 'url'"
        bad = _url_ok(url)
        if bad:
            return bad
    if action in ("click", "type") and not selector:
        return f"ERROR: {action} needs 'selector' (take one from snapshot)"
    if action == "type" and args.get("text") is None:
        return "ERROR: type needs 'text'"
    if importlib.util.find_spec("playwright") is None:
        return INSTALL_HINT
    root = Path(ctx.root)

    def run(s: _Session):
        page = s.ensure()
        if action == "open":
            resp = page.goto(url, wait_until="domcontentloaded")
            status = resp.status if resp is not None else "?"
            return (f"opened {page.url} (HTTP {status}) - title: {page.title()!r}; "
                    "call snapshot to read it")
        if action == "snapshot":
            return _snapshot(page)
        if action == "click":
            page.click(selector)
            _settle(page)
            return _left_jail(page) or f"clicked {selector} - now at {page.url} ({page.title()!r})"
        if action == "type":
            page.fill(selector, str(args.get("text")))
            if args.get("submit"):
                page.press(selector, "Enter")
                _settle(page)
                return _left_jail(page) or f"typed into {selector} and pressed Enter - now at {page.url}"
            return f"typed into {selector}"
        if action == "back":
            page.go_back(wait_until="domcontentloaded")
            return _left_jail(page) or f"back - now at {page.url} ({page.title()!r})"
        out = root / ".godgpt" / "browser" / (_stem(args.get("name")) + ".png")
        out.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(out), full_page=bool(args.get("full_page")))
        return f"saved {out.relative_to(root).as_posix()} - view it with read_image"

    try:
        return _session(ctx).call(run)
    except Exception as e:
        full = str(e).strip()
        msg = full.splitlines()[0][:300] if full else ""
        hint = ""
        if "Executable doesn't exist" in full or "playwright install" in full:
            hint = " - run: python -m playwright install chromium"
        return f"ERROR: {type(e).__name__}: {msg}{hint}"


TOOLS = [
    Tool("browser",
         "Drive a real headless browser (Chromium via playwright; JavaScript runs). "
         "action: open {url} | snapshot (page text + interactive elements with selectors) | "
         "click {selector} | type {selector, text, submit?} | screenshot {name?} -> "
         ".godgpt/browser/<name>.png for read_image | back | close. One page, kept between calls.",
         {"type": "object", "properties": {
             "action": {"type": "string", "enum": list(ACTIONS), "description": "what to do"},
             "url": {"type": "string", "description": "open: full http(s) URL"},
             "selector": {"type": "string",
                          "description": "click/type: selector from snapshot "
                                         "(#id, input[name='q'], text=Sign in)"},
             "text": {"type": "string", "description": "type: text to fill in"},
             "submit": {"type": "boolean", "description": "type: press Enter after filling"},
             "name": {"type": "string", "description": "screenshot: file name (default: timestamp)"},
             "full_page": {"type": "boolean",
                           "description": "screenshot: whole page, not just the viewport"}},
          "required": ["action"]}, _browser, "shell"),
]
