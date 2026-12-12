"""Tracker: background polling of position providers, enrichment, filtering, stats.

Contract (docs/ARCHITECTURE.md):
    t = Tracker(config); t.start()
    t.flights()          -> list[Flight] in range, filtered, enriched, sorted by distance
    t.online             -> bool (positions fetched successfully within online_window_s())
    t.provider_status()  -> {name: {last_success, last_error, last_error_at, calls, failures, ...}}
    t.errors()           -> recent errors [{ts, msg}] (newest last, max 20)
    t.stats()            -> today's stats dict (see stats.DailyStats.snapshot)
    t.fare_for(flight)   -> fares.Fare | None (cached, non-blocking); t.fare_search_url(flight) -> str | None
    t.logo_for(flight, size=16) / t.airline_logo(iata, size=16) -> PIL RGBA image | None (non-blocking)
    t.update_config(cfg); t.stop()

Design notes
* The poll thread never dies: every cycle is wrapped in try/except.
* Providers are queried with a slightly larger radius than configured, and
  flights() dead-reckons positions from speed and track between polls (up to
  the data horizon, see horizon_s()). That keeps the display alive even when a quota-limited provider can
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

from .. import paths, units
from ..config import Config, Widgets
from ..models import Aircraft, AircraftInfo, Flight, Route
from . import airports, geo
from .adsbdb import AdsbdbClient
from .fares import Fare, FareFinder, search_url
from .logos import LogoCache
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
MAX_POSITION_AGE_S = 60.0       # positions already older than this at fetch time are dropped
# Data horizon: an aircraft is shown while  seen_s + time since its poll  is
# below max(KEEP_OFFLINE_S, slowest provider pacing + STALE_MARGIN_S); positions
# are dead-reckoned up to that same age. Thus a quota-paced provider (adsb.lol
# every ~192 s, anonymous OpenSky every 240 s) keeps the display populated
# between its polls, and after the horizon stale aircraft disappear.
KEEP_OFFLINE_S = 300.0
STALE_MARGIN_S = 60.0
MAX_EXTRAPOLATE_S = KEEP_OFFLINE_S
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


def extrapolate(ac: Aircraft, age_s: float, cap_s: float = MAX_EXTRAPOLATE_S) -> Aircraft:
    """Dead-reckon an airborne aircraft forward by age_s (capped at cap_s)."""
    age = min(cap_s, max(0.0, age_s))
    if ac.on_ground or age <= 0 or not ac.ground_speed_kt or ac.track_deg is None:
        return ac
    lat, lon = geo.destination(ac.lat, ac.lon, ac.track_deg, ac.ground_speed_kt * geo.KM_PER_NM * age / 3600.0)
    return replace(ac, lat=lat, lon=lon)


FT_PER_HPA = 27.0   # ~27 ft of altitude per hPa near sea level


def qnh_correct(ac: Aircraft, qnh_hpa: float | None) -> Aircraft:
    """Aircraft transmit pressure altitude (standard 1013.25 hPa). Below the
    transition altitude people expect the real height above sea level, which an
    altimeter set to the local pressure (QNH) shows: on a high-pressure day the
    raw value is several hundred feet too low. Flight levels stay uncorrected:
    FL vs feet is decided on the raw value, and a corrected value never reaches
    the transition altitude (it would otherwise be printed as a flight level).
    GNSS heights (alt_geometric) are true heights already."""
    if (qnh_hpa is None or ac.on_ground or ac.alt_ft is None or ac.alt_geometric
            or ac.alt_ft >= units.TRANSITION_ALT_FT or not 900.0 <= qnh_hpa <= 1090.0):
        return ac
    corrected = int(round(ac.alt_ft + (qnh_hpa - 1013.25) * FT_PER_HPA))
    if corrected >= units.TRANSITION_ALT_FT:
        return ac
    return replace(ac, alt_ft=corrected)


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
    """Shared by Tracker and FixtureTracker: raw snapshot -> filtered Flight list.

    Intervals use the monotonic clock `mono`; wall time (`clock`) is only used
    for Flight.first_seen and error timestamps (display values).
    """

    check_route_plausibility = True

    def __init__(self, config: Config, clock: Callable[[], float], mono: Callable[[], float]):
        self.config = config
        self.clock = clock
        self.mono = mono
        self.qnh_hpa: float | None = None   # local sea-level pressure, set by the renderer
        self._lock = threading.RLock()
        self._raw: list[Aircraft] = []
        self._raw_at = -1e18                                   # monotonic
        self._first_seen: dict[str, tuple[float, float]] = {}  # hex -> (wall, monotonic)
        self._flights: list[Flight] = []
        self._flights_at = -1e18                               # monotonic
        self._errors: deque[dict] = deque(maxlen=20)

    # hooks
    def _route_for(self, callsign: str | None) -> Route | None:
        return None

    def _info_for(self, hex_: str) -> AircraftInfo | None:
        return None

    def horizon_s(self) -> float:
        """Max age of a position that is still shown (and dead-reckoned)."""
        return KEEP_OFFLINE_S

    def _build(self, now_m: float) -> list[Flight]:
        cfg = self.config
        loc = cfg.location
        horizon = self.horizon_s()
        now_w = self.clock()
        out: list[Flight] = []
        for raw in self._raw:
            age = now_m - self._raw_at + raw.seen_s
            if age > horizon:
                continue
            ac = qnh_correct(extrapolate(raw, age, horizon), self.qnh_hpa)
            dist = geo.haversine_km(loc.lat, loc.lon, ac.lat, ac.lon)
            if not passes_filter(ac, dist, loc):   # corrected altitude, as displayed
                continue
            info = self._info_for(ac.hex)
            route = resolve_route(ac, self._route_for(ac.callsign), self.check_route_plausibility)
            first = self._first_seen.setdefault(ac.hex, (now_w, now_m))
            out.append(Flight(aircraft=ac, distance_km=dist,
                              bearing_deg=geo.bearing_deg(loc.lat, loc.lon, ac.lat, ac.lon),
                              route=route, info=info, first_seen=first[0],
                              tags=compute_tags(ac, route, info, cfg.widgets)))
        out.sort(key=lambda f: f.distance_km)
        return out

    def flights(self) -> list[Flight]:
        now = self.mono()
        with self._lock:
            if now - self._flights_at >= FLIGHTS_CACHE_S:
                if self._raw and now - self._raw_at > self.horizon_s():
                    self._raw = []
                self._flights = self._build(now)
                self._flights_at = now
                # forget first_seen of aircraft gone for a while
                if len(self._first_seen) > 200:
                    present = {f.aircraft.hex for f in self._flights}
                    self._first_seen = {h: t for h, t in self._first_seen.items()
                                        if h in present or now - t[1] < FIRST_SEEN_FORGET_S}
            return list(self._flights)

    def _invalidate(self) -> None:
        self._flights_at = -1e18

    # fares ("cheapest seat on this route") ---------------------------------------
    @staticmethod
    def _route_codes(flight: Flight) -> tuple[str, str] | None:
        r = flight.route
        if r and r.origin and r.destination and r.origin.iata and r.destination.iata:
            return r.origin.iata, r.destination.iata
        return None

    def _fare_lookup(self, origin: str, dest: str) -> Fare | None:
        return None

    def fare_for(self, flight: Flight) -> Fare | None:
        """Cheapest recent one-way fare for the flight's route; non-blocking, None if unknown."""
        codes = self._route_codes(flight)
        return self._fare_lookup(*codes) if codes else None

    @staticmethod
    def _airline_iata(flight: Flight) -> str | None:
        al = flight.route.airline if flight.route else None
        return al.iata if al and al.iata else None

    def airline_logo(self, iata: str | None, size: int = 16):
        """Processed RGBA logo (PIL image, size x size) or None; non-blocking. Do not modify it."""
        return None

    def logo_for(self, flight: Flight, size: int = 16):
        """Logo of the flight's airline (see airline_logo)."""
        return self.airline_logo(self._airline_iata(flight), size)

    def fare_search_url(self, flight: Flight) -> str | None:
        """Public flight-search link for a QR code (works without any token)."""
        codes = self._route_codes(flight)
        return search_url(*codes) if codes else None

    def _error(self, msg: str) -> None:
        with self._lock:
            self._errors.append({"ts": self.clock(), "msg": msg})

    def errors(self) -> list[dict]:
        with self._lock:
            return list(self._errors)


