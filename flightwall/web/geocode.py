"""Address search ("type an address") proxied through the device.

Uses OpenStreetMap Nominatim, whose usage policy
(https://operations.osmfoundation.org/policies/nominatim/, checked 2026-12)
allows occasional, user-triggered lookups if the client
  * sends at most 1 request per second       -> one fetch at a time + min interval below
  * identifies itself with a custom User-Agent -> USER_AGENT
  * caches results                            -> in-memory LRU cache
  * does not do autocomplete / bulk queries   -> the UI only searches on a button press
  * shows attribution ("© OpenStreetMap contributors") -> shown under the results in the UI
  * can be switched off without a software update -> FLIGHTWALL_GEOCODER_URL=off
    (or point it at another Nominatim-compatible server)

"lat, lon" input never reaches the network.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict
from typing import Any

from .. import __version__

DEFAULT_URL = "https://nominatim.openstreetmap.org/search"
USER_AGENT = f"FlightWall/{__version__} (DIY home flight-tracker display; low-volume user-initiated lookups)"
MIN_INTERVAL_S = 1.1
CACHE_SIZE = 200
CACHE_TTL_S = 7 * 24 * 3600
_COORD = re.compile(r"^\s*(-?\d{1,2}(?:\.\d+)?)\s*[,;\s]\s*(-?\d{1,3}(?:\.\d+)?)\s*$")


class GeocodeError(Exception):
    pass


def parse_coords(q: str) -> tuple[float, float] | None:
    m = _COORD.match(q.replace("°", ""))
    if not m:
        return None
    lat, lon = float(m.group(1)), float(m.group(2))
    if -90 <= lat <= 90 and -180 <= lon <= 180:
        return lat, lon
    return None


class GeocodeBusy(GeocodeError):
    """Another lookup is talking to the server right now; the caller answers 503."""


class Geocoder:
    """Cache lookups take a short lock only. The network fetch holds a separate, non-blocking
    "fetch slot": a second lookup while one is in flight gets GeocodeBusy instead of queueing,
    so web worker threads are never stuck behind a slow server."""

    def __init__(self):
        self._cache_lock = threading.Lock()
        self._fetch_slot = threading.Lock()
        self._last = 0.0
        self._cache: OrderedDict[str, tuple[float, list[dict[str, Any]]]] = OrderedDict()

    @staticmethod
    def base_url() -> str | None:
        url = os.environ.get("FLIGHTWALL_GEOCODER_URL", DEFAULT_URL).strip()
        return None if url.lower() in ("", "off", "none", "0") else url

    def fetch(self, url: str) -> Any:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=8) as r:  # noqa: S310 - fixed https base URL
            return json.loads(r.read(512_000).decode("utf-8"))

    def _cached(self, key: str) -> list[dict[str, Any]] | None:
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit and time.time() - hit[0] < CACHE_TTL_S:
                self._cache.move_to_end(key)
                return hit[1]
        return None

    def search(self, q: str, lang: str = "en") -> list[dict[str, Any]]:
        q = " ".join(q.split())[:200]
        if len(q) < 3:
            raise GeocodeError("Please type a bit more of the address.")
        c = parse_coords(q)
        if c:
            return [{"label": f"{c[0]:.5f}, {c[1]:.5f}", "lat": c[0], "lon": c[1]}]
        base = self.base_url()
        if not base:
            raise GeocodeError("Address search is switched off. Please enter coordinates instead.")
        key = f"{lang}|{q.lower()}"
        hit = self._cached(key)
        if hit is not None:
            return hit
        if not self._fetch_slot.acquire(blocking=False):
            raise GeocodeBusy("busy")
        try:
            hit = self._cached(key)  # filled by the lookup that just finished?
            if hit is not None:
                return hit
            wait = self._last + MIN_INTERVAL_S - time.time()  # <= 1.1 s: Nominatim's 1 req/s
            if wait > 0:
                time.sleep(wait)
            params = urllib.parse.urlencode({"q": q, "format": "jsonv2", "limit": 5, "accept-language": lang})
            try:
                data = self.fetch(f"{base}?{params}")
            except Exception as e:  # noqa: BLE001 - network errors of all kinds
                raise GeocodeError("Address search needs internet. You can type coordinates instead.") from e
            finally:
                self._last = time.time()
        finally:
            self._fetch_slot.release()
        out = []
        for item in data if isinstance(data, list) else []:
            try:
                out.append({"label": str(item.get("display_name", ""))[:160],
                            "lat": round(float(item["lat"]), 6), "lon": round(float(item["lon"]), 6)})
            except (KeyError, TypeError, ValueError):
                continue
        with self._cache_lock:
            self._cache[key] = (time.time(), out)
            while len(self._cache) > CACHE_SIZE:
                self._cache.popitem(last=False)
        return out
