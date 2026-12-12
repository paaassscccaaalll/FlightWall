"""Offline airport and airline lookup from the bundled CSVs (built by tools/build_airports.py).

assets/airports.csv  OurAirports, public domain (~9,000 rows, IATA or large/medium)
assets/airlines.csv  OpenFlights, ODbL 1.0 (~1,000 active airlines)

Both tables are loaded lazily on first use and kept in memory (~3 MB).
"""

from __future__ import annotations

import csv
import logging
import re
import threading
from pathlib import Path

from .. import paths
from ..models import Airline, Airport, Route

log = logging.getLogger(__name__)

AIRPORTS_CSV = paths.ASSETS_DIR / "airports.csv"
AIRLINES_CSV = paths.ASSETS_DIR / "airlines.csv"

_lock = threading.Lock()
_by_icao: dict[str, Airport] | None = None
_by_iata: dict[str, Airport] = {}
_airlines: dict[str, Airline] | None = None

_AIRLINE_CALLSIGN = re.compile(r"^([A-Z]{3})\d")


def _rows(path: Path):
    with path.open(encoding="utf-8", newline="") as f:
        yield from csv.DictReader(line for line in f if not line.startswith("#"))


def _load_airports(path: Path = AIRPORTS_CSV) -> None:
    global _by_icao, _by_iata
    by_icao: dict[str, Airport] = {}
    by_iata: dict[str, Airport] = {}
    try:
        for r in _rows(path):
            try:
                ap = Airport(icao=r["icao"], iata=r["iata"] or None, name=r["name"] or None,
                             city=r["city"] or None, country=r["country"] or None,
                             lat=float(r["lat"]), lon=float(r["lon"]))
            except (KeyError, ValueError):
                continue
            by_icao[ap.icao] = ap
            if ap.iata:
                # Some IATA codes are duplicated (heliports, closed fields); prefer
                # the first, the file is sorted by ICAO which is stable.
                by_iata.setdefault(ap.iata, ap)
    except OSError as e:
        log.error("airport table %s not readable: %s", path, e)
    _by_icao, _by_iata = by_icao, by_iata
    log.debug("loaded %d airports", len(by_icao))


def _load_airlines(path: Path = AIRLINES_CSV) -> None:
    global _airlines
    out: dict[str, Airline] = {}
    try:
        for r in _rows(path):
            out[r["icao"]] = Airline(icao=r["icao"], iata=r["iata"] or None, name=r["name"] or None,
                                     callsign=r["callsign"] or None)
    except (OSError, KeyError) as e:
        log.error("airline table %s not readable: %s", path, e)
    _airlines = out


def lookup(code: str | None) -> Airport | None:
    """Airport by IATA (3 letters) or ICAO (4 characters) code; None if unknown."""
    if not code:
        return None
    code = code.strip().upper()
    if _by_icao is None:
        with _lock:
            if _by_icao is None:
                _load_airports()
    if len(code) == 3:
        return _by_iata.get(code)
    return _by_icao.get(code)  # type: ignore[union-attr]


def airline(icao: str | None) -> Airline | None:
    """Airline by ICAO code (e.g. SWR) from the bundled OpenFlights table."""
    if not icao:
        return None
    if _airlines is None:
        with _lock:
            if _airlines is None:
                _load_airlines()
    return _airlines.get(icao.strip().upper())  # type: ignore[union-attr]


def airline_from_callsign(callsign: str | None) -> Airline | None:
    """'SWR318' -> Swiss. Only for airline-style callsigns (3 letters + digit)."""
    if not callsign:
        return None
    m = _AIRLINE_CALLSIGN.match(callsign.strip().upper())
    return airline(m.group(1)) if m else None


def _fill(ap: Airport | None) -> Airport | None:
    """Fill missing fields of an adsbdb airport from the bundled table."""
    if ap is None:
        return None
    ref = lookup(ap.icao) or lookup(ap.iata)
    if ref is None:
        return ap
    return Airport(
        icao=ap.icao or ref.icao,
        iata=ap.iata or ref.iata,
        name=ap.name or ref.name,
        city=ap.city or ref.city,
        country=ap.country or ref.country,
        lat=ap.lat if ap.lat is not None else ref.lat,
        lon=ap.lon if ap.lon is not None else ref.lon,
    )


def complete_route(route: Route | None) -> Route | None:
    """Fill airport city/IATA and airline names that adsbdb did not provide."""
    if route is None:
        return None
    al = route.airline
    if al is None or not al.name:
        ref = airline(al.icao if al and al.icao else None) or airline_from_callsign(route.callsign)
        if ref is not None:
            al = Airline(icao=(al.icao if al and al.icao else ref.icao),
                         iata=(al.iata if al and al.iata else ref.iata),
                         name=ref.name, callsign=(al.callsign if al and al.callsign else ref.callsign))
    return Route(callsign=route.callsign, flight_iata=route.flight_iata, airline=al,
                 origin=_fill(route.origin), destination=_fill(route.destination))
