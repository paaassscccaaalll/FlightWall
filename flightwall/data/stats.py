"""Daily statistics (local calendar day): flights seen, records, most common airline.

Persisted to cache_dir/stats_today.json at most every 10 minutes and at stop,
restored on start if it is still the same local day.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Callable, Iterable

from ..config import atomic_write_text
from ..models import Flight
from . import airports, geo

log = logging.getLogger(__name__)

SAVE_INTERVAL_S = 600.0


def _local_day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _airline_of(f: Flight) -> tuple[str | None, str | None]:
    """(icao, display name) of the flight's airline, if known."""
    al = f.route.airline if f.route and f.route.airline else None
    if al and al.icao:
        return al.icao, al.callsign or al.name
    ref = airports.airline_from_callsign(f.aircraft.callsign)
    if ref:
        return ref.icao, ref.callsign or ref.name
    return None, None


def _rec(f: Flight, **extra) -> dict:
    return {"callsign": f.aircraft.callsign, "hex": f.aircraft.hex, "registration": f.registration,
            "type": f.type_code, **extra}


class DailyStats:
    def __init__(self, path: Path | None = None, clock: Callable[[], float] = time.time):
        self.path = path
        self.clock = clock
        self._lock = threading.Lock()
        self._last_save = clock()
        self._dirty = False
        self._reset(_local_day(clock()))
        self._load()

    def _reset(self, day: str) -> None:
        self.day = day
        self.seen: set[str] = set()
        self.airline_hexes: set[str] = set()
        self.airlines: dict[str, list] = {}   # icao -> [count, display name]
        self.highest: dict | None = None
        self.fastest: dict | None = None
        self.furthest: dict | None = None
        self.longest_route: dict | None = None

    # persistence -----------------------------------------------------------
    def _load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            if d.get("day") != self.day:
                return
            self.seen = set(d.get("seen", []))
            self.airline_hexes = set(d.get("airline_hexes", []))
            self.airlines = {k: list(v) for k, v in d.get("airlines", {}).items()}
            for k in ("highest", "fastest", "furthest", "longest_route"):
                setattr(self, k, d.get(k))
            log.info("restored today's stats (%d flights)", len(self.seen))
        except Exception as e:
            log.warning("ignoring unreadable stats file %s: %s", self.path, e)

    def save(self) -> None:
        if not self.path or not self._dirty:
            return
        with self._lock:
            d = {"day": self.day, "seen": sorted(self.seen), "airline_hexes": sorted(self.airline_hexes),
                 "airlines": self.airlines, "highest": self.highest, "fastest": self.fastest,
                 "furthest": self.furthest, "longest_route": self.longest_route}
            self._dirty = False
            self._last_save = self.clock()
        try:
            atomic_write_text(self.path, json.dumps(d, separators=(",", ":"), ensure_ascii=False))
        except OSError as e:
            log.warning("could not save stats: %s", e)

    def maybe_save(self) -> None:
        if self._dirty and self.clock() - self._last_save >= SAVE_INTERVAL_S:
            self.save()

    # update ----------------------------------------------------------------
    def update(self, flights: Iterable[Flight]) -> None:
        now = self.clock()
        with self._lock:
            day = _local_day(now)
            if day != self.day:
                log.info("new day %s: resetting stats (%d flights on %s)", day, len(self.seen), self.day)
                self._reset(day)
                self._dirty = True
            for f in flights:
                ac = f.aircraft
                if ac.on_ground:
                    continue
                if ac.hex not in self.seen:
                    self.seen.add(ac.hex)
                    self._dirty = True
                if ac.hex not in self.airline_hexes:
                    icao, name = _airline_of(f)
                    if icao:
                        self.airline_hexes.add(ac.hex)
                        e = self.airlines.setdefault(icao, [0, name])
                        e[0] += 1
                        e[1] = e[1] or name
                        self._dirty = True
                if ac.alt_ft is not None and (self.highest is None or ac.alt_ft > self.highest["alt_ft"]):
                    self.highest = _rec(f, alt_ft=ac.alt_ft)
                    self._dirty = True
                gs = ac.ground_speed_kt
                if gs is not None and (self.fastest is None or gs > self.fastest["speed_kt"]):
                    self.fastest = _rec(f, speed_kt=round(gs, 1))
                    self._dirty = True
                if self.furthest is None or f.distance_km > self.furthest["distance_km"]:
                    self.furthest = _rec(f, distance_km=round(f.distance_km, 2))
                    self._dirty = True
                r = f.route
                if r and r.origin and r.destination and None not in (
                        r.origin.lat, r.origin.lon, r.destination.lat, r.destination.lon):
                    km = geo.haversine_km(r.origin.lat, r.origin.lon, r.destination.lat, r.destination.lon)
                    if self.longest_route is None or km > self.longest_route["route_km"]:
                        self.longest_route = _rec(f, route_km=round(km), origin=r.origin.iata or r.origin.icao,
                                                  destination=r.destination.iata or r.destination.icao)
                        self._dirty = True

    def snapshot(self) -> dict:
        with self._lock:
            top = None
            if self.airlines:
                icao, (count, name) = max(self.airlines.items(), key=lambda kv: (kv[1][0], kv[0]))
                al = airports.airline(icao)
                top = {"icao": icao, "name": (al.name if al and al.name else name), "callsign": name,
                       "count": count}
            return {"date": self.day, "flights_today": len(self.seen), "highest": self.highest,
                    "fastest": self.fastest, "furthest": self.furthest, "longest_route": self.longest_route,
                    "most_common_airline": top}
