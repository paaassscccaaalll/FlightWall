"""FixtureTracker: the Tracker interface, replaying recorded API responses offline.

Used by the renderer's --fake-data mode and by tests. No network access at all.
* Position snapshots from tests/fixtures/positions/*.json (readsb format) are
  cycled every `step_s` seconds; between snapshots aircraft are dead-reckoned
  along their track so the display looks alive.
* All positions are shifted from the recording location (Zurich) to the
  configured home, so the demo works wherever home is set.
* Routes and aircraft info come from tests/fixtures/adsbdb_*.json.
* demo_extras.json adds a few synthetic aircraft (A380, military, squawk 7700)
  so alert screens can be developed.
* Fares: recorded Travelpayouts answers (travelpayouts_prices_*.json) for
  their routes; with demo_extras, every other route gets a SYNTHETIC fare
  derived from its great-circle distance, so the fares screen always has data.
* Airline logos are procedural placeholders (logos.placeholder_logo), never
  real logos and no network.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable

from .. import paths
from ..config import Config
from ..models import Aircraft, AircraftInfo, Route
from . import airports, geo
from .adsbdb import parse_aircraft, parse_route
from .fares import Fare, parse_prices
from .logos import placeholder_logo
from .providers import parse_readsb
from .stats import DailyStats
from .tracker import _FlightBuilder

log = logging.getLogger(__name__)

FIXTURES_DIR = paths.REPO_ROOT / "tests" / "fixtures"
RECORDED_AT = (47.45, 8.56)  # centre of the recorded position snapshots


class FixtureTracker(_FlightBuilder):
    check_route_plausibility = False  # positions are shifted, routes would look implausible

    def __init__(self, config: Config, fixtures_dir: Path | None = None, step_s: float = 12.0,
                 demo_extras: bool = True, clock: Callable[[], float] = time.time,
                 mono: Callable[[], float] = time.monotonic):
        super().__init__(config, clock, mono)
        self.dir = Path(fixtures_dir) if fixtures_dir else FIXTURES_DIR
        self.step_s = step_s
        self._snapshots: list[list[Aircraft]] = []
        self._routes: dict[str, Route] = {}
        self._infos: dict[str, AircraftInfo] = {}
        self._index = -1
        self._t0 = mono()
        self._calls = 0
        self.daily = DailyStats(None, clock=clock, mono=mono)
        self._demo_extras = demo_extras
        self._fares: dict[tuple[str, str], Fare] = {}
        self._logos: dict = {}
        self._load(demo_extras)

    # loading ------------------------------------------------------------------
    def _load(self, demo_extras: bool) -> None:
        pos_dir = self.dir / "positions"
        snaps: list[tuple[float, list[Aircraft]]] = []
        extras: list[Aircraft] = []
        for f in sorted(pos_dir.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if f.stem == "demo_extras":
                    if demo_extras:
                        extras = parse_readsb(data, "fixture-demo")
                    continue
                if "ac" not in data:
                    continue  # e.g. the OpenSky sample
                now = float(data.get("now") or 0)
                if now > 1e11:  # adsb.lol reports milliseconds
                    now /= 1000.0
                snaps.append((now, parse_readsb(data, "fixture")))
            except Exception as e:
                log.warning("skipping fixture %s: %s", f, e)
        snaps.sort(key=lambda s: s[0])
        self._snapshots = [s + extras for _, s in snaps] or ([extras] if extras else [[]])

        for name, target, parser in (("adsbdb_routes.json", self._routes, parse_route),
                                     ("adsbdb_aircraft.json", self._infos, parse_aircraft)):
            try:
                for key, rec in json.loads((self.dir / name).read_text(encoding="utf-8")).items():
                    obj = parser(rec.get("body")) if rec.get("status") == 200 else None
                    if obj is not None:
                        target[key.upper() if parser is parse_route else key.lower()] = obj
            except Exception as e:
                log.warning("fixture %s not loaded: %s", name, e)
        for f in sorted(self.dir.glob("travelpayouts_prices_*.json")):
            try:
                body = json.loads(f.read_text(encoding="utf-8"))
                rows = body.get("data") or []
                if rows:
                    o, d = rows[0]["origin_airport"], rows[0]["destination_airport"]
                    # found_at=0: keep recorded offers even if their date has passed;
                    # they are re-dated into the future on lookup (demo data).
                    fare = parse_prices(body, o, d, "CHF", 0.0)
                    if fare:
                        self._fares[(o, d)] = fare
            except Exception as e:
                log.warning("skipping fare fixture %s: %s", f, e)
        log.info("fixture tracker: %d snapshots, %d routes, %d aircraft infos, %d fares",
                 len(self._snapshots), len(self._routes), len(self._infos), len(self._fares))

    # replay -------------------------------------------------------------------
    def _shift(self, acs: list[Aircraft]) -> list[Aircraft]:
        dlat = self.config.location.lat - RECORDED_AT[0]
        dlon = self.config.location.lon - RECORDED_AT[1]
        out = []
        for a in acs:
            lat = max(-89.9, min(89.9, a.lat + dlat))
            lon = (a.lon + dlon + 540.0) % 360.0 - 180.0
            out.append(replace(a, lat=lat, lon=lon, seen_s=0.0))
        return out

    def _advance(self, now: float) -> None:
        slot = int((now - self._t0) // self.step_s)
        idx = slot % len(self._snapshots)
        if idx != self._index or not self._raw:
            self._index = idx
            self._raw = self._shift(self._snapshots[idx])
            self._raw_at = self._t0 + slot * self.step_s
            self._calls += 1
            self._invalidate()
            self.daily.update(super().flights())

    def flights(self):
        with self._lock:
            self._advance(self.mono())
            return super().flights()

    def _route_for(self, callsign):
        return self._routes.get(callsign.upper()) if callsign else None

    def _info_for(self, hex_):
        return self._infos.get(hex_.lower())

    def airline_logo(self, iata, size=16):
        """Procedural placeholder (NOT a real logo) so the emulator shows something."""
        if not getattr(self.config.widgets, "airline_logos", True) or not iata:
            return None
        key = (iata.upper(), size)
        img = self._logos.get(key)
        if img is None:
            img = self._logos[key] = placeholder_logo(iata.upper(), size)
        return img

    def _fare_lookup(self, origin, dest):
        if not self.config.widgets.fare_finder:
            return None
        fare = self._fares.get((origin, dest))
        if fare is not None:
            now = self.clock()
            dep = time.strftime("%Y-%m-%dT%H:%M:00+00:00", time.gmtime(now + 21 * 86400))
            return replace(fare, found_at=now, departure_at=dep if fare.departed(now) else fare.departure_at)
        if not self._demo_extras:
            return None
        a, b = airports.lookup(origin), airports.lookup(dest)
        if not (a and b and a.lat is not None and b.lat is not None):
            return None
        km = geo.haversine_km(a.lat, a.lon, b.lat, b.lon)
        # SYNTHETIC demo fare: plausible-looking, deterministic per route.
        return Fare(origin=origin, destination=dest, price=float(round(29 + km * 0.07)),
                    currency=self.config.widgets.fare_currency, airline=None, flight_number=None,
                    departure_at=time.strftime("%Y-%m-%dT07:00:00+00:00", time.gmtime(self.clock() + 14 * 86400)),
                    transfers=0 if km < 3500 else 1, found_at=self.clock())

    # Tracker interface ------------------------------------------------------------
    def start(self) -> None:
        self._t0 = self.mono()

    def stop(self) -> None:
        pass

    def update_config(self, config: Config) -> None:
        with self._lock:
            self.config = config
            self._index = -1  # re-shift to the new home on next call
            self._invalidate()

    @property
    def online(self) -> bool:
        return True

    def provider_status(self) -> dict:
        return {"fixture": {"last_success": self.clock() if self._calls else None, "last_error": None, "last_error_at": None,
                            "calls": self._calls, "failures": 0, "enabled": True}}

    def stats(self) -> dict:
        return self.daily.snapshot()
