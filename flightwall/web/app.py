"""FlightWall web UI + JSON API (FastAPI, one uvicorn worker).

Run:
    python -m flightwall.web.app --dev        # http://127.0.0.1:8080  (/dev = big 10 fps preview)
    flightwall-web                            # Pi: 0.0.0.0:80 (needs CAP_NET_BIND_SERVICE)

No login (LAN-only home device). Every request passes web/guard.py first: Host allowlist
(DNS rebinding; captive-portal redirect in hotspot mode), `X-FlightWall: 1` + Origin check on
mutating requests, body-size limits, security headers.

API overview (JSON):
    GET  /api/meta                     version, mode ids, limits, dev flags
    GET  /api/config                   Config.public_dict() (secrets masked as "********")
    PUT  /api/config {section: {...}}  partial update (only changed keys), validated, atomic save
    GET  /api/config/export            download (no secrets)
    POST /api/config/import            body = exported JSON (max 256 KB)
    POST /api/config/factory-reset {keep_network}
    GET  /api/status                   renderer status.json + {stale, age_s}
    GET  /api/frame.png                current frame (404 + placeholder image if none)
    GET  /api/health                   system/health.py + netwatch state
    POST /api/commands {cmd, args}     restart | show_ip | test_pattern
    POST /api/system/reboot
    GET  /api/update/check             {current, latest, available}; cached 60 s; 503 "busy"
    POST /api/update/install           start deploy/update.sh detached (409 if one runs)
    GET  /api/update/status            update.sh progress {phase, message, ts}
    GET  /api/geocode?q=               address -> [{label, lat, lon}] (Nominatim, cached; 503 busy)
    GET  /api/wifi   GET /api/wifi/scan   POST /api/wifi/connect | /api/wifi/forget
    GET  /api/network/static-ip        state of the last address change
    POST /api/network/static-ip {enabled, address, gateway, dns}
    POST /api/network/static-ip/confirm   keep the new fixed address (else rollback after 120 s)

Slow endpoints are single-flight: one computation at a time, a short cache, and either the
last value or 503 {"detail": "busy"} for concurrent callers, so worker threads never pile up.
"""

from __future__ import annotations

import argparse
import copy
import struct
import threading
import time
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from .. import __version__, config as cfgmod, ipc
from ..config import ALL_MODES, BRIGHTNESS_HARD_MAX, Config
from ..system import health, netwatch, network, services
from .geocode import GeocodeBusy, GeocodeError, Geocoder
from .guard import GuardMiddleware, HostAllowlist

STATIC_DIR = Path(__file__).resolve().parent / "static"
EDITABLE_SECTIONS = ("location", "display", "widgets", "data", "matrix")  # network: via /api/network/*
SECRET_MASK = "********"
COMMANDS = {"restart", "show_ip", "test_pattern"}
UPDATE_CHECK_TTL_S = 60.0
SCAN_TTL_S = 10.0
WIFI_TTL_S = 2.0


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


class Busy(Exception):
    pass


class SingleFlight:
    """Run fn at most once at a time; cache its result for ttl seconds.
    A concurrent caller gets the last value (stale_ok) or Busy."""

    def __init__(self, fn: Callable[[], Any], ttl: float, stale_ok: bool = True,
                 cacheable: Callable[[Any], bool] = lambda v: True):
        self.fn, self.ttl, self.stale_ok, self.cacheable = fn, ttl, stale_ok, cacheable
        self._run = threading.Lock()
        self._lock = threading.Lock()
        self._val: Any = None
        self._ts = 0.0

    def __call__(self) -> Any:
        with self._lock:
            if self._ts and time.monotonic() - self._ts < self.ttl:
                return self._val
            last = self._val if self._ts else None
        if not self._run.acquire(blocking=False):
            if self.stale_ok and last is not None:
                return last
            raise Busy()
        try:
            v = self.fn()
            if self.cacheable(v):
                with self._lock:
                    self._val, self._ts = v, time.monotonic()
            return v
        finally:
            self._run.release()

    def invalidate(self) -> None:
        with self._lock:
            self._ts = 0.0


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


