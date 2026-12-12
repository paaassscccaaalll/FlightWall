"""Route (by callsign) and aircraft (by ICAO hex) enrichment from api.adsbdb.com.

* Lookups are non-blocking for callers: route()/aircraft() answer from the
  cache only and queue a background lookup if the key is unknown.
* One worker thread talks to adsbdb, at most ~2 requests/s (adsbdb's own limit
  is 512/min per IP; we stay far below), only for aircraft actually in range.
* Results, including "unknown" (404/400), are cached and persisted to
  cache_dir/adsbdb_*.json at most once an hour and at stop (SD wear).
* A failing lookup goes to the back of the queue, so it never blocks others.

Licence note: adsbdb's route data comes from the standing-data set of David
Taylor and Jim Mason and must not be republished as a database; we only
display individual lookups, cache them locally and never ship them.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import OrderedDict
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable

import requests

from ..models import AircraftInfo, Airline, Airport, Route
from .cache import PersistentCache
from .http import fetch as http_fetch
from .http import new_session

log = logging.getLogger(__name__)

BASE_URL = "https://api.adsbdb.com/v0"
ROUTE_TTL = 24 * 3600
ROUTE_NEG_TTL = 6 * 3600
AIRCRAFT_TTL = 30 * 24 * 3600
AIRCRAFT_NEG_TTL = 7 * 24 * 3600
MAX_PENDING = 200


# --------------------------------------------------------------------- parsing

def _s(v: Any) -> str | None:
    if isinstance(v, str):
        v = v.strip()
        return v or None
    return None


def _f(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _airport(d: Any) -> Airport | None:
    if not isinstance(d, dict):
        return None
    icao = _s(d.get("icao_code"))
    iata = _s(d.get("iata_code"))
    if not icao and not iata:
        return None
    return Airport(icao=(icao or "").upper(), iata=iata.upper() if iata else None, name=_s(d.get("name")),
                   city=_s(d.get("municipality")), country=_s(d.get("country_iso_name")),
                   lat=_f(d.get("latitude")), lon=_f(d.get("longitude")))


def parse_route(body: Any) -> Route | None:
    """adsbdb /callsign response body -> Route; None for 'unknown callsign' or junk."""
    try:
        fr = body["response"]["flightroute"]
    except (TypeError, KeyError):
        return None
    if not isinstance(fr, dict) or not _s(fr.get("callsign")):
        return None
    al = fr.get("airline")
    airline = None
    if isinstance(al, dict):
        airline = Airline(icao=_s(al.get("icao")), iata=_s(al.get("iata")), name=_s(al.get("name")),
                          callsign=_s(al.get("callsign")))
    return Route(callsign=fr["callsign"].strip().upper(),
                 flight_iata=_s(fr.get("callsign_iata")),
                 airline=airline,
                 origin=_airport(fr.get("origin")),
                 destination=_airport(fr.get("destination")))


def parse_aircraft(body: Any) -> AircraftInfo | None:
    """adsbdb /aircraft response body -> AircraftInfo; None for 'unknown aircraft'."""
    try:
        a = body["response"]["aircraft"]
    except (TypeError, KeyError):
        return None
    if not isinstance(a, dict) or not _s(a.get("mode_s")):
        return None
    return AircraftInfo(hex=a["mode_s"].strip().lower(), registration=_s(a.get("registration")),
                        type_code=_s(a.get("icao_type")), type_name=_s(a.get("type")),
                        manufacturer=_s(a.get("manufacturer")), operator=_s(a.get("registered_owner")))


# ------------------------------------------------------------- serialisation

def route_from_dict(d: dict | None) -> Route | None:
    if not d:
        return None
    return Route(callsign=d["callsign"], flight_iata=d.get("flight_iata"),
                 airline=Airline(**d["airline"]) if d.get("airline") else None,
                 origin=Airport(**d["origin"]) if d.get("origin") else None,
                 destination=Airport(**d["destination"]) if d.get("destination") else None)


def info_from_dict(d: dict | None) -> AircraftInfo | None:
    return AircraftInfo(**d) if d else None


# -------------------------------------------------------------------- client

_CALLSIGN_RE = re.compile(r"^[A-Z0-9]{4,8}$")   # adsbdb answers 400 for anything else
_HEX_RE = re.compile(r"^[0-9a-f]{6}$")


class TransientError(Exception):
    pass


class AdsbdbClient:
    """Cached, rate-limited, background adsbdb lookups."""

    FLUSH_INTERVAL_S = 3600.0

    def __init__(self, cache_dir: Path | None = None, session: requests.Session | None = None,
                 min_gap_s: float = 0.5, clock: Callable[[], float] = time.time,
                 mono: Callable[[], float] = time.monotonic):
        self.session = session or new_session()
        self.min_gap_s = min_gap_s
        self.clock = clock
        self.mono = mono
        self.routes = PersistentCache(cache_dir / "adsbdb_routes.json" if cache_dir else None,
                                      max_entries=5000, flush_interval=self.FLUSH_INTERVAL_S,
                                      clock=clock, mono=mono)
        self.aircraft_cache = PersistentCache(cache_dir / "adsbdb_aircraft.json" if cache_dir else None,
                                              max_entries=10000, flush_interval=self.FLUSH_INTERVAL_S,
                                              clock=clock, mono=mono)
        self._pending: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._cv = threading.Condition()
        self._thread: threading.Thread | None = None
        self._stop = False
        self._backoff_until = 0.0      # monotonic
        self._consecutive_errors = 0
        self._last_request = -1e18     # monotonic
        self.calls = 0
        self.failures = 0
        self.last_success: float | None = None   # wall, for display
        self.last_error: str | None = None
        self.last_error_at: float | None = None  # wall, for display

    # -- public, non-blocking ------------------------------------------------
    def route(self, callsign: str | None) -> Route | None:
        if not callsign:
            return None
        try:
            return route_from_dict(self.routes.get(callsign))
        except KeyError:
            return None

    def aircraft(self, hex_: str | None) -> AircraftInfo | None:
        if not hex_:
            return None
        try:
            return info_from_dict(self.aircraft_cache.get(hex_.lower()))
        except KeyError:
            return None

    def want(self, callsigns=(), hexes=()) -> None:
        """Queue lookups for keys that are not cached yet (cheap; call every poll).

        Keys adsbdb cannot answer are never queued: callsigns must be 4-8
        letters/digits, hexes real 24-bit ICAO addresses ("~..." = TIS-B).
        """
        new = []
        for cs in callsigns:
            if cs and _CALLSIGN_RE.match(cs) and cs not in self.routes:
                new.append(("route", cs))
        for hx in hexes:
            hx = (hx or "").lower()
            if _HEX_RE.match(hx) and hx not in self.aircraft_cache:
                new.append(("aircraft", hx))
        if not new:
            return
        with self._cv:
            for k in new:
                if k not in self._pending and len(self._pending) < MAX_PENDING:
                    self._pending[k] = None
            self._cv.notify()

    def status(self) -> dict:
        return {"last_success": self.last_success, "last_error": self.last_error,
                "last_error_at": self.last_error_at, "calls": self.calls, "failures": self.failures,
                "pending": len(self._pending), "cached_routes": len(self.routes),
                "cached_aircraft": len(self.aircraft_cache)}

    # -- worker ----------------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop = False
        self._thread = threading.Thread(target=self._run, name="adsbdb", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._cv:
            self._stop = True
            self._cv.notify_all()
        if self._thread:
            self._thread.join(timeout=5)
        self.flush()

    def flush(self) -> None:
        self.routes.flush()
        self.aircraft_cache.flush()

    def _run(self) -> None:
        while True:
            with self._cv:
                if self._stop:
                    return
                idle = not self._pending or self.mono() < self._backoff_until
                if idle:
                    wait = 60.0 if not self._pending else max(0.1, self._backoff_until - self.mono())
                    self._cv.wait(timeout=min(wait, 60.0))
            # Disk writes happen outside the condition lock (fsync can be slow).
            self._maybe_flush()
            if idle:
                continue
            gap = self.min_gap_s - (self.mono() - self._last_request)
            if gap > 0:
                time.sleep(gap)   # polite spacing between requests
            try:
                self.process_one()
            except Exception:  # never let the worker die
                log.exception("adsbdb worker error")

    def _maybe_flush(self) -> None:
        try:
            self.routes.maybe_flush()
            self.aircraft_cache.maybe_flush()
        except Exception:
            log.exception("adsbdb cache flush failed")

    def process_one(self) -> bool:
        """Do one queued lookup synchronously. Returns False if nothing was pending."""
        with self._cv:
            if not self._pending:
                return False
            kind, key = next(iter(self._pending))
        self._last_request = self.mono()
        self.calls += 1
        try:
            if kind == "route":
                status, body = self._get(f"{BASE_URL}/callsign/{key}")
                r = parse_route(body) if status == 200 else None
                self.routes.set(key, asdict(r) if r else None, ROUTE_TTL if r else ROUTE_NEG_TTL)
            else:
                status, body = self._get(f"{BASE_URL}/aircraft/{key}")
                a = parse_aircraft(body) if status == 200 else None
                self.aircraft_cache.set(key, asdict(a) if a else None, AIRCRAFT_TTL if a else AIRCRAFT_NEG_TTL)
        except TransientError as e:
            # Move the item to the back of the queue so one bad key never blocks
            # the others, and back off for everyone (server may be struggling).
            with self._cv:
                if (kind, key) in self._pending:
                    self._pending.move_to_end((kind, key))
            self.failures += 1
            self._consecutive_errors += 1
            self.last_error, self.last_error_at = f"adsbdb: {e}", self.clock()
            delay = min(600.0, 30.0 * 2 ** (self._consecutive_errors - 1))
            self._backoff_until = self.mono() + delay
            log.warning("adsbdb lookup %s %s failed: %s (backing off %.0f s)", kind, key, e, delay)
            return True
        with self._cv:
            self._pending.pop((kind, key), None)
        self._consecutive_errors = 0
        self.last_success = self.clock()
        return True

    def _get(self, url: str) -> tuple[int, Any]:
        """(status, json) for 200 and permanent 4xx; TransientError for anything worth retrying.

        4xx other than 429 (e.g. 404 unknown, 400 "invalid callsign") mean the
        answer will not change soon: cached as negative by the caller.
        """
        try:
            r = http_fetch(self.session, "GET", url)
        except requests.RequestException as e:
            raise TransientError(type(e).__name__) from e
        if r.status_code == 429 or r.status_code >= 500:
            raise TransientError(f"HTTP {r.status_code}")
        if 400 <= r.status_code < 500:
            return r.status_code, None
        if r.status_code != 200:
            raise TransientError(f"HTTP {r.status_code}")
        try:
            return 200, r.json()
        except ValueError:
            # A 200 with garbage: treat like unknown rather than retrying forever.
            return 200, None
