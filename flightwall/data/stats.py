"""Daily statistics (local calendar day): flights seen, records, most common airline.

Persisted to cache_dir/stats_today.json at most every 10 minutes and at stop,
restored on start if it is still the same local day.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date
from pathlib import Path
from typing import Callable, Iterable

from ..config import atomic_write_text
from ..models import Flight
from . import airports, geo

log = logging.getLogger(__name__)

SAVE_INTERVAL_S = 600.0


MAX_FUTURE_DAYS = 400   # a stats file further "ahead" than this is considered bogus


def _local_day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _days_between(a: str, b: str) -> int:
    """Days from local date a to local date b (positive if b is later)."""
    return date.fromisoformat(b).toordinal() - date.fromisoformat(a).toordinal()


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


_RECORD_NUM = {"highest": "alt_ft", "fastest": "speed_kt", "furthest": "distance_km", "longest_route": "route_km"}


def _valid_file(d) -> bool:
    """Shape check of a stats file; anything odd -> start fresh."""
    try:
        if not isinstance(d, dict) or not isinstance(d.get("day"), str):
            return False
        time.strptime(d["day"], "%Y-%m-%d")
        if not all(isinstance(h, str) for h in d.get("seen", [])):
            return False
        if not all(isinstance(h, str) for h in d.get("airline_hexes", [])):
            return False
        al = d.get("airlines", {})
        if not isinstance(al, dict) or not all(
                isinstance(v, list) and len(v) == 2 and isinstance(v[0], int)
                and (v[1] is None or isinstance(v[1], str)) for v in al.values()):
            return False
        for k, num in _RECORD_NUM.items():
            r = d.get(k)
            if r is not None and not (isinstance(r, dict) and isinstance(r.get(num), (int, float))):
                return False
        return True
    except (TypeError, ValueError):
        return False


class DailyStats:
    """Thread-safe; the day rolls over on update() and on snapshot().

    Wall clock on a Pi without RTC: before NTP sync the clock may be in the
    past. A stats file dated *later* than the current clock day is therefore
    kept untouched (never overwritten) and loaded once the clock reaches that
    day, instead of being thrown away.
    """

    def __init__(self, path: Path | None = None, clock: Callable[[], float] = time.time,
                 mono: Callable[[], float] = time.monotonic):
        self.path = path
        self.clock = clock
        self.mono = mono
        self._lock = threading.Lock()
        self._last_save = mono()
        self._dirty = False
        self._future_day: str | None = None   # day of a stats file ahead of our clock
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
        """Load the file if it is for self.day (call with the lock held or in __init__)."""
        if not self.path or not self.path.exists():
            return
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as e:
            log.warning("ignoring unreadable stats file %s: %s", self.path, e)
            return
        if not _valid_file(d):
            log.warning("stats file %s has an unexpected shape; starting fresh", self.path)
            return
        if 0 < _days_between(self.day, d["day"]) <= MAX_FUTURE_DAYS:
            # clock probably not synced yet: keep the file, load it when we get there
            self._future_day = d["day"]
            log.info("stats file is for %s but clock says %s; deferring", d["day"], self.day)
            return
        self._future_day = None
        if d["day"] != self.day:
            return
        self.seen |= set(d.get("seen", []))
        self.airline_hexes |= set(d.get("airline_hexes", []))
        for k, v in d.get("airlines", {}).items():
            e = self.airlines.setdefault(k, [0, v[1]])
            e[0] = max(e[0], v[0])
        for k, num in _RECORD_NUM.items():
            r = d.get(k)
            cur = getattr(self, k)
            if r is not None and (cur is None or r[num] > cur[num]):
                setattr(self, k, r)
        log.info("restored today's stats (%d flights)", len(self.seen))

    def save(self) -> None:
        if not self.path or not self._dirty:
            return
        with self._lock:
            if self._future_day and self._future_day > self.day:
                return  # never overwrite a newer day's file with pre-sync data
            d = {"day": self.day, "seen": sorted(self.seen), "airline_hexes": sorted(self.airline_hexes),
                 "airlines": self.airlines, "highest": self.highest, "fastest": self.fastest,
                 "furthest": self.furthest, "longest_route": self.longest_route}
            self._dirty = False
            self._last_save = self.mono()
        try:
            atomic_write_text(self.path, json.dumps(d, separators=(",", ":"), ensure_ascii=False))
        except OSError as e:
            log.warning("could not save stats: %s", e)

    def maybe_save(self) -> None:
        if self._dirty and self.mono() - self._last_save >= SAVE_INTERVAL_S:
            self.save()

    def _rollover(self, now: float) -> None:
        """Start a new day if the local date changed (lock held)."""
        day = _local_day(now)
        if day == self.day:
            return
        if 0 < _days_between(day, self.day) <= 1:
            # Small backward clock step across midnight (e.g. DST/NTP correction):
            # keep counting into the current day rather than wiping it.
            return
        log.info("new day %s: resetting stats (%d flights on %s)", day, len(self.seen), self.day)
        self._reset(day)
        self._dirty = True
        if self._future_day and day >= self._future_day:
            self._load()

    # update ----------------------------------------------------------------
    def update(self, flights: Iterable[Flight]) -> None:
        now = self.clock()
        with self._lock:
            self._rollover(now)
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
            self._rollover(self.clock())
            top = None
            if self.airlines:
                icao, (count, name) = max(self.airlines.items(), key=lambda kv: (kv[1][0], kv[0]))
                al = airports.airline(icao)
                top = {"icao": icao, "name": (al.name if al and al.name else name), "callsign": name,
                       "count": count}
            return {"date": self.day, "flights_today": len(self.seen), "highest": self.highest,
                    "fastest": self.fastest, "furthest": self.furthest, "longest_route": self.longest_route,
                    "most_common_airline": top}