def _resolve_secrets(new: Config, cur: Config, blank_keeps: bool) -> None:
    """The mask always means "keep the existing secret" and is never stored itself.
    blank_keeps (import): an empty secret keeps the current one too, because exports blank them
    (for OpenSky only while the client id is unchanged)."""
    osk = new.data.opensky
    if osk.client_secret == SECRET_MASK:
        osk.client_secret = cur.data.opensky.client_secret
    elif blank_keeps and not osk.client_secret and osk.client_id == cur.data.opensky.client_id:
        osk.client_secret = cur.data.opensky.client_secret
    keys: dict[str, str] = {}
    for k, v in new.data.api_keys.items():
        keys[k] = cur.data.api_keys.get(k, "") if v == SECRET_MASK else v
    if blank_keeps:
        for k, v in cur.data.api_keys.items():
            if v and not keys.get(k):
                keys[k] = v
    new.data.api_keys = {k: v for k, v in keys.items() if v and v != SECRET_MASK}


def _public_net_state() -> dict:
    """netwatch state without the hotspot password (that is shown on the panel only)."""
    st = netwatch.read_network_state()
    st.pop("hotspot_password", None)
    return st


# ------------------------------------------------------------------ app

def create_app() -> FastAPI:
    app = FastAPI(title="FlightWall", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(GuardMiddleware, allowlist=HostAllowlist())
    geocoder = Geocoder()
    write_lock = threading.Lock()
    placeholder = _placeholder_png()
    app.state.geocoder = geocoder

    def _wifi_snapshot() -> dict:
        return {"current": network.current(), "saved": network.saved()}

    update_check_sf = SingleFlight(services.update_check, UPDATE_CHECK_TTL_S, stale_ok=False,
                                   cacheable=lambda v: "error" not in v)
    scan_sf = SingleFlight(network.scan, SCAN_TTL_S)
    wifi_sf = SingleFlight(_wifi_snapshot, WIFI_TTL_S)
    health_sf = SingleFlight(lambda: health.get_health(use_cache=False), 2.0)
    app.state.single_flights = (update_check_sf, scan_sf, wifi_sf, health_sf)

    def busy() -> JSONResponse:
        return JSONResponse({"detail": "busy"}, status_code=503, headers={"Retry-After": "2"})

    def _cfg() -> Config:
        return cfgmod.load_config()

    # ---------------------------------------------------------- pages

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/dev", include_in_schema=False)
    def dev_page():
        return FileResponse(STATIC_DIR / "dev.html")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(STATIC_DIR / "icon.svg", media_type="image/svg+xml")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/api/meta")
    def meta():
        return {
            "version": health.version(),
            "modes": ALL_MODES,
            "brightness_max": BRIGHTNESS_HARD_MAX,
            "network_mock": network.is_mock(),
            "geocoder": Geocoder.base_url() is not None,
            "static_confirm_s": int(network.STATIC_CONFIRM_S),
        }

    # ---------------------------------------------------------- config

    @app.get("/api/config")
    def get_config():
        return _no_cache(JSONResponse(_cfg().public_dict()))

    @app.put("/api/config")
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
            _resolve_secrets(new, cur, blank_keeps=False)
            cfgmod.save_config(new)
        return new.public_dict()

    @app.get("/api/config/export")
    def export_config():
        d = _cfg().model_dump()
        d.pop("security", None)
        d["data"]["opensky"]["client_secret"] = ""
        d["data"]["api_keys"] = {k: "" for k in d["data"].get("api_keys", {})}
        d["_flightwall_export"] = {"version": __version__, "exported_at": datetime.now().isoformat(timespec="seconds")}
        fname = f"flightwall-settings-{datetime.now():%Y-%m-%d}.json"
        return _no_cache(JSONResponse(d, headers={"Content-Disposition": f'attachment; filename="{fname}"'}))

    @app.post("/api/config/import")
    def import_config(body: dict = Body(...)):
        if not any(k in body for k in EDITABLE_SECTIONS):
            return _invalid([], "This file does not look like FlightWall settings.")
        data = {k: copy.deepcopy(body[k]) for k in EDITABLE_SECTIONS if k in body}
        with write_lock:
            cur = _cfg()
            # network is never imported: a fixed IP from elsewhere could make the device unreachable
            data["network"] = cur.network.model_dump()
            data["security"] = cur.security.model_dump()
            try:
                new = Config.model_validate(data)
            except ValidationError as e:
                return _invalid(_errors(e), "The file contains invalid settings. Nothing was changed.")
            if new.location.alt_min_ft > new.location.alt_max_ft:
                return _invalid([{"field": "location.alt_min_ft", "msg": "minimum altitude is above the maximum"}],
                                "The file contains invalid settings. Nothing was changed.")
            _resolve_secrets(new, cur, blank_keeps=True)
            cfgmod.save_config(new)
        return new.public_dict()

    @app.post("/api/config/factory-reset")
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
        return new.public_dict()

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
        try:
            h = health_sf()
        except Busy:
            return busy()
        return _no_cache(JSONResponse({**h, "network": _public_net_state()}))

    # ---------------------------------------------------------- commands / system

    @app.post("/api/commands")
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

    @app.post("/api/system/reboot")
    def reboot():
        started = services.reboot()
        return {"ok": True, "simulated": not started}

    @app.get("/api/update/check")
    def update_check():
        try:
            res = update_check_sf()
        except Busy:
            return busy()
        if res.get("error") == "busy":
            return busy()
        return _no_cache(JSONResponse(res))

    @app.get("/api/update/status")
    def update_status():
        return _no_cache(JSONResponse(services.update_state()))

    @app.post("/api/update/install")
    def update_install():
        res = services.update_install()
        if res.get("ok"):
            update_check_sf.invalidate()
        return JSONResponse(res, status_code=200 if res.get("ok") else 409 if res.get("busy") else 500)

    # ---------------------------------------------------------- geocode

    @app.get("/api/geocode")
    def geocode(q: str = "", lang: str = "en"):
        lang = lang if lang.isalpha() and len(lang) <= 5 else "en"
        try:
            return {"results": geocoder.search(q, lang), "attribution": "© OpenStreetMap contributors"}
        except GeocodeBusy:
            return busy()
        except GeocodeError as e:
            raise HTTPException(400, str(e)) from e

    # ---------------------------------------------------------- wifi / network

    def _net(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except network.NetworkError as e:
            raise HTTPException(400, str(e)) from e

    @app.get("/api/wifi")
    def wifi_state():
        try:
            snap = _net(wifi_sf)
        except Busy:
            return busy()
        return _no_cache(JSONResponse({
            "mock": network.is_mock(),
            "hotspot": network.hotspot_mode(),
            **snap,
            "static": _cfg().network.model_dump(),
            "static_change": network.static_status(),
            "state": _public_net_state(),
        }))

    @app.get("/api/wifi/scan")
    def wifi_scan():
        try:
            nets = _net(scan_sf)
        except Busy:
            return busy()
        return {"mock": network.is_mock(), "from_setup_list": network.hotspot_mode(), "networks": nets}

    @app.post("/api/wifi/connect")
    def wifi_connect(body: dict = Body(...)):
        # queued for netwatch; the outcome appears later in GET /api/wifi -> state.join
        res = _net(network.connect, body.get("ssid"), body.get("password", ""), bool(body.get("hidden")))
        wifi_sf.invalidate()
        return res

    @app.post("/api/wifi/forget")
    def wifi_forget(body: dict = Body(...)):
        _net(network.forget, body.get("uuid"))
        wifi_sf.invalidate()
        return {"ok": True}

    @app.get("/api/network/static-ip")
    def static_ip_status():
        return _no_cache(JSONResponse(network.static_status()))

    @app.post("/api/network/static-ip")
    def static_ip_apply(body: dict = Body(...)):
        if body.get("enabled"):
            # applied after this answer; rolled back after STATIC_CONFIRM_S unless confirmed
            res = _net(network.apply_static_ip, body.get("address"), body.get("gateway"), body.get("dns"))
            wifi_sf.invalidate()
            return {"ok": True, **res}
        _net(network.clear_static_ip)
        with write_lock:
            cfg = _cfg()
            cfg.network.static_ip_enabled = False
            cfgmod.save_config(cfg)
        wifi_sf.invalidate()
        ipc.send_command("show_ip")
        return {"ok": True, "state": "applying"}

    @app.post("/api/network/static-ip/confirm")
    def static_ip_confirm():
        new = _net(network.confirm_static_ip)
        with write_lock:  # persisted only now that the new address is proven reachable
            cfg = _cfg()
            cfg.network.static_ip_enabled = True
            cfg.network.static_ip = new["addresses"]
            cfg.network.gateway = new["gateway"]
            cfg.network.dns = " ".join(new["dns"])
            cfgmod.save_config(cfg)
        wifi_sf.invalidate()
        return {"ok": True, "state": "confirmed"}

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
