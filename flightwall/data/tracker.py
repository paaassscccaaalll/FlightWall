"""Tracker: background polling of position providers, enrichment, filtering, stats.

Contract (docs/ARCHITECTURE.md):
    t = Tracker(config); t.start()
    t.flights()          -> list[Flight] in range, filtered, enriched, sorted by distance
    t.online             -> bool (last poll succeeded)
    t.provider_status()  -> {name: {last_success, last_error, last_error_at, calls, failures, ...}}
    t.errors()           -> recent errors [{ts, msg}] (newest last, max 20)
    t.stats()            -> today's stats dict (see stats.DailyStats.snapshot)
    t.update_config(cfg); t.stop()

Design notes
* The poll thread never dies: every cycle is wrapped in try/except.
* Providers are queried with a slightly larger radius than configured, and
  flights() dead-reckons positions from speed and track between polls (max
  90 s). That keeps the display alive even when a quota-limited provider can
  only be polled every few minutes, and aircraft entering the radius appear
  without waiting for the next poll.
* Returned Flight objects are shared snapshots: callers must not mutate them.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import Callable

import requests

from .. import paths
from ..config import Config, Widgets
from ..models import Aircraft, AircraftInfo, Flight, Route
from . import airports, geo
from .adsbdb import AdsbdbClient
from .providers import AllProvidersFailed, NothingDue, PositionProvider, ProviderChain, build_providers
from .stats import DailyStats

log = logging.getLogger(__name__)

EMERGENCY_SQUAWKS = {"7500", "7600", "7700"}
# ICAO type designators of common helicopters (category A7 is not always set).
HELICOPTER_TYPES = frozenset("""
A109 A119 A129 A139 A149 A169 A189 ALO2 ALO3 AS32 AS3B AS50 AS55 AS65 AW09 B06 B06T B105 B212 B222
B230 B407 B412 B427 B429 B430 B505 BK17 CH47 EC20 EC25 EC30 EC35 EC45 EC55 EC75 EH10 EXPL FREL
GAZL H125 H130 H135 H145 H155 H160 H175 H215 H225 H47 H500 H53 H60 H64 KA32 KA52 LYNX MI24 MI26
MI8 NH90 PUMA R22 R44 R66 S61 S64 S76 S92 SUCO TIGR UH1 UH1Y V22 B47G MD52 MD60 EC40 H120 AS32
""".split())

QUERY_MARGIN_KM = 10.0          # fetch a bit beyond the radius (approaching aircraft)
MAX_POSITION_AGE_S = 60.0       # older positions are dropped
MAX_EXTRAPOLATE_S = 90.0
KEEP_OFFLINE_S = 300.0          # keep showing last known flights this long when offline
FIRST_SEEN_FORGET_S = 600.0
FLIGHTS_CACHE_S = 1.0           # flights() recomputes at most once per second


# ----------------------------------------------------------------- pure helpers

def is_helicopter(ac: Aircraft, info: AircraftInfo | None = None) -> bool:
    t = ac.type_code or (info.type_code if info else None)
    return ac.category == "A7" or (t is not None and t.upper() in HELICOPTER_TYPES)


def _norm_reg(r: str | None) -> str:
    return (r or "").upper().replace("-", "").replace(" ", "")


def compute_tags(ac: Aircraft, route: Route | None, info: AircraftInfo | None, widgets: Widgets) -> list[str]:
    """Tags for the renderer: emergency, military, helicopter, rare.

    'rare' covers the watchlist (types, registrations, airlines, callsign
    prefixes) plus military / helicopters when the respective widget toggle is
    on. Whether rare/emergency alerts are shown at all is the renderer's call
    (widgets.rare_alert / emergency_alert).
    """
    tags: list[str] = []
    if ac.squawk in EMERGENCY_SQUAWKS:
        tags.append("emergency")
    mil = ac.is_military
    heli = is_helicopter(ac, info)
    if mil:
        tags.append("military")
    if heli:
        tags.append("helicopter")

    wl = widgets.watchlist
    type_code = (ac.type_code or (info.type_code if info else None) or "").upper()
    reg = _norm_reg(ac.registration or (info.registration if info else None))
    cs = (ac.callsign or "").upper()
    airline_icaos = set()
    if len(cs) >= 4 and cs[:3].isalpha() and cs[3].isdigit():
        airline_icaos.add(cs[:3])
    if route and route.airline and route.airline.icao:
        airline_icaos.add(route.airline.icao.upper())

    rare = (
        (type_code and type_code in wl.types)
        or (reg and reg in {_norm_reg(r) for r in wl.registrations})
        or bool(airline_icaos & set(wl.airlines))
        or (cs and any(cs.startswith(p) for p in wl.callsigns))
        or (mil and widgets.include_military)
        or (heli and widgets.include_helicopters)
    )
    if rare:
        tags.append("rare")
    return tags


def _plausible(route: Route, ac: Aircraft) -> bool:
    """Reject stale routes: aircraft should be roughly between origin and destination."""
    o, d = route.origin, route.destination
    if ac.on_ground or not o or not d or None in (o.lat, o.lon, d.lat, d.lon):
        return True
    direct = geo.haversine_km(o.lat, o.lon, d.lat, d.lon)
    via = geo.haversine_km(o.lat, o.lon, ac.lat, ac.lon) + geo.haversine_km(ac.lat, ac.lon, d.lat, d.lon)
    return via <= direct * 1.3 + 300.0


def resolve_route(ac: Aircraft, raw: Route | None, check_plausible: bool = True) -> Route | None:
    """Complete an adsbdb route from the bundled tables; airline-only fallback."""
    route = airports.complete_route(raw)
    if route is not None and check_plausible and not _plausible(route, ac):
        log.debug("route %s implausible for current position; dropping airports", route.callsign)
        route = Route(callsign=route.callsign, flight_iata=route.flight_iata, airline=route.airline)
    if route is None and ac.callsign:
        al = airports.airline_from_callsign(ac.callsign)
        if al is not None:
            route = Route(callsign=ac.callsign, airline=al)
    return route


def extrapolate(ac: Aircraft, age_s: float) -> Aircraft:
    """Dead-reckon an airborne aircraft forward by age_s (capped)."""
    age = min(MAX_EXTRAPOLATE_S, max(0.0, age_s))
    if ac.on_ground or age <= 0 or not ac.ground_speed_kt or ac.track_deg is None:
        return ac
    lat, lon = geo.destination(ac.lat, ac.lon, ac.track_deg, ac.ground_speed_kt * geo.KM_PER_NM * age / 3600.0)
    return replace(ac, lat=lat, lon=lon)


def passes_filter(ac: Aircraft, distance_km: float, loc) -> bool:
    if ac.seen_s > MAX_POSITION_AGE_S or distance_km > loc.radius_km:
        return False
    if ac.on_ground:
        return not loc.hide_ground
    if ac.alt_ft is None:
        return loc.alt_min_ft == 0
    return loc.alt_min_ft <= ac.alt_ft <= loc.alt_max_ft


# ------------------------------------------------------------------ base class

class _FlightBuilder:
    """Shared by Tracker and FixtureTracker: raw snapshot -> filtered Flight list."""

    check_route_plausibility = True

    def __init__(self, config: Config, clock: Callable[[], float]):
        self.config = config
        self.clock = clock
        self._lock = threading.RLock()
        self._raw: list[Aircraft] = []
        self._raw_at = 0.0
        self._first_seen: dict[str, float] = {}
        self._flights: list[Flight] = []
        self._flights_at = -1e18
        self._errors: deque[dict] = deque(maxlen=20)

    # hooks
    def _route_for(self, callsign: str | None) -> Route | None:
        return None

    def _info_for(self, hex_: str) -> AircraftInfo | None:
        return None

    def _build(self, now: float) -> list[Flight]:
        cfg = self.config
        loc = cfg.location
        out: list[Flight] = []
        for raw in self._raw:
            ac = extrapolate(raw, now - self._raw_at + raw.seen_s)
            dist = geo.haversine_km(loc.lat, loc.lon, ac.lat, ac.lon)
            if not passes_filter(raw, dist, loc):
                continue
            info = self._info_for(ac.hex)
            route = resolve_route(ac, self._route_for(ac.callsign), self.check_route_plausibility)
            first = self._first_seen.setdefault(ac.hex, now)
            out.append(Flight(aircraft=ac, distance_km=dist,
                              bearing_deg=geo.bearing_deg(loc.lat, loc.lon, ac.lat, ac.lon),
                              route=route, info=info, first_seen=first,
                              tags=compute_tags(ac, route, info, cfg.widgets)))
        out.sort(key=lambda f: f.distance_km)
        return out

    def flights(self) -> list[Flight]:
        now = self.clock()
        with self._lock:
            if now - self._flights_at >= FLIGHTS_CACHE_S:
                if now - self._raw_at > KEEP_OFFLINE_S:
                    self._raw = []
                self._flights = self._build(now)
                self._flights_at = now
                # forget first_seen of aircraft gone for a while
                if len(self._first_seen) > 200:
                    present = {f.aircraft.hex for f in self._flights}
                    self._first_seen = {h: t for h, t in self._first_seen.items()
                                        if h in present or now - t < FIRST_SEEN_FORGET_S}
            return list(self._flights)

    def _invalidate(self) -> None:
        self._flights_at = -1e18

    def _error(self, msg: str) -> None:
        with self._lock:
            self._errors.append({"ts": self.clock(), "msg": msg})

    def errors(self) -> list[dict]:
        with self._lock:
            return list(self._errors)


# ---------------------------------------------------------------------- tracker

class Tracker(_FlightBuilder):
    def __init__(self, config: Config, cache_dir: Path | None = None,
                 session: requests.Session | None = None,
                 providers: list[PositionProvider] | None = None,
                 adsbdb: AdsbdbClient | None = None,
                 clock: Callable[[], float] = time.time):
        super().__init__(config, clock)
        self._cache_dir = cache_dir if cache_dir is not None else paths.cache_dir()
        self._session = session
        self._fixed_providers = providers
        self.chain = ProviderChain(providers if providers is not None else build_providers(config, session),
                                   clock=clock)
        self.adsbdb = adsbdb or AdsbdbClient(self._cache_dir, session=session, clock=clock)
        self.daily = DailyStats(self._cache_dir / "stats_today.json" if self._cache_dir else None, clock=clock)
        self._online = False
        self._last_success = 0.0
        self._last_source: str | None = None
        self._stop_evt = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    # lifecycle --------------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self.adsbdb.start()
        self._thread = threading.Thread(target=self._run, name="tracker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=20)
        for fn in (self.adsbdb.stop, self.daily.save):
            try:
                fn()
            except Exception:
                log.exception("error while stopping tracker")

    def update_config(self, config: Config) -> None:
        with self._lock:
            old = self.config
            self.config = config
            if self._fixed_providers is None and (
                    old.data.position_providers != config.data.position_providers
                    or old.data.opensky != config.data.opensky
                    or getattr(old.data, "api_keys", None) != getattr(config.data, "api_keys", None)):
                chain = ProviderChain(build_providers(config, self._session), clock=self.clock)
                chain.adopt_state(self.chain)
                self.chain = chain
            self._invalidate()
            moved = (old.location.lat, old.location.lon, old.location.radius_km) != (
                config.location.lat, config.location.lon, config.location.radius_km)
        if moved:
            self._wake.set()  # fetch the new area right away

    # status -------------------------------------------------------------------
    @property
    def online(self) -> bool:
        return self._online

    def provider_status(self) -> dict:
        st = self.chain.status()
        st["adsbdb"] = self.adsbdb.status()
        return st

    def stats(self) -> dict:
        return self.daily.snapshot()

    # polling ------------------------------------------------------------------
    def poll_once(self) -> bool:
        """One poll cycle. Returns True if fresh data arrived."""
        cfg = self.config
        loc = cfg.location
        try:
            source, aircraft = self.chain.fetch(loc.lat, loc.lon, loc.radius_km + QUERY_MARGIN_KM)
        except NothingDue:
            return False
        except AllProvidersFailed as e:
            self._online = False
            self._error(str(e))
            return False
        now = self.clock()
        with self._lock:
            self._raw = aircraft
            self._raw_at = now
            self._online = True
            self._last_success = now
            self._last_source = source
            self._invalidate()
        flights = self.flights()
        self.adsbdb.want((f.aircraft.callsign for f in flights), (f.aircraft.hex for f in flights))
        self.daily.update(flights)
        log.debug("%s: %d aircraft, %d in range", source, len(aircraft), len(flights))
        return True

    def _run(self) -> None:
        log.info("tracker started")
        while not self._stop_evt.is_set():
            try:
                self.poll_once()
            except Exception as e:  # never crash the thread
                log.exception("tracker poll failed")
                self._error(f"internal error: {type(e).__name__}: {e}")
            try:
                self.daily.maybe_save()
            except Exception:
                log.exception("stats save failed")
            self._wake.wait(timeout=max(10, self.config.data.poll_seconds))
            self._wake.clear()
        log.info("tracker stopped")

    # enrichment hooks -----------------------------------------------------------
    def _route_for(self, callsign):
        return self.adsbdb.route(callsign)

    def _info_for(self, hex_):
        return self.adsbdb.aircraft(hex_)
