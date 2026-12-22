"""UDP discovery beacon for phone pairing (docs/PHONE_PAIRING.md, part D, v1.1).

The phone broadcasts {'t':'discover','v':1,'pad':'xxx...'} (padded to at
least MIN_DATAGRAM bytes) to UDP 8721; a server started with --pairing answers
the sender (unicast) with its id, name, the LAN pairing listener's port,
scheme 'https' and its TLS certificate fingerprint. Never a token.

No amplification: the request is at least as large as the reply (the reply is
kept under MIN_DATAGRAM bytes), only private / link-local / loopback sources
are answered, replies are rate-limited per source IP and globally, and the
per-IP map is hard-capped. Malformed datagrams are ignored. The listener is
a daemon thread that stops with the server; a taken port is logged, never
fatal.
"""
from __future__ import annotations

import ipaddress
import json
import socket
import threading
import time

PORT = 8721           # module-level so the selftest can use an ephemeral port (0)
MIN_DATAGRAM = 256    # shorter requests are ignored; the reply stays below this
MAX_DATAGRAM = 1024
REPLY_GAP = 1.0       # seconds between two replies to one source IP
GLOBAL_RATE = 20      # replies per second, all sources together
MAX_TRACKED = 4096    # per-IP map entries; cleared when full
LOCAL_TTL = 30.0      # seconds the list of this PC's LAN addresses is reused
MIN_SHARED_BITS = 16  # a local address shares at least this prefix with the phone


def _encode(payload: dict) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def beacon_payload(port: int, scheme: str = "https", fp: str = "", sid=None, name=None) -> dict:
    """The reply. v1.1: port/scheme/fp describe the always-TLS LAN pairing
    listener. The name is shortened until the reply fits MIN_DATAGRAM - 1."""
    from . import pairing
    https = scheme == "https"
    p = {"t": "godgpt", "v": 1,
         "id": pairing.server_id() if sid is None else sid,
         "name": str(pairing.server_name() if name is None else name)[:64],
         "port": int(port), "scheme": "https" if https else "http",
         "fp": str(fp or "").lower() if https else ""}
    while len(_encode(p)) >= MIN_DATAGRAM and p["name"]:
        p["name"] = p["name"][:-1]
    return p


def local_ipv4s() -> list:
    """This PC's private / link-local IPv4 addresses (Wi-Fi, Ethernet...),
    loopback excluded. Tailscale's 100.64/10 is not private, so not listed."""
    out = []
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        return out
    for info in infos:
        ip = info[4][0]
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if (a.is_private or a.is_link_local) and not a.is_loopback and ip not in out:
            out.append(ip)
    return out


def reply_source(peer, local) -> str:
    """The address of ``local`` on the sender's network (longest shared prefix,
    at least MIN_SHARED_BITS), or '' to reply from the listening socket.

    The reply must leave by the interface the probe came in on. With a VPN
    route for the LAN itself (a Tailscale subnet router advertising
    192.168.8.0/24 and --accept-routes on this PC), a reply from the 0.0.0.0
    socket follows that route, the router NATs it, and the phone sees the
    ROUTER's address and pairs with it (connection refused). A socket bound to
    the LAN address sends on that interface (Windows strong host model)."""
    try:
        p = ipaddress.ip_address(str(peer))
    except ValueError:
        return ""
    if p.version != 4 or p.is_loopback:
        return ""
    best, bits = "", MIN_SHARED_BITS - 1
    for ip in local:
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if a.version != 4:
            continue
        n = 32 - (int(a) ^ int(p)).bit_length()
        if n > bits:
            best, bits = ip, n
    return best


def is_discover(data) -> bool:
    if not data or not MIN_DATAGRAM <= len(data) <= MAX_DATAGRAM:
        return False
    try:
        d = json.loads(bytes(data).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    return (isinstance(d, dict) and d.get("t") == "discover" and type(d.get("v")) is int
            and d["v"] == 1 and isinstance(d.get("pad", ""), str))


class Beacon:
    def __init__(self, payload: dict, port=None, log=None):
        self.reply = _encode(payload)
        self.port = PORT if port is None else int(port)
        self.log = log or (lambda msg: print(msg, flush=True))
        self._last: dict = {}
        self._recent: list = []   # reply times within the last second (global cap)
        self._stop = threading.Event()
        self.sock = None
        self.thread = None
        self._local: list = []
        self._local_at = float("-inf")

    def _local_addrs(self) -> list:
        now = time.monotonic()
        if now - self._local_at > LOCAL_TTL:
            self._local, self._local_at = local_ipv4s(), now
        return self._local

    def send(self, out: bytes, addr) -> None:
        """Reply from this PC's address on the sender's subnet (see
        reply_source); from the listening socket when there is none."""
        src = reply_source(addr[0], self._local_addrs())
        if src:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.bind((src, 0))
                    s.sendto(out, addr)
                return
            except OSError:
                self._local_at = float("-inf")   # address gone: re-read next time
        self.sock.sendto(out, addr)

    def answer(self, data, addr, now=None):
        """The reply bytes for one datagram, or None (malformed, short, foreign
        source, rate-limited)."""
        from .pairing import lan_source
        ip = str(addr[0]) if addr else ""
        if not lan_source(ip) or not is_discover(data):
            return None
        now = time.time() if now is None else now
        if now - self._last.get(ip, float("-inf")) < REPLY_GAP:
            return None
        self._recent = [t for t in self._recent if now - t < 1.0]
        if len(self._recent) >= GLOBAL_RATE:
            return None
        if len(self._last) >= MAX_TRACKED:
            self._last.clear()
        self._last[ip] = now
        self._recent.append(now)
        return self.reply

    def start(self) -> bool:
        """Bind and listen in a daemon thread. False (logged) when the port is taken."""
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            if hasattr(socket, "SIO_UDP_CONNRESET"):
                try:   # Windows: an ICMP 'port unreachable' must not break recvfrom
                    s.ioctl(socket.SIO_UDP_CONNRESET, False)
                except (OSError, ValueError):
                    pass
            s.bind(("", self.port))
            s.settimeout(0.5)
        except OSError as e:
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
            self.log(f"phone pairing: discovery port UDP {self.port} unavailable ({e}); "
                     "phones must enter this PC's address by hand")
            return False
        self.sock = s
        self.port = s.getsockname()[1]
        self.thread = threading.Thread(target=self._loop, daemon=True, name="godgpt-discovery")
        self.thread.start()
        return True

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    break
                time.sleep(0.05)
                continue
            try:
                out = self.answer(data, addr)
                if out:
                    self.send(out, addr)
            except Exception:
                pass

    def stop(self) -> None:
        self._stop.set()
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=2)
