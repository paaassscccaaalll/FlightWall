"""Hand-made sample flights for snapshots, tests and the stand-in tracker.

The real fake-data source is flightwall.data.fixture.FixtureTracker (recorded
API responses); this module only exists so the renderer can be developed and
tested on its own.
"""

from __future__ import annotations

import time
import zlib
from functools import lru_cache

from ..models import Aircraft, AircraftInfo, Airline, Airport, Flight, Route

ZRH = Airport("LSZH", "ZRH", "Zurich Airport", "Zürich", "CH", 47.4647, 8.5492)
LHR = Airport("EGLL", "LHR", "London Heathrow Airport", "London", "GB", 51.4706, -0.4619)
FRA = Airport("EDDF", "FRA", "Frankfurt am Main Airport", "Frankfurt am Main", "DE", 50.0333, 8.5706)
PMI = Airport("LEPA", "PMI", "Palma de Mallorca Airport", "Palma de Mallorca", "ES", 39.5517, 2.7388)
DXB = Airport("OMDB", "DXB", "Dubai International Airport", "Dubai", "AE", 25.2528, 55.3644)
GVA = Airport("LSGG", "GVA", "Geneva Airport", "Genève", "CH", 46.2381, 6.1089)
JFK = Airport("KJFK", "JFK", "John F Kennedy International Airport", "New York", "US", 40.6398, -73.7789)


def swiss() -> Flight:
    return Flight(
        aircraft=Aircraft(hex="4b1805", lat=47.40, lon=8.60, callsign="SWR318", registration="HB-JDA",
                          type_code="A20N", alt_ft=35025, ground_speed_kt=452, track_deg=305,
                          vertical_rate_fpm=0, squawk="1000", category="A3", source="sample"),
        distance_km=6.4, bearing_deg=40,
        route=Route("SWR318", "LX318", Airline("SWR", "LX", "Swiss International Air Lines", "SWISS"), ZRH, LHR),
        info=AircraftInfo("4b1805", "HB-JDA", "A20N", "A320 271NSL", "Airbus", "Swiss"),
        first_seen=time.time() - 120,
    )


def lufthansa_climb() -> Flight:
    return Flight(
        aircraft=Aircraft(hex="3c6dd4", lat=47.3, lon=8.5, callsign="DLH1187", registration="D-AIZT",
                          type_code="A320", alt_ft=4475, ground_speed_kt=212, track_deg=12,
                          vertical_rate_fpm=2200, category="A3", source="sample"),
        distance_km=11.8, bearing_deg=210,
        route=Route("DLH1187", "LH1187", Airline("DLH", "LH", "Lufthansa", "LUFTHANSA"), ZRH, FRA),
        info=AircraftInfo("3c6dd4", "D-AIZT", "A320", "A320 214", "Airbus", "Lufthansa"),
    )


def edelweiss_long_city() -> Flight:
    return Flight(
        aircraft=Aircraft(hex="4b1a2b", lat=47.2, lon=8.4, callsign="EDW24", registration="HB-JJN",
                          type_code="A320", alt_ft=11200, ground_speed_kt=301, track_deg=225,
                          vertical_rate_fpm=-1800, category="A3", source="sample"),
        distance_km=22.3, bearing_deg=230,
        route=Route("EDW24", "WK24", Airline("EDW", "WK", "Edelweiss Air", "EDELWEISS"), PMI, ZRH),
        info=AircraftInfo("4b1a2b", "HB-JJN", "A320", "A320 214", "Airbus", "Edelweiss"),
    )


def emirates_a380() -> Flight:
    return Flight(
        aircraft=Aircraft(hex="896180", lat=47.5, lon=8.7, callsign="UAE86", registration="A6-EVK",
                          type_code="A388", alt_ft=8900, ground_speed_kt=245, track_deg=140,
                          vertical_rate_fpm=-900, category="A5", source="sample"),
        distance_km=9.0, bearing_deg=20,
        route=Route("UAE86", "EK86", Airline("UAE", "EK", "Emirates", "EMIRATES"), DXB, ZRH),
        info=AircraftInfo("896180", "A6-EVK", "A388", "A380 842", "Airbus", "Emirates"),
        tags=["rare"],
    )


