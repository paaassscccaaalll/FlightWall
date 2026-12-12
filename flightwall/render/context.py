"""Per-frame render context handed to every screen, plus small services it uses
(theme palette, network info, non-blocking weather cache)."""

from __future__ import annotations

import logging
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from ..config import Config
from ..models import Flight
from . import draw
from .draw import Color

log = logging.getLogger(__name__)


# ------------------------------------------------------------------ palette

@dataclass(slots=True)
class Palette:
    primary: Color
    secondary: Color
    accent: Color
    muted: Color
    alert: Color
    dim: Color         # very dark grey for rules / inactive dots
    soft: Color        # light neutral for secondary text (not white: power)

    @classmethod
    def from_config(cls, cfg: Config) -> "Palette":
        th = cfg.display.theme
        return cls(
            primary=draw.rgb(th.primary), secondary=draw.rgb(th.secondary), accent=draw.rgb(th.accent),
            muted=draw.readable(draw.rgb(th.muted)), alert=draw.rgb(th.alert), dim=(34, 34, 40), soft=(170, 175, 185),
        )


# ------------------------------------------------------------------ network

@dataclass(slots=True)
class NetInfo:
    ip: str | None = None
    hostname: str = "flightwall"
    hotspot: bool = False   # we are the setup access point
    mode: str = "client"    # client | hotspot | connecting | none (from netwatch)
    ssid: str | None = None
    hotspot_ssid: str | None = None
    hotspot_password: str | None = None

    def key(self) -> tuple:
        """Changes when the boot/IP screen should be shown again."""
        return (self.mode, self.ip)


def local_ip() -> str | None:
    """Primary LAN IP via the UDP-socket trick (no packet is sent). None if offline."""
    for target in ("10.255.255.255", "8.8.8.8"):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.settimeout(0.2)
            s.connect((target, 1))
            ip = s.getsockname()[0]
            if ip and not ip.startswith(("127.", "0.")):
                return ip
        except OSError:
            pass
        finally:
            s.close()
    return None


def _read_netwatch() -> dict:
    try:
        from ..system.netwatch import read_network_state
        return read_network_state() or {}
    except Exception:
        return {}


def net_info() -> NetInfo:
    """Network state from the WiFi watchdog (network.json) if it runs, else the socket trick."""
    try:
        host = socket.gethostname().split(".")[0] or "flightwall"
    except OSError:
        host = "flightwall"
    st = _read_netwatch()
    mode = st.get("mode")
    if mode in ("client", "hotspot", "connecting", "none"):
        ip = st.get("ip") or (local_ip() if mode == "client" else None)
        return NetInfo(ip=ip, hostname=host, hotspot=(mode == "hotspot"), mode=mode, ssid=st.get("ssid"),
                       hotspot_ssid=st.get("hotspot_ssid"), hotspot_password=st.get("hotspot_password"))
    ip = local_ip()
    return NetInfo(ip=ip, hostname=host, mode="client" if ip else "none")


# ------------------------------------------------------------------ weather

def _default_weather_fn() -> Callable[[float, float], Any] | None:
    try:
        from ..data.weather import get_weather  # type: ignore[attr-defined]
        return get_weather
    except Exception:  # module not there yet / import error: weather is optional
        return None


class WeatherCache:
    """Non-blocking wrapper: get() returns the last known value immediately and
    refreshes in a background thread (the provider itself caches ~15 min)."""

    def __init__(self, fn: Callable[[float, float], Any] | None = None, refresh_s: float = 600.0):
        self._fn = fn if fn is not None else _default_weather_fn()
        self._refresh = refresh_s
        self._data: dict[tuple[float, float], tuple[float, Any]] = {}
        self._pending: set[tuple[float, float]] = set()
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        return self._fn is not None

    def get(self, lat: float | None, lon: float | None) -> Any | None:
        if self._fn is None or lat is None or lon is None:
            return None
        key = (round(lat, 2), round(lon, 2))
        now = time.monotonic()
        with self._lock:
            hit = self._data.get(key)
            stale = hit is None or now - hit[0] > self._refresh
            if stale and key not in self._pending and len(self._pending) < 4:
                self._pending.add(key)
                threading.Thread(target=self._fetch, args=(key,), daemon=True, name="weather").start()
        return hit[1] if hit else None

    def _fetch(self, key: tuple[float, float]) -> None:
        val = None
        try:
            val = self._fn(key[0], key[1])  # type: ignore[misc]
        except Exception as e:  # never let weather break the display
            log.debug("weather fetch failed: %s", e)
        with self._lock:
            old = self._data.get(key)
            stamp = time.monotonic()
            if val is None:
                # provider has nothing yet (it may fetch in the background): retry soon
                stamp -= max(0.0, self._refresh - 15.0)
                if old is not None:
                    val = old[1]
            self._data[key] = (stamp, val)
            if len(self._data) > 64:
                self._data.pop(next(iter(self._data)))
            self._pending.discard(key)


def weather_fields(w: Any) -> tuple[float | None, int | None, bool]:
    """(temperature °C, WMO code, is_day) from whatever Weather object/dict we get."""
    if w is None:
        return None, None, True

    def g(*names):
        for n in names:
            v = w.get(n) if isinstance(w, dict) else getattr(w, n, None)
            if v is not None:
                return v
        return None

    temp = g("temp_c", "temperature_c", "temperature", "temp")
    code = g("weather_code", "code", "wmo_code", "weathercode")
    day = g("is_day")
    try:
        temp = float(temp) if temp is not None else None
    except (TypeError, ValueError):
        temp = None
    try:
        code = int(code) if code is not None else None
    except (TypeError, ValueError):
        code = None
    return temp, code, (bool(day) if day is not None else True)


# ------------------------------------------------------------------ context

@dataclass
class RenderContext:
    config: Config
    palette: Palette
    flights: list[Flight] = field(default_factory=list)
    online: bool = True
    stats: dict = field(default_factory=dict)
    now: datetime = field(default_factory=datetime.now)  # local wall clock
    mono: float = field(default_factory=time.monotonic)  # monotonic seconds
    net: NetInfo = field(default_factory=NetInfo)
    weather: WeatherCache | None = None
    night: bool = False
    clock_ok: bool = True           # False until NTP synced (Pi has no RTC): show "--:--"
    focus_hex: str | None = None    # rare alert asks overhead to show this aircraft next
    alert_flight: Flight | None = None  # flight the alert screens are about
    # hex -> (Fare | None, search URL | None) for routed flights in range (fares screen)
    fares: dict = field(default_factory=dict)
    # prepared airline logos (draw.Logo): flight hex -> logo, "@" + airline IATA -> logo
    logos: dict = field(default_factory=dict)

    @property
    def units(self) -> str:
        return self.config.display.units

    @property
    def large(self) -> bool:
        """config.display.large_text: >= 5x7 text only, 5x7 only in upper case."""
        return bool(getattr(self.config.display, "large_text", True))

    def _logos_on(self) -> bool:
        return bool(self.logos) and bool(getattr(self.config.widgets, "airline_logos", True))

    def flight_logo(self, f: Flight | None):
        """Prepared logo of the flight's airline, or None (widget off / not downloaded yet)."""
        if f is None or not self._logos_on():
            return None
        return self.logos.get(f.aircraft.hex)

    def airline_logo(self, iata: str | None):
        if not iata or not self._logos_on():
            return None
        return self.logos.get("@" + str(iata).strip().upper())

    def home_weather(self) -> Any | None:
        if self.weather is None:
            return None
        loc = self.config.location
        return self.weather.get(loc.lat, loc.lon)
