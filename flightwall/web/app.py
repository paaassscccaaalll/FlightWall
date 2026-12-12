"""FlightWall web UI + JSON API (FastAPI, one uvicorn worker).

Run:
    python -m flightwall.web.app --dev        # http://127.0.0.1:8080  (/dev = big 10 fps preview)
    flightwall-web                            # Pi: 0.0.0.0:80 (needs CAP_NET_BIND_SERVICE)

API overview (all JSON; mutating requests need header `X-FlightWall: 1`
and, if a PIN is set, the session cookie from POST /api/login):

    GET  /api/meta                     version, mode ids, limits, dev flags
    GET  /api/auth                     {pin_set, logged_in}
    POST /api/login {pin}   /api/logout
    POST /api/pin {new_pin|null}       set / change / remove the PIN
    GET  /api/config                   Config.public_dict() (no secrets)
    PUT  /api/config {section: {...}}  partial update by section, validated, atomic save
    GET  /api/config/export            download (no PIN hash, no secrets)
    POST /api/config/import            body = exported JSON
    POST /api/config/factory-reset {keep_network}
    GET  /api/status                   renderer status.json + {stale, age_s}
    GET  /api/frame.png                current frame (404 + placeholder image if none)
    GET  /api/health                   system/health.py
    POST /api/commands {cmd, args}     restart | show_ip | test_pattern
    POST /api/system/reboot
    GET  /api/update/check             {current, latest, available} | {error}  (deploy/update.sh --check)
    POST /api/update/install           start deploy/update.sh detached; GET /api/update/status = progress
    GET  /api/geocode?q=               address -> [{label, lat, lon}] (Nominatim, cached, 1 req/s)
    GET  /api/wifi  GET /api/wifi/scan  POST /api/wifi/connect|forget|static

Captive portal: OS connectivity probes (CAPTIVE_PROBES) are always redirected to the WiFi
page; in hotspot mode (netwatch state) so is any request for a foreign Host name. In client
mode foreign Host names are served normally (e.g. router DNS names like flightwall.fritz.box).
"""

from __future__ import annotations

import argparse
import copy
import os
import struct
import threading
import time
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from .. import __version__, config as cfgmod, ipc, paths
from ..config import ALL_MODES, BRIGHTNESS_HARD_MAX, Config
from ..system import health, netwatch, network, services
from . import auth
from .geocode import GeocodeError, Geocoder

STATIC_DIR = Path(__file__).resolve().parent / "static"
EDITABLE_SECTIONS = ("location", "display", "widgets", "data", "matrix")  # network: via /api/wifi/static
SECRET_MASK = "********"
COMMANDS = {"restart", "show_ip", "test_pattern"}

# Captive-portal probes of Android, iOS/macOS, Windows, Firefox etc. In hotspot mode every DNS
# name resolves to the Pi (deploy/nm-captive.conf); answering these with a redirect makes the
# phone pop up its "sign in to network" sheet, which then shows our WiFi page.
CAPTIVE_PROBES = {"/generate_204", "/gen_204", "/hotspot-detect.html", "/connecttest.txt", "/ncsi.txt",
                  "/library/test/success.html", "/success.txt", "/canonical.html"}
HOTSPOT_IP = "10.42.0.1"
ACTIVITY_FILE = "web_activity"  # mtime = last web request (netwatch keeps the hotspot up while fresh)
ACTIVITY_EVERY_S = 30.0


def _touch_activity() -> None:
    try:
        f = paths.run_dir() / ACTIVITY_FILE
        f.touch(exist_ok=True)
        os.utime(f, None)
    except OSError:
        pass


def _is_ip(host: str) -> bool:
    import ipaddress

    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def _own_host(host: str) -> bool:
    """Host header names this device: any IP literal, localhost, our hostname (+ any DNS suffix)."""
    if host.count(":") == 1:
        host = host.rsplit(":", 1)[0]  # strip :port (bare IPv6 has several colons)
    elif host.startswith("[") and "]:" in host:
        host = host.rsplit(":", 1)[0]
    host = host.lower().rstrip(".")
    if not host or _is_ip(host) or host == "localhost":
        return True
    first = host.split(".", 1)[0]
    return first in (health.hostname().lower(), "flightwall")

CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: blob: https://tile.openstreetmap.org; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


# ------------------------------------------------------------------ helpers

def _png(width: int, height: int, rows: list[bytes]) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + r for r in rows)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _placeholder_png() -> bytes:
    """128x64 'no signal' frame: dim LED dot grid, built without Pillow (keeps web RSS low)."""
    rows = []
    for y in range(64):
        row = bytearray()
        for x in range(128):
            v = 28 if (x % 4 == 1 and y % 4 == 1) else 6
            row += bytes((v, v, v + 2))
        rows.append(bytes(row))
    return _png(128, 64, rows)


def _deep_merge(base: dict, patch: dict) -> dict:
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def _errors(e: ValidationError) -> list[dict[str, str]]:
    out = []
    for err in e.errors():
        loc = ".".join(str(p) for p in err.get("loc", ()))
        msg = str(err.get("msg", "invalid")).removeprefix("Value error, ")
        out.append({"field": loc, "msg": msg})
    return out


def _invalid(errors: list[dict[str, str]], detail: str = "Some values are not valid.") -> JSONResponse:
    return JSONResponse({"detail": detail, "errors": errors}, status_code=422)


def _no_cache(resp: Response) -> Response:
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


def _strip_masked_secret(d: dict) -> None:
    """A browser round-trip sends secrets back as SECRET_MASK: drop them so the merge keeps the real ones."""
    data = d.get("data")
    if not isinstance(data, dict):
        return
    os_ = data.get("opensky")
    if isinstance(os_, dict) and os_.get("client_secret") == SECRET_MASK:
        os_.pop("client_secret")
    keys = data.get("api_keys")
    if isinstance(keys, dict):
        for k in [k for k, v in keys.items() if v == SECRET_MASK]:
            keys.pop(k)


def _keep_secrets(new: Config, cur: Config) -> None:
    """After an import: empty/masked secrets (exports never contain them) keep the current values."""
    osk = new.data.opensky
    if osk.client_secret in ("", SECRET_MASK) and osk.client_id == cur.data.opensky.client_id:
        osk.client_secret = cur.data.opensky.client_secret
    keys = dict(new.data.api_keys)
    for k, v in list(keys.items()):
        if v == SECRET_MASK:
            del keys[k]
    for k, v in cur.data.api_keys.items():
        if v and not keys.get(k):
            keys[k] = v
    new.data.api_keys = keys


def _public_net_state() -> dict:
    """netwatch state without the hotspot password (that is shown on the panel only)."""
    st = netwatch.read_network_state()
    st.pop("hotspot_password", None)
    return st


# ------------------------------------------------------------------ app

