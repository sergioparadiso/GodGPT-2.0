"""Phone pairing, server side (docs/PHONE_PAIRING.md, protocol v1.1).

A phone finds this PC over UDP (discovery.py), asks to pair over the
always-TLS LAN listener (POST /api/pair/start with a nonce), the user compares
the 6-digit code shown on both screens - derived from the nonce and the TLS
certificate fingerprint (pair_code), so a man-in-the-middle shows different
codes - and approves it on the PC (/api/pair/confirm, main listener, loopback
only), and the phone collects its own device token exactly once
(/api/pair/claim with the claim_secret, from the same IP).

Device tokens are stored only as sha256 hashes in ~/.godgpt/paired_devices.json
and open every path the remote token opens (serve.py _remote_authed, /m?t=).
A device that serves a model (POST /api/devices/self with llm.ready) becomes
model profile 'phone:<device_id>', and the most recently seen one 'phone'
(phone_roles, read by config._Roles).
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import threading
import time
import uuid
from urllib.parse import unquote

PAIR_TTL = 120             # seconds a pairing request waits for the user
CLAIM_GRACE = 60           # an approved request may still be claimed this long past its expiry
KEEP_ANSWER = 300          # 'denied'/'expired' stay answerable this long, then the entry is purged
MAX_PENDING = 16           # open requests at once; more -> 429 (nothing is evicted)
ONLINE_WINDOW = 150        # seconds since last_seen that count as online (heartbeat is 60 s)
START_LIMIT = (5, 60.0)    # /api/pair/start: requests per window per source IP
START_GLOBAL_LIMIT = (10, 60.0)   # /api/pair/start: all source IPs together
LAN_IO_TIMEOUT = 15.0     # v1.1: LAN listener socket timeout, s (TLS handshake + request read)
CLAIM_LIMIT = (120, 60.0)  # /api/pair/claim: polled every 1-2 s
MAX_PAIR_BODY = 4096       # start/claim bodies, checked before reading (like /api/login)
OPEN_PATHS = ("/api/pair/start", "/api/pair/claim")   # POSTs the _gate lets through without a token

_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_NONCE_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_LLM_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{16,256}$")


def pair_code(nonce_hex: str, fp_hex: str) -> str:
    """The 6-digit code both screens show (v1.1): HMAC-SHA256 keyed with the
    phone's 16-byte nonce over the LAN listener's certificate fingerprint
    (lowercase hex, as ASCII), first 4 bytes big-endian mod 10^6, zero-padded.
    The phone computes it from the fingerprint it pinned, so a TLS
    man-in-the-middle (another cert) makes the two codes differ.
    Test vector: docs/PHONE_PAIRING.md."""
    mac = hmac.new(bytes.fromhex(nonce_hex), str(fp_hex).encode(), hashlib.sha256).digest()
    return str(int.from_bytes(mac[:4], "big") % 1000000).zfill(6)


def _ip(addr):
    import ipaddress
    try:
        ip = ipaddress.ip_address(str(addr or "").split("%", 1)[0])
    except ValueError:
        return None
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    return ip


def unroutable_ip(addr) -> bool:
    """Loopback, unspecified or not an IP: never a phone's LLM address."""
    ip = _ip(addr)
    return ip is None or ip.is_loopback or ip.is_unspecified


def lan_source(addr) -> bool:
    """A private, link-local or loopback address (discovery answers only these)."""
    ip = _ip(addr)
    return ip is not None and (ip.is_private or ip.is_link_local or ip.is_loopback) \
        and not ip.is_unspecified and not ip.is_multicast


def loopback_host(host_header) -> bool:
    """The Host header names this machine: localhost, 127.0.0.1 or [::1],
    any port. Anything else on a loopback connection is a DNS-rebinding page."""
    h = str(host_header or "").strip().lower()
    if h.startswith("["):
        end = h.find("]")
        if end < 0:
            return False
        name, rest = h[:end + 1], h[end + 1:]
    else:
        name, sep, port = h.partition(":")
        rest = sep + port
    if rest and not re.fullmatch(r":[0-9]{1,5}", rest):
        return False
    return name in ("localhost", "127.0.0.1", "[::1]")
_LOCK = threading.RLock()
_CACHE = {"key": None, "data": {}}


# --- identity -----------------------------------------------------------------

def _dir():
    from .config import user_file
    f = user_file()
    return f.parent if f is not None else None


def devices_file():
    d = _dir()
    return d / "paired_devices.json" if d is not None else None


