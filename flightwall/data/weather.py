"""Current weather from Open-Meteo (free, keyless, non-commercial, CC BY 4.0 attribution).

get_weather(lat, lon) never raises and never blocks the caller by default:
it returns the cached value (fresh for 15 min) and, if that is missing or
stale, starts a background fetch. The renderer simply calls it every frame or
screen and gets data a moment later. Pass block=True to wait for the request
(e.g. in scripts or tests).
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable

import requests

from .http import fetch as http_fetch
from .http import new_session

log = logging.getLogger(__name__)

URL = "https://api.open-meteo.com/v1/forecast"
TTL_S = 15 * 60
STALE_OK_S = 2 * 3600       # serve an old value this long if refreshing fails
RETRY_AFTER_FAIL_S = 120    # don't hammer the API for a location that just failed
MAX_ENTRIES = 64


@dataclass(slots=True)
class Weather:
    temp_c: float | None
    weather_code: int | None
    description: str            # short, fits a 128 px panel: "Sunny", "Rain", ...
    is_day: bool
    utc_offset_seconds: int     # local time at that place = utc + offset
    fetched_at: float
    timezone: str | None = None
    pressure_hpa: float | None = None   # mean sea-level pressure (QNH-like), for altitude correction


# WMO weather interpretation codes -> short text (day, night).
_WMO: dict[int, tuple[str, str]] = {
    0: ("Sunny", "Clear"),
    1: ("Mostly sunny", "Mostly clear"),
    2: ("Partly cloudy", "Partly cloudy"),
    3: ("Overcast", "Overcast"),
    45: ("Fog", "Fog"), 48: ("Fog", "Fog"),
    51: ("Drizzle", "Drizzle"), 53: ("Drizzle", "Drizzle"), 55: ("Drizzle", "Drizzle"),
    56: ("Frz drizzle", "Frz drizzle"), 57: ("Frz drizzle", "Frz drizzle"),
    61: ("Light rain", "Light rain"), 63: ("Rain", "Rain"), 65: ("Heavy rain", "Heavy rain"),
    66: ("Frz rain", "Frz rain"), 67: ("Frz rain", "Frz rain"),
    71: ("Light snow", "Light snow"), 73: ("Snow", "Snow"), 75: ("Heavy snow", "Heavy snow"),
    77: ("Snow grains", "Snow grains"),
    80: ("Showers", "Showers"), 81: ("Showers", "Showers"), 82: ("Heavy showers", "Heavy showers"),
    85: ("Snow showers", "Snow showers"), 86: ("Snow showers", "Snow showers"),
    95: ("Thunderstorm", "Thunderstorm"), 96: ("T-storm, hail", "T-storm, hail"),
    99: ("T-storm, hail", "T-storm, hail"),
}


def describe(code: int | None, is_day: bool = True) -> str:
    if code is None or code not in _WMO:
        return "?"
    return _WMO[code][0 if is_day else 1]


def _pressure(v) -> float | None:
    """Plausible sea-level pressure in hPa, else None."""
    return float(v) if isinstance(v, (int, float)) and 900.0 <= v <= 1090.0 else None


def parse_open_meteo(body: dict, fetched_at: float | None = None) -> Weather | None:
    try:
        cur = body["current"]
        code = cur.get("weather_code")
        code = int(code) if isinstance(code, (int, float)) else None
        is_day = bool(cur.get("is_day", 1))
        temp = cur.get("temperature_2m")
        return Weather(
            temp_c=float(temp) if isinstance(temp, (int, float)) else None,
            weather_code=code,
            description=describe(code, is_day),
            is_day=is_day,
            utc_offset_seconds=int(body.get("utc_offset_seconds") or 0),
            fetched_at=fetched_at if fetched_at is not None else time.time(),
            timezone=body.get("timezone"),
            pressure_hpa=_pressure(cur.get("pressure_msl")),
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


class WeatherService:
    """Ages are measured with the monotonic clock (immune to wall-clock steps);
    Weather.fetched_at stays a wall time for display."""

    def __init__(self, session: requests.Session | None = None, clock: Callable[[], float] = time.time,
                 mono: Callable[[], float] = time.monotonic):
        self._session = session
        self.clock = clock
        self.mono = mono
        self._cache: dict[tuple[float, float], tuple[Weather, float]] = {}  # key -> (weather, mono time)
        self._failed: dict[tuple[float, float], float] = {}                 # key -> mono time
        self._inflight: set[tuple[float, float]] = set()
        self._lock = threading.Lock()

    @property
    def session(self) -> requests.Session:
        if self._session is None:
            self._session = new_session()
        return self._session

    @staticmethod
    def _key(lat: float, lon: float) -> tuple[float, float]:
        return round(lat, 2), round(lon, 2)  # ~1 km grid: shared by nearby requests

    def get(self, lat: float, lon: float, block: bool = False) -> Weather | None:
        try:
            key = self._key(float(lat), float(lon))
            now = self.mono()
            with self._lock:
                e = self._cache.get(key)
                fresh = e is not None and now - e[1] < TTL_S
                failed_at = self._failed.get(key)
                recently_failed = failed_at is not None and now - failed_at < RETRY_AFTER_FAIL_S
                start = not fresh and not recently_failed and key not in self._inflight
                if start:
                    self._inflight.add(key)
            if start:
                if block:
                    self._fetch(key)
                else:
                    threading.Thread(target=self._fetch, args=(key,), name="weather", daemon=True).start()
            with self._lock:
                e = self._cache.get(key)
            if e is not None and self.mono() - e[1] < STALE_OK_S:
                return e[0]
            return None
        except Exception:
            log.exception("get_weather failed")
            return None

    def _fetch(self, key: tuple[float, float]) -> None:
        try:
            r = http_fetch(self.session, "GET", URL, params={
                "latitude": key[0], "longitude": key[1],
                "current": "temperature_2m,weather_code,is_day,pressure_msl",
                "timezone": "auto",
            })
            r.raise_for_status()
            w = parse_open_meteo(r.json(), self.clock())
            if w is None:
                raise ValueError("unexpected Open-Meteo response")
            with self._lock:
                self._cache[key] = (w, self.mono())
                self._failed.pop(key, None)
                if len(self._cache) > MAX_ENTRIES:
                    oldest = min(self._cache, key=lambda k: self._cache[k][1])
                    del self._cache[oldest]
        except Exception as e:
            log.warning("weather fetch %s failed: %s", key, e)
            with self._lock:
                self._failed[key] = self.mono()
        finally:
            with self._lock:
                self._inflight.discard(key)


_service = WeatherService()


def get_weather(lat: float, lon: float, block: bool = False) -> Weather | None:
    """Current weather at (lat, lon) or None (unknown yet / offline). Never raises."""
    return _service.get(lat, lon, block=block)