def create_app() -> FastAPI:
    app = FastAPI(title="FlightWall", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
    sessions = auth.Sessions()
    limiter = auth.LoginLimiter()
    geocoder = Geocoder()
    write_lock = threading.Lock()
    placeholder = _placeholder_png()
    app.state.sessions, app.state.limiter, app.state.geocoder = sessions, limiter, geocoder

    last_touch = [0.0]

    @app.middleware("http")
    async def headers(request: Request, call_next):
        now = time.time()
        if now - last_touch[0] >= ACTIVITY_EVERY_S:  # heartbeat for netwatch (keep hotspot up)
            last_touch[0] = now
            _touch_activity()
        path = request.url.path
        foreign = not _own_host(request.headers.get("host", ""))
        if path in CAPTIVE_PROBES or foreign:
            net = netwatch.read_network_state()
            if path in CAPTIVE_PROBES or net.get("mode") == "hotspot":
                ip = net.get("ip") or HOTSPOT_IP
                return Response(status_code=302, headers={"Location": f"http://{ip}/#wifi", "Cache-Control": "no-store"})
        resp = await call_next(request)
        h = resp.headers
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")  # OSM tiles want a Referer
        if not request.url.path.startswith("/api/"):
            h.setdefault("Content-Security-Policy", CSP)
            if request.url.path.startswith("/static/vendor/"):
                h.setdefault("Cache-Control", "public, max-age=86400")
            else:
                h.setdefault("Cache-Control", "no-cache")  # revalidate via ETag after updates
        return resp

    # ---------------------------------------------------------- auth deps

    def _cfg() -> Config:
        return cfgmod.load_config()

    def _logged_in(request: Request, cfg: Config) -> bool:
        return not cfg.security.pin_hash or sessions.valid(request.cookies.get(auth.COOKIE))

    def require_write(request: Request) -> None:
        if request.headers.get(auth.CSRF_HEADER) != "1":
            raise HTTPException(403, "Missing X-FlightWall header.")
        if not _logged_in(request, _cfg()):
            raise HTTPException(401, "pin_required")

    def require_pin(request: Request) -> None:
        if not _logged_in(request, _cfg()):
            raise HTTPException(401, "pin_required")

    def _set_cookie(resp: Response, tok: str) -> None:
        resp.set_cookie(auth.COOKIE, tok, max_age=auth.SESSION_TTL_S, httponly=True, samesite="strict", path="/")

    W = [Depends(require_write)]

    # ---------------------------------------------------------- pages

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/dev", include_in_schema=False)
    def dev_page():
        return FileResponse(STATIC_DIR / "dev.html")

    # Captive-portal style probes and stray favicon requests: keep the log quiet.
    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(STATIC_DIR / "icon.svg", media_type="image/svg+xml")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    # ---------------------------------------------------------- meta / auth

    @app.get("/api/meta")
    def meta():
        return {
            "version": health.version(),
            "modes": ALL_MODES,
            "brightness_max": BRIGHTNESS_HARD_MAX,
            "network_mock": network.is_mock(),
            "geocoder": Geocoder.base_url() is not None,
        }

    @app.get("/api/auth")
    def auth_state(request: Request):
        cfg = _cfg()
        return {"pin_set": bool(cfg.security.pin_hash), "logged_in": _logged_in(request, cfg)}

    @app.post("/api/login")
    def login(request: Request, body: dict = Body(...)):
        if request.headers.get(auth.CSRF_HEADER) != "1":
            raise HTTPException(403, "Missing X-FlightWall header.")
        client = request.client.host if request.client else "?"
        wait = limiter.retry_after(client)
        if wait:
            return JSONResponse({"detail": "too_many_attempts", "retry_after": wait}, status_code=429,
                                headers={"Retry-After": str(wait)})
        cfg = _cfg()
        if not cfg.security.pin_hash:
            return {"ok": True, "pin_set": False}
        if not auth.verify_pin(body.get("pin"), cfg.security.pin_hash):
            limiter.fail(client)
            raise HTTPException(401, "wrong_pin")
        limiter.reset(client)
        resp = JSONResponse({"ok": True, "pin_set": True})
        _set_cookie(resp, sessions.create())
        return resp

    @app.post("/api/logout")
    def logout(request: Request):
        if request.headers.get(auth.CSRF_HEADER) != "1":
            raise HTTPException(403, "Missing X-FlightWall header.")
        sessions.revoke(request.cookies.get(auth.COOKIE))
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(auth.COOKIE, path="/")
        return resp

    @app.post("/api/pin", dependencies=W)
    def set_pin(body: dict = Body(...)):
        new = body.get("new_pin")
        with write_lock:
            cfg = _cfg()
            if new in (None, ""):
                cfg.security.pin_hash = ""
            elif not auth.valid_pin_format(new):
                return _invalid([{"field": "new_pin", "msg": "PIN must be 4 to 12 digits"}])
            else:
                cfg.security.pin_hash = auth.hash_pin(new)
            cfgmod.save_config(cfg)
        sessions.clear()  # log out every other device
        resp = JSONResponse({"ok": True, "pin_set": bool(cfg.security.pin_hash)})
        if cfg.security.pin_hash:
            _set_cookie(resp, sessions.create())
        else:
            resp.delete_cookie(auth.COOKIE, path="/")
        return resp

    # ---------------------------------------------------------- config

    @app.get("/api/config")
    def get_config():
        return _no_cache(JSONResponse(_cfg().public_dict()))

    @app.put("/api/config", dependencies=W)
    def put_config(body: dict = Body(...)):
        unknown = [k for k in body if k not in EDITABLE_SECTIONS]
        if unknown or not body:
            return _invalid([{"field": k, "msg": "not an editable section"} for k in unknown]
                            or [{"field": "", "msg": "nothing to save"}])
        bad = [k for k, v in body.items() if not isinstance(v, dict)]
        if bad:
            return _invalid([{"field": k, "msg": "must be an object"} for k in bad])
        patch = copy.deepcopy(body)
        _strip_masked_secret(patch)
        with write_lock:
            cur = _cfg()
            merged = _deep_merge(cur.model_dump(), patch)
            try:
                new = Config.model_validate(merged)
            except ValidationError as e:
                return _invalid(_errors(e))
            if new.location.alt_min_ft > new.location.alt_max_ft:
                return _invalid([{"field": "location.alt_min_ft", "msg": "minimum altitude is above the maximum"}])
            cfgmod.save_config(new)
        return new.public_dict()

    @app.get("/api/config/export", dependencies=[Depends(require_pin)])
    def export_config():
        d = _cfg().model_dump()
        d.pop("security", None)
        d["data"]["opensky"]["client_secret"] = ""
        d["data"]["api_keys"] = {k: "" for k in d["data"].get("api_keys", {})}
        d["_flightwall_export"] = {"version": __version__, "exported_at": datetime.now().isoformat(timespec="seconds")}
        fname = f"flightwall-settings-{datetime.now():%Y-%m-%d}.json"
        return _no_cache(JSONResponse(d, headers={"Content-Disposition": f'attachment; filename="{fname}"'}))

    @app.post("/api/config/import", dependencies=W)
    def import_config(body: dict = Body(...)):
        if not any(k in body for k in EDITABLE_SECTIONS):
            return _invalid([], "This file does not look like FlightWall settings.")
        data = {k: copy.deepcopy(body[k]) for k in EDITABLE_SECTIONS if k in body}
        with write_lock:
            cur = _cfg()
            # Keep: PIN (never imported) and network (a fixed IP from elsewhere could lock us out).
            data["network"] = cur.network.model_dump()
            data["security"] = cur.security.model_dump()
            try:
                new = Config.model_validate(data)
            except ValidationError as e:
                return _invalid(_errors(e), "The file contains invalid settings. Nothing was changed.")
            _keep_secrets(new, cur)
            cfgmod.save_config(new)
        return new.public_dict()

    @app.post("/api/config/factory-reset", dependencies=W)
    def factory_reset(body: dict = Body(default={})):
        keep_network = bool(body.get("keep_network", True))
        with write_lock:
            cur = _cfg()
            new = Config()
            if keep_network:
                new.network = cur.network
            cfgmod.save_config(new)
        if not keep_network and cur.network.static_ip_enabled:
            try:
                network.clear_static_ip()
            except network.NetworkError:
                pass
        sessions.clear()  # PIN is removed by the reset
        resp = JSONResponse(new.public_dict())
        resp.delete_cookie(auth.COOKIE, path="/")
        return resp

    # ---------------------------------------------------------- status / frame / health

    @app.get("/api/status")
    def status():
        st = ipc.read_status()
        ts = st.get("ts")
        age = round(time.time() - ts, 1) if isinstance(ts, (int, float)) else None
        st["age_s"] = age
        st["stale"] = age is None or age > health.STALE_AFTER_S
        return _no_cache(JSONResponse(st))

    @app.get("/api/frame.png")
    @app.get("/frame.png", include_in_schema=False)
    def frame():
        png = ipc.read_frame_png()
        if png is None:
            return _no_cache(Response(placeholder, status_code=404, media_type="image/png"))
        return _no_cache(Response(png, media_type="image/png"))

    @app.get("/api/health")
    def get_health():
        return _no_cache(JSONResponse({**health.get_health(), "network": _public_net_state()}))

    # ---------------------------------------------------------- commands / system

    @app.post("/api/commands", dependencies=W)
    def command(body: dict = Body(...)):
        cmd = body.get("cmd")
        if cmd not in COMMANDS:
            raise HTTPException(400, f"Unknown command. Use one of: {', '.join(sorted(COMMANDS))}")
        if cmd == "restart":
            return {"ok": True, "via": services.restart_renderer()}
        args = body.get("args") if isinstance(body.get("args"), dict) else {}
        if cmd == "test_pattern":
            try:
                secs = max(5, min(300, int(args.get("seconds", 30))))
            except (TypeError, ValueError):
                secs = 30
            ipc.send_command("test_pattern", seconds=secs)
        else:
            ipc.send_command(cmd)
        return {"ok": True}

    @app.post("/api/system/reboot", dependencies=W)
    def reboot():
        started = services.reboot()
        return {"ok": True, "simulated": not started}

    @app.get("/api/update/check")
    def update_check():
        return _no_cache(JSONResponse(services.update_check()))

    @app.get("/api/update/status")
    def update_status():
        return _no_cache(JSONResponse(services.update_state()))

    @app.post("/api/update/install", dependencies=W)
    def update_install():
        res = services.update_install()
        return JSONResponse(res, status_code=200 if res.get("ok") else 409)

    # ---------------------------------------------------------- geocode

    @app.get("/api/geocode")
    def geocode(q: str = "", lang: str = "en"):
        lang = lang if lang.isalpha() and len(lang) <= 5 else "en"
        try:
            return {"results": geocoder.search(q, lang), "attribution": "© OpenStreetMap contributors"}
        except GeocodeError as e:
            raise HTTPException(400, str(e)) from e

    # ---------------------------------------------------------- wifi

    def _net(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except network.NetworkError as e:
            raise HTTPException(400, str(e)) from e

    @app.get("/api/wifi")
    def wifi_state():
        cur = _net(network.current)
        return _no_cache(JSONResponse({
            "mock": network.is_mock(),
            "hotspot": network.hotspot_mode(),
            "current": cur,
            "saved": _net(network.saved),
            "static": _cfg().network.model_dump(),
            "state": _public_net_state(),
        }))

    @app.get("/api/wifi/scan")
    def wifi_scan():
        return {"mock": network.is_mock(), "from_setup_list": network.hotspot_mode(), "networks": _net(network.scan)}

    @app.post("/api/wifi/connect", dependencies=W)
    def wifi_connect(body: dict = Body(...)):
        # queued for netwatch; the outcome appears later in GET /api/wifi -> state.join
        return _net(network.connect, body.get("ssid"), body.get("password", ""), bool(body.get("hidden")))

    @app.post("/api/wifi/forget", dependencies=W)
    def wifi_forget(body: dict = Body(...)):
        _net(network.forget, body.get("uuid"))
        return {"ok": True}

    @app.post("/api/wifi/static", dependencies=W)
    def wifi_static(body: dict = Body(...)):
        enabled = bool(body.get("enabled"))
        with write_lock:
            cfg = _cfg()
            if enabled:
                res = _net(network.set_static_ip, body.get("address"), body.get("gateway"), body.get("dns"))
                cfg.network.static_ip_enabled = True
                cfg.network.static_ip = res["address"]
                cfg.network.gateway = res["gateway"]
                cfg.network.dns = " ".join(res["dns"])
            else:
                _net(network.clear_static_ip)
                res = {}
                cfg.network.static_ip_enabled = False
            cfgmod.save_config(cfg)
        ipc.send_command("show_ip")
        return {"ok": True, **res, "new_url": f"http://{res['address'].split('/')[0]}/" if enabled else None}

    return app


# ------------------------------------------------------------------ entry point

def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="FlightWall web configuration UI")
    p.add_argument("--dev", action="store_true", help="development: port 8080, localhost, access log")
    p.add_argument("--host", help="bind address (default 0.0.0.0, or 127.0.0.1 with --dev)")
    p.add_argument("--port", type=int, help="port (default 80, or 8080 with --dev)")
    a = p.parse_args(argv)
    host = a.host or ("127.0.0.1" if a.dev else "0.0.0.0")
    port = a.port or (8080 if a.dev else 80)

    import uvicorn

    uvicorn.run(create_app(), host=host, port=port, workers=1, access_log=a.dev,
                log_level="info" if a.dev else "warning", server_header=False, proxy_headers=False)


if __name__ == "__main__":
    main()
