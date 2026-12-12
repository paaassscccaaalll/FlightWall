"""Request guard: pure ASGI middleware that runs before routing and body parsing.

There is no login (decision 2026-12-12: LAN-only home device, no lock-outs). What protects
the device from web pages the user visits elsewhere:

* Host allowlist (DNS rebinding): only the device's own IP addresses, 127.0.0.1 / ::1 /
  localhost, the exact hostname, <hostname>.local and the hotspot address 10.42.0.1 are
  served. Full names are compared, so `flightwall.attacker.example` is refused. Router DNS
  names (e.g. flightwall.fritz.box) are refused too: use http://flightwall.local or the IP.
  Client mode: other hosts get 421. Hotspot mode: they are redirected to the WiFi page,
  which is what makes the phone's captive-portal sheet appear.
* Mutating requests (anything but GET/HEAD/OPTIONS) and the GETs in GUARDED_GETS need the header `X-FlightWall: 1`
  (browsers can't add it cross-site without a CORS preflight we never approve) and, if an
  Origin header is present, an allowed origin host.
* Body size: Content-Length above the limit -> 413; bodies without a length -> 411.
* Security headers (CSP etc.) on every response, and the netwatch activity heartbeat.
"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import sys
import threading
import time
import urllib.parse
from typing import Any

import anyio

from .. import paths
from ..system import health, netwatch

HOTSPOT_IP = "10.42.0.1"
STATIC_ALLOWED = {"localhost", "127.0.0.1", "::1", HOTSPOT_IP}
BODY_LIMIT = 64 * 1024
BODY_LIMITS = {"/api/config/import": 256 * 1024}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
# GETs with side effects (root git fetch, WiFi rescan, third-party quota): a foreign
# page could fire them with <img src=http://<device-ip>/...>, so they need the header too
GUARDED_GETS = {"/api/update/check", "/api/wifi/scan", "/api/geocode"}
CSRF_HEADER = "x-flightwall"

# Captive-portal probes of Android, iOS/macOS, Windows, Firefox etc.
CAPTIVE_PROBES = {"/generate_204", "/gen_204", "/hotspot-detect.html", "/connecttest.txt", "/ncsi.txt",
                  "/library/test/success.html", "/success.txt", "/canonical.html"}

ACTIVITY_FILE = "web_activity"  # mtime = last web request (netwatch keeps the hotspot up while fresh)
ACTIVITY_EVERY_S = 30.0

CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: blob: https://tile.openstreetmap.org; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


def parse_host(value: str) -> str:
    """'Host'/netloc value -> bare lowercase host ('[::1]:80' -> '::1', 'a.local.:8080' -> 'a.local')."""
    h = (value or "").strip()
    if "@" in h:
        return ""  # userinfo never belongs in a Host header
    if h.startswith("["):
        end = h.find("]")
        h = h[1:end] if end > 0 else ""
    elif h.count(":") == 1:
        h = h.split(":", 1)[0]
    elif h.count(":") > 1:
        pass  # bare IPv6 literal
    return h.lower().rstrip(".")


def _is_ip(h: str) -> bool:
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        return False


class HostAllowlist:
    REFRESH_MIN_S = 5.0  # an unknown IP literal triggers a refresh at most this often

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ips: set[str] = set()
        self._names: set[str] = set()
        self._ts = 0.0
        self.refresh()

    def refresh(self) -> None:
        name = (health.hostname() or "").lower().rstrip(".")
        names = {name, f"{name}.local"} if name and name != "n/a" else set()
        ips: set[str] = set()
        out = health.run(["hostname", "-I"]) if sys.platform.startswith("linux") else None
        if out:
            ips.update(out.split())
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None):
                ips.add(str(info[4][0]))
        except OSError:
            pass
        ips.update(health.ip_addresses())
        ip = netwatch.read_network_state().get("ip")
        if isinstance(ip, str):
            ips.add(ip)
        ips = {i.split("%", 1)[0].lower() for i in ips if i}
        with self._lock:
            self._ips, self._names, self._ts = ips, names, time.monotonic()

    def allowed_now(self, host: str) -> bool:
        with self._lock:
            return host in STATIC_ALLOWED or host in self._names or host in self._ips

    async def allowed(self, value: str) -> bool:
        host = parse_host(value)
        if not host:
            return False
        if self.allowed_now(host):
            return True
        if _is_ip(host) and time.monotonic() - self._ts > self.REFRESH_MIN_S:
            await anyio.to_thread.run_sync(self.refresh)  # e.g. a new DHCP lease / static IP
            return self.allowed_now(host)
        return False

    async def origin_allowed(self, origin: str) -> bool:
        u = urllib.parse.urlsplit(origin)
        if u.scheme not in ("http", "https") or not u.netloc:
            return False  # includes Origin: null
        return await self.allowed(u.netloc)


def _touch_activity() -> None:
    try:
        f = paths.inbox_dir() / ACTIVITY_FILE
        f.touch(exist_ok=True)
        os.utime(f, None)
    except OSError:
        pass


async def _send_json(send, status: int, body: dict[str, Any], extra: list[tuple[bytes, bytes]] | None = None):
    data = json.dumps(body).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode()),
               (b"cache-control", b"no-store")] + (extra or [])
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": data})


async def _redirect(send, location: str):
    await send({"type": "http.response.start", "status": 302,
                "headers": [(b"location", location.encode()), (b"cache-control", b"no-store"),
                            (b"content-length", b"0")]})
    await send({"type": "http.response.body", "body": b""})


class GuardMiddleware:
    def __init__(self, app, allowlist: HostAllowlist | None = None):
        self.app = app
        self.allow = allowlist or HostAllowlist()
        self._last_touch = 0.0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        now = time.monotonic()
        if now - self._last_touch >= ACTIVITY_EVERY_S:  # heartbeat for netwatch (keep hotspot up)
            self._last_touch = now
            _touch_activity()
        hdr: dict[str, str] = {}
        for k, v in scope.get("headers", []):
            hdr.setdefault(k.decode("latin-1").lower(), v.decode("latin-1"))
        path, method = scope.get("path", ""), scope.get("method", "GET")
        host = hdr.get("host", "")

        if not await self.allow.allowed(host):
            net = netwatch.read_network_state()
            if net.get("mode") == "hotspot":
                return await _redirect(send, f"http://{net.get('ip') or HOTSPOT_IP}/#wifi")
            return await _send_json(send, 421, {"detail": "Unknown host name. Open http://flightwall.local "
                                                          "or the address shown on the display."})
        if path in CAPTIVE_PROBES:
            net = netwatch.read_network_state()
            target = net.get("ip") if net.get("mode") == "hotspot" and net.get("ip") else parse_host(host)
            target = f"[{target}]" if ":" in target else target
            return await _redirect(send, f"http://{target}/#wifi")

        if path in GUARDED_GETS and hdr.get(CSRF_HEADER) != "1":
            return await _send_json(send, 403, {"detail": "Missing X-FlightWall header."})
        if method not in SAFE_METHODS:
            if hdr.get(CSRF_HEADER) != "1":
                return await _send_json(send, 403, {"detail": "Missing X-FlightWall header."})
            origin = hdr.get("origin")
            if origin is not None and not await self.allow.origin_allowed(origin):
                return await _send_json(send, 403, {"detail": "Request from a foreign web page refused."})
            limit = BODY_LIMITS.get(path, BODY_LIMIT)
            cl = hdr.get("content-length")
            if cl is None:
                if "transfer-encoding" in hdr:
                    return await _send_json(send, 411, {"detail": "Content-Length required."})
            else:
                try:
                    n = int(cl)
                except ValueError:
                    return await _send_json(send, 400, {"detail": "Bad Content-Length."})
                if n > limit:
                    return await _send_json(send, 413, {"detail": f"Request too large (max {limit // 1024} KB)."})
            receive = _capped(receive, limit)

        api = path.startswith("/api/")
        vendor = path.startswith("/static/vendor/")

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                h = list(message.get("headers", []))
                names = {k.lower() for k, _ in h}
                add = [(b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
                       # OSM tile servers want a Referer from the map page
                       (b"referrer-policy", b"strict-origin-when-cross-origin")]
                if not api:
                    add.append((b"content-security-policy", CSP.encode()))
                    add.append((b"cache-control", b"public, max-age=86400" if vendor else b"no-cache"))
                h += [(k, v) for k, v in add if k not in names]
                message = {**message, "headers": h}
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _capped(receive, limit: int):
    """Belt and braces: stop reading if a body exceeds the limit despite its Content-Length."""
    seen = 0

    async def wrapped():
        nonlocal seen
        msg = await receive()
        if msg["type"] == "http.request":
            seen += len(msg.get("body", b""))
            if seen > limit:
                return {"type": "http.disconnect"}
        return msg

    return wrapped