def rega_heli() -> Flight:
    return Flight(
        aircraft=Aircraft(hex="4b2f5c", lat=47.38, lon=8.52, callsign="REGA4", registration="HB-ZRN",
                          type_code="EC45", alt_ft=2400, ground_speed_kt=118, track_deg=80,
                          vertical_rate_fpm=0, category="A7", source="sample"),
        distance_km=2.1, bearing_deg=300,
        info=AircraftInfo("4b2f5c", "HB-ZRN", "EC45", "EC145 T2", "Airbus Helicopters", "Rega"),
        tags=["helicopter", "rare"],
    )


def emergency() -> Flight:
    f = Flight(
        aircraft=Aircraft(hex="4ca7b5", lat=47.6, lon=8.4, callsign="EIN43T", registration="EI-DVM",
                          type_code="A320", alt_ft=14100, ground_speed_kt=280, track_deg=170,
                          vertical_rate_fpm=-2500, squawk="7700", category="A3", source="sample"),
        distance_km=18.0, bearing_deg=330,
        route=Route("EIN43T", "EI343", Airline("EIN", "EI", "Aer Lingus", "SHAMROCK"),
                    Airport("EIDW", "DUB", "Dublin Airport", "Dublin", "IE"), ZRH),
        tags=["emergency"],
    )
    return f


def bare() -> Flight:
    """Worst case: only a hex and a position."""
    return Flight(aircraft=Aircraft(hex="abc123", lat=47.0, lon=8.0), distance_km=0.0, bearing_deg=0.0)


def ga_plane() -> Flight:
    return Flight(
        aircraft=Aircraft(hex="4b0f11", lat=47.3, lon=8.6, callsign="HBKFE", registration="HB-KFE",
                          type_code="C172", alt_ft=3500, ground_speed_kt=96, track_deg=255, category="A1"),
        distance_km=4.6, bearing_deg=120,
        info=AircraftInfo("4b0f11", "HB-KFE", "C172", "172S Skyhawk SP", "Cessna", None),
    )


def ground_vehicle() -> Flight:
    return Flight(
        aircraft=Aircraft(hex="4b7f00", lat=47.46, lon=8.55, callsign="FOLLOW1", on_ground=True,
                          ground_speed_kt=12, track_deg=90, category="C2"),
        distance_km=10.2, bearing_deg=5,
    )


def military() -> Flight:
    return Flight(
        aircraft=Aircraft(hex="4b7a01", lat=47.4, lon=8.3, callsign="SUI051", registration="J-5011",
                          type_code="F18", alt_ft=21000, ground_speed_kt=420, track_deg=260,
                          is_military=True, category="A6"),
        distance_km=14.0, bearing_deg=260,
        info=AircraftInfo("4b7a01", "J-5011", "F18", "F/A-18C Hornet", "Boeing", "Swiss Air Force"),
        tags=["military", "rare"],
    )


def long_haul() -> Flight:
    return Flight(
        aircraft=Aircraft(hex="a8c3b2", lat=47.6, lon=8.9, callsign="SWR14", registration="HB-JNK",
                          type_code="B77W", alt_ft=38000, ground_speed_kt=498, track_deg=292,
                          vertical_rate_fpm=0, category="A5"),
        distance_km=28.7, bearing_deg=60,
        route=Route("SWR14", "LX14", Airline("SWR", "LX", "Swiss International Air Lines", "SWISS"), ZRH, JFK),
        info=AircraftInfo("a8c3b2", "HB-JNK", "B77W", "777 3DEER", "Boeing", "Swiss"),
    )


def sample_fare(price: float = 73.0, currency: str = "CHF", **kw):
    """Fare for ZRH->LHR in the shape of flightwall.data.fares.Fare."""
    from ..data.fares import Fare
    base = dict(origin="ZRH", destination="LHR", price=price, currency=currency, airline="BA",
                flight_number="717", departure_at="2027-01-14T16:30:00+01:00", transfers=0,
                found_at=time.time() - 3600)
    base.update(kw)
    return Fare(**base)