def server_id() -> str:
    """Stable server id: a uuid4 kept in ~/.godgpt/server_id ('' = no home)."""
    d = _dir()
    if d is None:
        return ""
    f = d / "server_id"
    with _LOCK:
        try:
            s = f.read_text(encoding="utf-8").strip()
            uuid.UUID(s)
            return s
        except (OSError, ValueError):
            pass
        s = str(uuid.uuid4())
        try:
            d.mkdir(parents=True, exist_ok=True)
            f.write_text(s + "\n", encoding="utf-8")
        except OSError:
            pass
        return s


def server_name() -> str:
    try:
        return socket.gethostname() or "GodGPT"
    except OSError:
        return "GodGPT"


def cert_fingerprint() -> str:
    """sha256 hex (lowercase) of the phone TLS certificate (DER) that the LAN
    pairing listener and --phone-https serve (serve_cmds.phone_cert_files),
    '' when there is none."""
    import ssl
    try:
        from .serve_cmds import phone_cert_files
        cert = phone_cert_files()[0]
        if cert is None:
            return ""
        der = ssl.PEM_cert_to_DER_cert(cert.read_text(encoding="ascii"))
    except (OSError, ValueError, ImportError):
        return ""
    return hashlib.sha256(der).hexdigest()


# --- paired devices -----------------------------------------------------------

def _hash(token) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def _devices() -> dict:
    """paired_devices.json as read (cached by mtime/size). Read only!"""
    f = devices_file()
    if f is None:
        return {}
    with _LOCK:
        try:
            st = f.stat()
        except OSError:
            return {}
        key = (str(f), st.st_mtime_ns, st.st_size)
        if _CACHE["key"] == key:
            return _CACHE["data"]
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            devs = d.get("devices") if isinstance(d, dict) else None
            devs = ({str(k): v for k, v in devs.items() if isinstance(v, dict)}
                    if isinstance(devs, dict) else {})
        except (OSError, ValueError):
            devs = {}
        _CACHE.update(key=key, data=devs)
        return devs


def load_devices() -> dict:
    """{device_id: record}, a copy the caller may change."""
    return copy.deepcopy(_devices())


def _save(devs: dict) -> None:
    f = devices_file()
    if f is None:
        raise OSError("no home folder to keep paired devices in")
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(json.dumps({"v": 1, "devices": devs}, indent=1), encoding="utf-8")
    os.replace(tmp, f)
    _CACHE["key"] = None


def add_device(device_id: str, name: str, platform: str = "", ip: str = "") -> str:
    """Pair (or re-pair: the old token dies) a device; returns its new token.
    Only the token's sha256 is stored. OSError when it cannot be saved."""
    tok = secrets.token_urlsafe(32)
    now = round(time.time(), 3)
    with _LOCK:
        devs = load_devices()
        devs[device_id] = {"device_id": device_id, "name": name, "platform": platform,
                           "token_sha256": _hash(tok), "paired_at": now, "last_seen": now,
                           "last_ip": ip, "llm": None}
        _save(devs)
    return tok


def device_for_token(token) -> str:
    """The device_id a valid, unrevoked device token belongs to ('' = none).
    Constant-time compare against every stored hash."""
    token = str(token or "")
    if not token:
        return ""
    h = _hash(token).encode("ascii")
    found = ""
    for did, rec in _devices().items():
        if hmac.compare_digest(h, str(rec.get("token_sha256") or "").encode("ascii", "replace")):
            found = found or did
    return found


def revoke(device_id: str) -> bool:
    with _LOCK:
        devs = load_devices()
        if device_id not in devs:
            return False
        del devs[device_id]
        _save(devs)
    return True


def _clean(v, cap: int) -> str:
    s = " ".join(str(v or "").split())
    return "".join(ch for ch in s if ch.isprintable())[:cap]


def update_self(device_id: str, body: dict, ip: str, now=None, proxied: bool = False) -> str:
    """POST /api/devices/self: optional name, llm {port,key,model,ready} or null.
    Records ip as last_ip and bumps last_seen. Returns '' or an error.
    An llm is refused from a proxied or loopback/unspecified source: the PC
    would call that address for the phone's model (itself, or the proxy)."""
    if not isinstance(body, dict):
        return "the body must be a JSON object"
    llm = None
    if "llm" in body and body["llm"] is not None:
        b = body["llm"]
        if not isinstance(b, dict):
            return "llm must be an object or null"
        if proxied or unroutable_ip(ip):
            return "llm can only be announced directly over the LAN (not proxied, not from this PC)"
        port = b.get("port", 8722)
        if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
            return "llm.port must be an integer 1-65535"
        key = b.get("key")
        if not isinstance(key, str) or not _LLM_KEY_RE.match(key):
            return "llm.key must be 16-256 characters of A-Z a-z 0-9 . _ -"
        llm = {"port": port, "key": key,
               "model": _clean(b.get("model"), 128), "ready": b.get("ready") is True}
    with _LOCK:
        devs = load_devices()
        rec = devs.get(device_id)
        if rec is None:
            return "this device is not paired"
        if body.get("name") is not None:
            if not isinstance(body["name"], str):
                return "name must be a string"
            rec["name"] = _clean(body["name"], 64) or rec.get("name") or "phone"
        if "llm" in body:
            rec["llm"] = llm
        rec["last_ip"] = str(ip or "")
        rec["last_seen"] = round(time.time() if now is None else float(now), 3)
        try:
            _save(devs)
        except OSError as e:
            return f"could not save: {e}"
    return ""