# ---------------------------------------------------------------------- tracker

class Tracker(_FlightBuilder):
    QUOTA_FILE = "provider_quota.json"

    def __init__(self, config: Config, cache_dir: Path | None = None,
                 session: requests.Session | None = None,
                 providers: list[PositionProvider] | None = None,
                 adsbdb: AdsbdbClient | None = None,
                 clock: Callable[[], float] = time.time,
                 mono: Callable[[], float] = time.monotonic):
        super().__init__(config, clock, mono)
        self._cache_dir = cache_dir if cache_dir is not None else paths.cache_dir()
        self._session = session
        self._fixed_providers = providers
        self.chain = self._new_chain(providers if providers is not None else build_providers(config, session))
        self.adsbdb = adsbdb or AdsbdbClient(self._cache_dir, session=session, clock=clock, mono=mono)
        self.daily = DailyStats(self._cache_dir / "stats_today.json" if self._cache_dir else None,
                                clock=clock, mono=mono)
        self.fares = FareFinder(config, self._cache_dir, session=session, clock=clock, mono=mono)
        self.logos = LogoCache(config, self._cache_dir / "logos" if self._cache_dir else None,
                               session=session, clock=clock, mono=mono)
        self._last_success_m: float | None = None   # monotonic time of last position fetch
        self._last_source: str | None = None
        self._stop_evt = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def _new_chain(self, providers: list[PositionProvider]) -> ProviderChain:
        return ProviderChain(providers, clock=self.clock, mono=self.mono,
                             state_path=self._cache_dir / self.QUOTA_FILE if self._cache_dir else None)

    # lifecycle --------------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self.adsbdb.start()
        self.fares.start()
        self.logos.start()
        self._thread = threading.Thread(target=self._run, name="tracker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=20)
        for fn in (self.adsbdb.stop, self.fares.stop, self.logos.stop, self.daily.save, self.chain.save_state):
            try:
                fn()
            except Exception:
                log.exception("error while stopping tracker")

    def update_config(self, config: Config) -> None:
        with self._lock:
            old = self.config
            self.config = config
            self.fares.update_config(config)
            self.logos.update_config(config)
            if self._fixed_providers is None and (
                    old.data.position_providers != config.data.position_providers
                    or old.data.opensky != config.data.opensky
                    or getattr(old.data, "api_keys", None) != getattr(config.data, "api_keys", None)):
                self.chain.save_state()
                chain = self._new_chain(build_providers(config, self._session))
                chain.adopt_state(self.chain)
                self.chain = chain
            self._invalidate()
            moved = (old.location.lat, old.location.lon, old.location.radius_km) != (
                config.location.lat, config.location.lon, config.location.radius_km)
        if moved:
            self._wake.set()  # fetch the new area right away

    # status -------------------------------------------------------------------
    def horizon_s(self) -> float:
        return max(KEEP_OFFLINE_S, self.chain.slowest_interval() + STALE_MARGIN_S)

    def online_window_s(self) -> float:
        """A position fetch must have succeeded within this many seconds to count as online."""
        return max(3 * max(10, self.config.data.poll_seconds), self.chain.slowest_interval() + STALE_MARGIN_S)

    @property
    def online(self) -> bool:
        """True if any provider delivered positions recently (one failed poll does not flip it)."""
        t = self._last_success_m
        return t is not None and self.mono() - t <= self.online_window_s()

    def provider_status(self) -> dict:
        st = self.chain.status()
        st["adsbdb"] = self.adsbdb.status()
        st["fares"] = self.fares.status()
        st["logos"] = self.logos.status()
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
            self._error(str(e))
            return False
        now = self.mono()
        with self._lock:
            self._raw = aircraft
            self._raw_at = now
            self._last_success_m = now
            self._last_source = source
            self._invalidate()
        flights = self.flights()
        self.adsbdb.want((f.aircraft.callsign for f in flights), (f.aircraft.hex for f in flights))
        codes = {self._airline_iata(f) for f in flights}
        if self.fares.enabled():
            for f in flights:      # prefetch fares only for routes of flights in range
                fare = self.fare_for(f)
                if fare and fare.airline:
                    codes.add(fare.airline)
        self.logos.want(c for c in codes if c)   # logos only for airlines seen in range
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
            for fn in (self.daily.maybe_save, self.chain.maybe_save_state):
                try:
                    fn()
                except Exception:
                    log.exception("periodic save failed")
            self._wake.wait(timeout=max(10, self.config.data.poll_seconds))
            self._wake.clear()
        log.info("tracker stopped")

    # enrichment hooks -----------------------------------------------------------
    def _route_for(self, callsign):
        return self.adsbdb.route(callsign)

    def _info_for(self, hex_):
        return self.adsbdb.aircraft(hex_)

    def _fare_lookup(self, origin, dest):
        return self.fares.fare_for(origin, dest)

    def airline_logo(self, iata, size=16):
        return self.logos.logo_for(iata, size)
