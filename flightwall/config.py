"""Configuration schema (single source of truth) plus atomic load/save.

The web process is the only writer. The renderer polls the file's mtime
(see ConfigWatcher) and applies changes within ~1 s; no restart needed.
Matrix hardware options are the exception: changing them makes the renderer
re-initialise the matrix itself.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

from . import paths
from .safeio import read_regular, read_regular_text

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
BRIGHTNESS_HARD_MAX = 70  # power budget: 4 A shared by panel and Pi
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

# Display modes the rotation can contain (ids used in config + renderer registry).
ALL_MODES = ["overhead", "radar", "board", "stats", "destination", "fares"]


class _M(BaseModel):
    model_config = {"extra": "ignore", "validate_assignment": True}


class Location(_M):
    label: str = Field("Home", max_length=40)
    lat: float = Field(47.3769, ge=-90, le=90)
    lon: float = Field(8.5417, ge=-180, le=180)
    radius_km: float = Field(15.0, ge=1, le=50)
    alt_min_ft: int = Field(0, ge=0, le=60000)
    alt_max_ft: int = Field(45000, ge=0, le=60000)
    hide_ground: bool = True


class NightMode(_M):
    enabled: bool = True
    start: str = "23:00"
    end: str = "07:00"
    action: Literal["dim", "off"] = "dim"
    brightness: int = Field(10, ge=1, le=BRIGHTNESS_HARD_MAX)

    @field_validator("start", "end")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        if not _HHMM.match(v):
            raise ValueError("time must be HH:MM (24h)")
        return v


class Theme(_M):
    # Hex colours; kept saturated-but-not-white to respect the power budget.
    primary: str = "#FFB000"    # amber: airline / flight number
    secondary: str = "#00C8FF"  # cyan: route
    accent: str = "#7CFF4F"     # green: details line
    muted: str = "#606060"
    alert: str = "#FF3030"

    @field_validator("*")
    @classmethod
    def _hex(cls, v: str) -> str:
        if not re.match(r"^#[0-9A-Fa-f]{6}$", v):
            raise ValueError("colour must be #RRGGBB")
        return v.upper()


class Display(_M):
    modes: list[str] = Field(default_factory=lambda: ["overhead", "radar", "board", "stats"])
    rotation_seconds: int = Field(10, ge=3, le=120)
    # compass direction shown "up" on the radar screen (match the wall / viewer); 0 = north-up
    radar_up_deg: int = Field(0, ge=0, lt=360)
    # well-known places (cities, mountains, airports) as faint reference points on the radar
    radar_landmarks: bool = True
    # metric: altitude m, speed km/h, distance km
    # imperial: ft, mph, mi
    # aviation: flight level / ft, kt, nm
    units: Literal["metric", "imperial", "aviation"] = "aviation"
    brightness: int = Field(50, ge=1, le=BRIGHTNESS_HARD_MAX)
    clock_24h: bool = True
    # bigger, upper-case text for reading from across the room (off = denser layouts)
    large_text: bool = True
    boot_info_seconds: int = Field(30, ge=0, le=300)  # IP + QR screen on boot / IP change
    night: NightMode = Field(default_factory=NightMode)
    theme: Theme = Field(default_factory=Theme)

    @field_validator("modes")
    @classmethod
    def _modes(cls, v: list[str]) -> list[str]:
        out = []
        for m in v:
            if m not in ALL_MODES:
                raise ValueError(f"unknown mode {m!r}")
            if m not in out:
                out.append(m)
        return out


class Watchlist(_M):
    registrations: list[str] = Field(default_factory=list)  # e.g. HB-ZRA
    types: list[str] = Field(default_factory=lambda: ["A388", "B744", "B748", "A124", "A225", "C5M", "B52"])
    airlines: list[str] = Field(default_factory=list)       # ICAO codes, e.g. SWR
    callsigns: list[str] = Field(default_factory=list)      # prefixes, e.g. SAREX, REGA

    @field_validator("*")
    @classmethod
    def _upper(cls, v: list[str]) -> list[str]:
        return [s.strip().upper() for s in v if s.strip()]


class Widgets(_M):
    rare_alert: bool = True
    include_military: bool = True
    include_helicopters: bool = True
    watchlist: Watchlist = Field(default_factory=Watchlist)
    emergency_alert: bool = True
    destination_weather: bool = True  # "where is it going?"
    idle_weather: bool = True
    stats: bool = True
    board: bool = True
    # "Cheapest seat on this route" (Travelpayouts, needs api_keys["travelpayouts"]; else QR link only)
    fare_finder: bool = True
    fare_currency: Literal["CHF", "EUR", "USD", "GBP"] = "CHF"
    airline_logos: bool = True  # fetched at runtime into the cache dir, never bundled


class OpenSky(_M):
    client_id: str = ""
    client_secret: str = ""


class Data(_M):
    poll_seconds: int = Field(12, ge=10, le=120)
    # Failover order. adsbfi: keyless, 1 req/s; adsblol: keyless 500 req/day per IP;
    # airplaneslive: paid key only; opensky: only with client credentials.
    # See docs/DATA_SOURCES.md.
    position_providers: list[str] = Field(default_factory=lambda: ["adsbfi", "adsblol", "airplaneslive", "opensky"])
    opensky: OpenSky = Field(default_factory=OpenSky)
    # Optional per-provider API keys, e.g. {"adsblol": "..."}. Stored only on the device.
    api_keys: dict[str, str] = Field(default_factory=dict)


# Values accepted by hzeller/rpi-rgb-led-matrix (lib/hardware-mapping.c, lib/options-initialize.cc,
# lib/multiplex-mappers.cc, lib/framebuffer.cc). Anything else makes the C++ library abort(),
# which would crash-loop the renderer with a dark panel, so the schema rejects it up front.
HardwareMappingName = Literal["regular", "adafruit-hat", "adafruit-hat-pwm", "regular-pi1", "classic",
                              "classic-pi1", "compute-module"]
PanelType = Literal["", "FM6126A", "FM6127"]
RgbSequence = Literal["RGB", "RBG", "GRB", "GBR", "BRG", "BGR"]


class Matrix(_M):
    backend: Literal["auto", "hardware", "emulator"] = "auto"
    rows: int = Field(64, ge=8, le=64)
    cols: int = Field(128, ge=16, le=256)
    chain_length: int = Field(1, ge=1, le=8)
    parallel: int = Field(1, ge=1, le=3)
    hardware_mapping: HardwareMappingName = "adafruit-hat"  # "adafruit-hat-pwm" with the GPIO4-18 jumper
    gpio_slowdown: int = Field(2, ge=0, le=5)
    pwm_bits: int = Field(7, ge=1, le=11)
    pwm_lsb_nanoseconds: int = Field(130, ge=50, le=3000)
    pwm_dither_bits: int = Field(0, ge=0, le=2)
    limit_refresh_rate_hz: int = Field(0, ge=0, le=500)
    panel_type: PanelType = ""   # leave empty unless the panel needs FM6126A/FM6127 init
    multiplexing: int = Field(0, ge=0, le=24)       # 0 = direct; upstream mux mappers 1..24
    row_address_type: int = Field(0, ge=0, le=5)
    scan_mode: int = Field(0, ge=0, le=1)           # 0 progressive, 1 interlaced
    led_rgb_sequence: RgbSequence = "RGB"           # fix swapped colours
    disable_hardware_pulsing: bool = False
    show_refresh_rate: bool = False
    fps: int = Field(30, ge=5, le=60)  # renderer frame rate
    rotate_180: bool = False           # panel mounted upside down (applied live, no restart)

    @field_validator("panel_type", "led_rgb_sequence", mode="before")
    @classmethod
    def _upper(cls, v):
        return v.strip().upper() if isinstance(v, str) else v


class Network(_M):
    static_ip_enabled: bool = False
    static_ip: str = ""       # CIDR, e.g. 192.168.1.50/24
    gateway: str = ""
    dns: str = ""
    hotspot_ssid: str = "FlightWall-Setup"


class Security(_M):
    # PBKDF2 hash "pbkdf2$<iterations>$<salt_hex>$<hash_hex>"; empty = no PIN.
    pin_hash: str = ""


class Config(_M):
    schema_version: int = SCHEMA_VERSION
    location: Location = Field(default_factory=Location)
    display: Display = Field(default_factory=Display)
    widgets: Widgets = Field(default_factory=Widgets)
    data: Data = Field(default_factory=Data)
    matrix: Matrix = Field(default_factory=Matrix)
    network: Network = Field(default_factory=Network)
    security: Security = Field(default_factory=Security)

    def public_dict(self) -> dict:
        """Config as sent to the browser: secrets removed."""
        d = self.model_dump()
        d["security"] = {"pin_set": bool(self.security.pin_hash)}
        d["data"]["opensky"]["client_secret"] = "********" if self.data.opensky.client_secret else ""
        d["data"]["api_keys"] = {k: "********" for k, v in self.data.api_keys.items() if v}
        return d


# --------------------------------------------------------------------------- io

def atomic_write_text(path: Path, text: str) -> None:
    """Write via temp file + fsync + rename so a power cut never leaves a torn file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_secrets() -> dict:
    """Secrets file content: {"api_keys": {name: key}, "opensky": {"client_id", "client_secret"}}.
    Missing or broken file -> {} (never crash)."""
    try:
        d = json.loads(read_regular(paths.secrets_file(), 256 * 1024))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _secret_api_keys(sec: dict) -> dict[str, str]:
    keys = sec.get("api_keys")
    if not isinstance(keys, dict):
        return {}
    return {str(k): str(v) for k, v in keys.items() if isinstance(v, str) and v.strip()}