def public_devices(now=None) -> list:
    """GET /api/devices: no token hashes, no LLM keys."""
    now = time.time() if now is None else now
    out = []
    for did, rec in sorted(_devices().items(), key=lambda kv: kv[1].get("paired_at") or 0):
        llm = rec.get("llm") if isinstance(rec.get("llm"), dict) else {}
        seen = float(rec.get("last_seen") or 0)
        out.append({"device_id": did, "name": rec.get("name") or "",
                    "paired_at": rec.get("paired_at") or 0, "last_seen": seen,
                    "last_ip": rec.get("last_ip") or "",
                    "online": bool(seen) and now - seen <= ONLINE_WINDOW,
                    "llm": {"model": llm.get("model") or "", "ready": bool(llm.get("ready")),
                            "port": int(llm.get("port") or 0)}})
    return out


def phone_roles() -> dict:
    """Runtime model profiles (protocol M): 'phone:<device_id>' for every paired
    device whose llm.ready is true, plus 'phone' = the most recently seen one.
    Each is a cfg.roles-style partial endpoint on the OpenAI-compatible
    provider. tool_mode 'prompt': the phone accepts and ignores 'tools'."""
    out, best = {}, None
    for did, rec in _devices().items():
        llm = rec.get("llm")
        ip = str(rec.get("last_ip") or "")
        if not isinstance(llm, dict) or llm.get("ready") is not True or unroutable_ip(ip):
            continue
        try:
            port = int(llm.get("port") or 8722)
        except (TypeError, ValueError):
            continue
        host = f"[{ip}]" if ":" in ip else ip
        prof = {"provider": "openai", "base_url": f"http://{host}:{port}/v1",
                "api_key": str(llm.get("key") or ""), "model": str(llm.get("model") or "") or "phone",
                "tool_mode": "prompt", "vision": False}
        out["phone:" + did] = prof
        seen = float(rec.get("last_seen") or 0)
        if best is None or seen > best[0]:
            best = (seen, prof)
    if best is not None:
        out["phone"] = dict(best[1])
    return out


# --- pending pairing requests -------------------------------------------------

class RateLimit:
    """Sliding window per key (source IP): n requests per `per` seconds."""

    def __init__(self, n: int, per: float):
        self.n, self.per = n, per
        self.hits: dict = {}
        self.lock = threading.Lock()

    def wait(self, key, now=None) -> float:
        """Count one request; > 0 = refused, seconds until the next is allowed."""
        now = time.time() if now is None else now
        with self.lock:
            q = [t for t in self.hits.get(key, ()) if now - t < self.per]
            if len(q) >= self.n:
                self.hits[key] = q
                return max(0.001, self.per - (now - q[0]))
            q.append(now)
            self.hits[key] = q
            if len(self.hits) > 1024:
                self.hits = {k: v for k, v in self.hits.items() if v and now - v[-1] < self.per}
            return 0.0


class PairRefused(Exception):
    """PairStore.start said no: .status is the HTTP status (400/429/503)."""

    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status