def many_flights(n: int = 50, radius_km: float = 15.0) -> list[Flight]:
    """n synthetic flights spread around home (deterministic), sorted by distance."""
    out = []
    for i in range(n):
        f = swiss() if i % 3 == 0 else (lufthansa_climb() if i % 3 == 1 else long_haul())
        f.aircraft.hex = f"{0x500000 + i:06x}"
        h = zlib.crc32(f"flight-{i}".encode())
        f.bearing_deg = (h % 3600) / 10.0
        f.distance_km = radius_km * (0.05 + 0.95 * ((h >> 12) % 1000) / 1000.0)
        f.aircraft.track_deg = (i * 53) % 360
        out.append(f)
    return sorted(out, key=lambda f: f.distance_km)


def all_samples() -> list[Flight]:
    fl = [swiss(), lufthansa_climb(), edelweiss_long_city(), emirates_a380(), rega_heli(),
          ga_plane(), long_haul(), military(), ground_vehicle(), emergency(), bare()]
    return sorted(fl, key=lambda f: f.distance_km)


def sample_stats() -> dict:
    return {
        "date": time.strftime("%Y-%m-%d"),
        "flights_today": 137,
        "highest": {"callsign": "UAE86", "flight": "EK86", "alt_ft": 41000, "type": "A388"},
        "fastest": {"callsign": "SWR14", "flight": "LX14", "speed_kt": 548, "type": "B77W"},
        "furthest": {"callsign": "SIA345", "flight": "SQ345", "destination": "SIN",
                     "destination_city": "Singapore", "route_km": 10300},
        "top_airline": {"name": "SWISS", "icao": "SWR", "iata": "LX", "count": 41},
    }


class SampleTracker:
    """Stand-in with the Tracker interface; aircraft slowly move along their track."""

    def __init__(self, config=None, flights: list[Flight] | None = None):
        self._flights = flights if flights is not None else all_samples()
        self._t0 = time.monotonic()
        self.online = True

    def start(self) -> None: ...
    def stop(self) -> None: ...
    def update_config(self, config) -> None: ...

    def flights(self) -> list[Flight]:
        now = time.monotonic()
        dt, self._t0 = now - self._t0, now
        for f in self._flights:
            ac = f.aircraft
            if ac.alt_ft is not None and ac.vertical_rate_fpm and not ac.on_ground:
                # let climbing/descending aircraft actually change altitude
                ac.alt_ft = max(0, int(ac.alt_ft + ac.vertical_rate_fpm * dt / 60.0))
                if not 1500 <= ac.alt_ft <= 41000:
                    ac.vertical_rate_fpm = -ac.vertical_rate_fpm
        return list(self._flights)

    def provider_status(self) -> dict:
        return {"sample": {"last_success": time.time(), "last_error": None, "last_error_at": None,
                           "calls": 1, "failures": 0}}

    def errors(self) -> list[dict]:
        return []

    def stats(self) -> dict:
        return sample_stats()

    def airline_logo(self, iata: str | None, size: int = 16):
        return placeholder_logo(iata, size)

    def logo_for(self, flight: Flight, size: int = 16):
        return placeholder_logo(airline_iata(flight), size)


# ------------------------------------------------------------------ logos

def airline_iata(f: Flight) -> str | None:
    al = f.route.airline if f.route else None
    return al.iata if al and al.iata else None


def placeholder_logo(iata: str | None, size: int = 16):
    """Procedural stand-in (coloured tail fin) - never a real airline logo. Shared
    image per code, like the real logo cache (callers must not modify it)."""
    if not iata:
        return None
    return _placeholder(iata.upper(), size)


@lru_cache(maxsize=64)
def _placeholder(code: str, size: int):
    from ..data.logos import placeholder_logo as _ph
    return _ph(code, size)


def sample_logos(flights: list[Flight] = (), airlines: tuple[str, ...] = ()) -> dict:
    """RenderContext.logos for snapshots/tests, built from placeholder logos."""
    from . import draw
    out: dict = {}
    for f in flights:
        lg = draw.prepare_logo(placeholder_logo(airline_iata(f)))
        if lg is not None:
            out[f.aircraft.hex] = lg
    for code in airlines:
        lg = draw.prepare_logo(placeholder_logo(code))
        if lg is not None:
            out["@" + code.upper()] = lg
    return out