def _secret_opensky(sec: dict) -> dict[str, str]:
    o = sec.get("opensky")
    if not isinstance(o, dict):
        return {}
    return {k: str(o[k]) for k in ("client_id", "client_secret") if isinstance(o.get(k), str) and o[k].strip()}


def apply_secrets(cfg: Config) -> Config:
    """Fill in keys from the secrets file. Values set in the config itself (via the
    web UI) take precedence; secrets-file values are never written to config.json."""
    sec = load_secrets()
    for k, v in _secret_api_keys(sec).items():
        if not cfg.data.api_keys.get(k):
            cfg.data.api_keys = {**cfg.data.api_keys, k: v}
    for k, v in _secret_opensky(sec).items():
        if not getattr(cfg.data.opensky, k):
            setattr(cfg.data.opensky, k, v)
    return cfg


def load_config(path: Path | None = None) -> Config:
    """Load config (+ secrets file); on a missing or corrupt file fall back to defaults (never crash)."""
    path = path or paths.config_file()
    if not path.exists():
        return apply_secrets(Config())
    try:
        # root (renderer) reads this web-writable file: no symlinks, size-capped
        text = read_regular_text(path, 1024 * 1024)
    except (OSError, UnicodeDecodeError) as e:  # unreadable (permissions, I/O error, vanished): keep running on defaults
        log.error("config %s unreadable (%s); using defaults", path, e)
        return apply_secrets(Config())
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("config root is not an object")
    except ValueError as e:
        log.error("config %s unreadable as JSON (%s); using defaults", path, e)
        _backup_bad(path, text)
        return apply_secrets(Config())
    try:
        return apply_secrets(Config.model_validate(data))
    except ValidationError as e:
        # Keep everything that is valid; reset only the offending fields to their
        # defaults. One bad value (e.g. after a schema change in an update) must not
        # wipe the home location and all other settings.
        log.error("config %s has invalid fields, resetting only those: %s", path, e)
        _backup_bad(path, text)
        return apply_secrets(_salvage(data))