class PairStore:
    """Open pairing requests of one running server (memory only).
    fp: sha256 hex of the LAN listener's certificate, the key material of
    every code (pair_code); '' = no LAN listener, so start answers 503."""

    def __init__(self, ttl: float = PAIR_TTL, clock=time.time, fp: str = ""):
        self.ttl, self.clock, self.fp = ttl, clock, str(fp or "")
        self.items: dict = {}
        self.lock = threading.Lock()
        self.start_limit = RateLimit(*START_LIMIT)
        self.start_global = RateLimit(*START_GLOBAL_LIMIT)
        self.claim_limit = RateLimit(*CLAIM_LIMIT)

    def _purge(self, now) -> None:
        for pid, e in list(self.items.items()):
            if now > e["expires"] + CLAIM_GRACE + KEEP_ANSWER:
                del self.items[pid]

    def start(self, device_id: str, name: str, platform: str, ip: str, nonce: str) -> dict:
        """Open a request. The claim_secret is returned here once and kept only
        as a hash. PairRefused: 503 no LAN cert, 429 MAX_PENDING open requests.
        A new request replaces the device's open one from the SAME IP; one from
        another IP opens its own entry (v1.1: no 409 a stranger who knows the
        device_id could trigger); confirm/claim go by pair_id."""
        if not self.fp:
            raise PairRefused(503, "the pairing listener is not running")
        if not _NONCE_RE.match(str(nonce or "")):
            raise PairRefused(400, "nonce must be 32 hex characters")
        now = self.clock()
        secret = secrets.token_urlsafe(24)
        code = pair_code(nonce, self.fp)
        with self.lock:
            self._purge(now)
            for pid, e in list(self.items.items()):   # a new request replaces the device's open one
                if e["device_id"] == device_id and e["status"] == "pending" \
                        and (e["ip"] == ip or now > e["expires"]):
                    del self.items[pid]
            if sum(1 for e in self.items.values()
                   if e["status"] == "pending" and now <= e["expires"]) >= MAX_PENDING:
                raise PairRefused(429, "too many open pairing requests: try again in a minute")
            pid = secrets.token_urlsafe(16)
            self.items[pid] = {"pair_id": pid, "device_id": device_id, "name": name,
                               "platform": platform, "ip": ip, "code": code, "created": now,
                               "expires": now + self.ttl, "status": "pending",
                               "secret_sha256": _hash(secret)}
        return {"pair_id": pid, "claim_secret": secret, "code": code, "expires_in": int(self.ttl)}

    def pending(self) -> list:
        now = self.clock()
        with self.lock:
            return [{"pair_id": e["pair_id"], "device_id": e["device_id"], "name": e["name"],
                     "ip": e["ip"], "code": e["code"], "age": int(now - e["created"])}
                    for e in sorted(self.items.values(), key=lambda e: e["created"])
                    if e["status"] == "pending" and now <= e["expires"]]

    def confirm(self, pair_id: str, allow: bool):
        """Approve/deny an open request; returns its entry, or None."""
        now = self.clock()
        with self.lock:
            e = self.items.get(pair_id)
            if e is None or e["status"] != "pending" or now > e["expires"]:
                return None
            e["status"] = "approved" if allow else "denied"
            return dict(e)

    def claim(self, pair_id: str, claim_secret: str, ip: str) -> dict:
        """The phone's poll. Needs the claim_secret from start (constant-time
        hash compare) and the IP start came from; a mismatch answers 'expired'
        and leaves the entry alone. An approval is delivered once, then the
        entry is gone."""
        now = self.clock()
        given = _hash(claim_secret).encode("ascii")
        with self.lock:
            e = self.items.get(pair_id)
            if e is None:
                return {"status": "expired"}
            ok = hmac.compare_digest(given, str(e.get("secret_sha256") or "").encode("ascii", "replace"))
            if not ok or e["ip"] != ip:
                return {"status": "expired"}
            if e["status"] == "denied":
                return {"status": "denied"}
            if e["status"] == "approved":
                if now > e["expires"] + CLAIM_GRACE:
                    del self.items[pair_id]
                    return {"status": "expired"}
                tok = add_device(e["device_id"], e["name"], e["platform"], e["ip"])  # OSError: entry kept
                del self.items[pair_id]
                print(f"phone pairing: '{e['name']}' ({e['ip']}) is paired and has its token",
                      flush=True)
                return {"status": "approved", "token": tok,
                        "server": {"id": server_id(), "name": server_name()}}
            if now > e["expires"]:
                return {"status": "expired"}
            return {"status": "pending"}


# --- HTTP routes (serve.py hands them over) -------------------------------------

def _body(get_body):
    try:
        b = get_body()
    except ValueError:
        return None
    return b if isinstance(b, dict) else None


def _limited(w: float):
    s = int(w) + 1
    return 429, {"ok": False, "wait": s, "error": f"too many requests: try again in {s}s"}, []


def _bad(msg: str = "bad request"):
    return 400, {"ok": False, "error": msg}, []


def api(store, method: str, path: str, get_body, ip: str, local: bool, enabled: bool,
        bearer: str = "", proxied: bool = False, body_len: int = 0):
    """Route one /api/pair/* or /api/devices* request. None = not ours, else
    (status, payload, extra headers). `local`: this PC itself - the main
    listener, loopback, not proxied, a localhost Host header (never true on
    the LAN pairing listener). `body_len`: the Content-Length, checked
    against MAX_PAIR_BODY before start/claim read anything.
    The _gate already ran: /api/devices* callers are authorized; the two
    OPEN_PATHS may be anonymous."""
    if path.startswith("/api/pair/"):
        if not enabled or store is None:
            return 404, {"ok": False, "error": "phone pairing is off (start the server with "
                         "--pairing)"}, []
        if method == "POST" and path in OPEN_PATHS and not 0 <= body_len <= MAX_PAIR_BODY:
            return 413, {"ok": False, "error": f"body too large (max {MAX_PAIR_BODY} bytes)"}, []
        if method == "POST" and path == "/api/pair/start":
            w = store.start_limit.wait(ip)
            if w > 0:
                return _limited(w)
            w = store.start_global.wait("*")
            if w > 0:
                return _limited(w)
            b = _body(get_body)
            if b is None:
                return _bad()
            did = str(b.get("device_id") or "").strip()
            if not _ID_RE.match(did):
                return _bad("device_id must be a uuid")
            nonce = b.get("nonce")
            if not isinstance(nonce, str) or not _NONCE_RE.match(nonce):
                return _bad("nonce must be 32 hex characters")
            name = _clean(b.get("name"), 64) or "phone"
            platform = _clean(b.get("platform"), 16)
            try:
                out = store.start(did, name, platform, ip, nonce)
            except PairRefused as e:
                return e.status, {"ok": False, "error": str(e)}, []
            print(f"phone pairing: '{name}' ({platform or 'unknown'}, {ip}) asks to pair - code "
                  f"{out['code']}. Approve it in VS Code if the phone shows the same code "
                  f"(expires in {out['expires_in']}s)", flush=True)
            return 200, out, []
        if method == "POST" and path == "/api/pair/claim":
            w = store.claim_limit.wait(ip)
            if w > 0:
                return _limited(w)
            b = _body(get_body)
            if b is None or not isinstance(b.get("pair_id"), str) \
                    or not isinstance(b.get("claim_secret"), str):
                return _bad("body: {pair_id, claim_secret}")
            try:
                res = store.claim(b["pair_id"], b["claim_secret"], ip)
            except OSError as e:
                return 500, {"ok": False, "error": f"could not save the device: {e}"}, []
            hdrs = []
            if res.get("status") == "approved":
                from .serve_cmds import REMOTE_COOKIE
                hdrs = [("Set-Cookie", f"{REMOTE_COOKIE}={res['token']}; Path=/; HttpOnly; "
                         "SameSite=Strict; Max-Age=31536000")]
            return 200, res, hdrs
        if path in ("/api/pair/pending", "/api/pair/confirm") and not local:
            return 403, {"ok": False, "error": "only this PC can see and approve pairing "
                         "requests"}, []
        if method == "GET" and path == "/api/pair/pending":
            out = {"pending": store.pending()}
            off = getattr(store, "off", "")   # set by serve.py while the LAN listener is not up
            if off:
                out.update(off=off, installing=bool(getattr(store, "installing", False)))
            return 200, out, []
        if method == "POST" and path == "/api/pair/confirm":
            b = _body(get_body)
            if b is None or not isinstance(b.get("pair_id"), str) or not isinstance(b.get("allow"), bool):
                return _bad("body: {pair_id, allow: true|false}")
            e = store.confirm(b["pair_id"], b["allow"])
            if e is None:
                return 404, {"ok": False, "error": "no such open pairing request (expired?)"}, []
            print(f"phone pairing: '{e['name']}' ({e['ip']}) "
                  f"{'approved' if b['allow'] else 'denied'}", flush=True)
            return 200, {"ok": True}, []
        return 404, {"ok": False, "error": "not found"}, []
    if method == "GET" and path == "/api/devices":
        return 200, {"devices": public_devices()}, []
    if method == "POST" and path == "/api/devices/self":
        did = device_for_token(bearer)
        if not did:
            return 401, {"ok": False, "error": "needs a paired device token (Authorization: "
                         "Bearer)"}, []
        b = _body(get_body)
        if b is None:
            return _bad()
        err = update_self(did, b, ip, proxied=proxied)
        if err:
            return _bad(err)
        return 200, {"ok": True}, []
    if method == "DELETE" and path.startswith("/api/devices/"):
        if not local:
            return 403, {"ok": False, "error": "devices can only be removed on this PC"}, []
        did = unquote(path[len("/api/devices/"):])
        try:
            gone = revoke(did)
        except OSError as e:
            return 500, {"ok": False, "error": f"could not save: {e}"}, []
        if not gone:
            return 404, {"ok": False, "error": "no such device"}, []
        print(f"phone pairing: device {did} removed - its token no longer works", flush=True)
        return 200, {"ok": True}, []
    return None