def _backup_bad(path: Path, text: str) -> None:
    """Keep one copy per distinct bad file (both processes load the config often).
    Only the web process (the config dir's owner) writes it: root services never
    write into the web-writable config dir."""
    if getattr(os, "geteuid", lambda: -1)() == 0:
        return
    import hashlib
    bak = path.with_name(f"{path.stem}.bad-{hashlib.sha256(text.encode()).hexdigest()[:8]}.json")
    if not bak.exists():
        try:
            atomic_write_text(bak, text)
        except OSError:
            pass


def _salvage(data: dict) -> Config:
    """Drop the fields pydantic rejects (deepest key of each error) until it validates."""
    import copy
    data = copy.deepcopy(data)
    for _ in range(100):
        try:
            return Config.model_validate(data)
        except ValidationError as e:
            changed = False
            for err in e.errors():
                loc = [p for p in err["loc"]]
                # stop at the first list index: drop the whole list field
                for i, p in enumerate(loc):
                    if isinstance(p, int):
                        loc = loc[:i]
                        break
                node = data
                for p in loc[:-1]:
                    node = node.get(p) if isinstance(node, dict) else None
                    if node is None:
                        break
                target = node.get(loc[-1]) if isinstance(node, dict) and loc else None
                if isinstance(target, dict) and err["type"] not in ("dict_type", "model_type"):
                    # model-level (cross-field) error, e.g. alt_min > alt_max: drop the
                    # single field whose removal fixes it, not the whole section
                    model = Config
                    for p in loc:
                        model = model.model_fields[p].annotation
                    for k in list(target):
                        trial = {kk: vv for kk, vv in target.items() if kk != k}
                        try:
                            model.model_validate(trial)
                        except (ValidationError, AttributeError, TypeError):
                            continue
                        del target[k]
                        changed = True
                        break
                    else:
                        del node[loc[-1]]
                        changed = True
                elif isinstance(node, dict) and loc and loc[-1] in node:
                    del node[loc[-1]]
                    changed = True
            if not changed:
                break
    return Config()


def save_config(cfg: Config, path: Path | None = None) -> None:
    path = path or paths.config_file()
    d = cfg.model_dump()
    # don't copy values that came from the secrets file into config.json
    sec = load_secrets()
    sk = _secret_api_keys(sec)
    d["data"]["api_keys"] = {k: v for k, v in d["data"]["api_keys"].items() if sk.get(k) != v}
    for k, v in _secret_opensky(sec).items():
        if d["data"]["opensky"][k] == v:
            d["data"]["opensky"][k] = ""
    atomic_write_text(path, json.dumps(d, indent=2))


class ConfigWatcher:
    """Cheap mtime polling; call poll() from the render loop (~every 0.5 s)."""

    def __init__(self, path: Path | None = None):
        self.path = path or paths.config_file()
        self._mtime = self._stat()
        self.config = load_config(self.path)

    def _stat(self) -> tuple[float, float]:
        out = []
        for p in (self.path, paths.secrets_file()):
            try:
                out.append(p.stat().st_mtime)
            except OSError:
                out.append(0.0)
        return tuple(out)

    def poll(self) -> Config | None:
        """Return the new Config if the file changed since last call, else None."""
        m = self._stat()
        if m == self._mtime:
            return None
        self._mtime = m
        self.config = load_config(self.path)
        return self.config
