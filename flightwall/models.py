"""Plain data types shared by the data layer, the renderer and the status API.

Every field that a source may not provide is Optional; display code must cope
with None everywhere (no callsign, no route, ground vehicles, ...).
Units inside the program are always: feet, knots, degrees, km for distances.
Conversion to the user's units happens only at display time (flightwall.units).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass(slots=True)
class Airport:
    icao: str
    iata: str | None = None
    name: str | None = None
    city: str | None = None
    country: str | None = None  # ISO 3166-1 alpha-2
    lat: float | None = None
    lon: float | None = None


@dataclass(slots=True)
class Airline:
    icao: str | None = None      # SWR
    iata: str | None = None      # LX
    name: str | None = None      # Swiss International Air Lines
    callsign: str | None = None  # SWISS (radio telephony; short, good for the panel)


@dataclass(slots=True)
class Route:
    callsign: str                  # ICAO callsign, e.g. SWR318
    flight_iata: str | None = None  # LX318
    airline: Airline | None = None
    origin: Airport | None = None
    destination: Airport | None = None


@dataclass(slots=True)
class AircraftInfo:
    hex: str
    registration: str | None = None
    type_code: str | None = None     # ICAO type designator, e.g. A20N
    type_name: str | None = None     # "A320 271NSL"
    manufacturer: str | None = None
    operator: str | None = None


@dataclass(slots=True)
class Aircraft:
    """One normalised position report from a position provider."""
    hex: str                          # ICAO 24-bit address, lowercase
    lat: float
    lon: float
    callsign: str | None = None       # trimmed, uppercase, None if blank
    registration: str | None = None
    type_code: str | None = None
    alt_ft: int | None = None         # barometric; None if unknown
    on_ground: bool = False
    ground_speed_kt: float | None = None
    track_deg: float | None = None
    vertical_rate_fpm: int | None = None
    squawk: str | None = None
    category: str | None = None       # ADS-B emitter category: A1..A7, B*, C* ...
    is_military: bool = False
    seen_s: float = 0.0               # age of position
    source: str = ""                  # provider name
    alt_geometric: bool = False       # alt_ft is a GNSS height (no pressure correction)


@dataclass(slots=True)
class Flight:
    """An aircraft in range, enriched; what the renderer displays."""
    aircraft: Aircraft
    distance_km: float
    bearing_deg: float                # from home to the aircraft, 0 = north
    route: Route | None = None
    info: AircraftInfo | None = None
    first_seen: float = 0.0           # unix time we first saw it in range
    tags: list[str] = field(default_factory=list)  # e.g. ["rare", "emergency", "military", "helicopter"]

    @property
    def is_emergency(self) -> bool:
        return self.aircraft.squawk in ("7500", "7600", "7700")

    @property
    def type_code(self) -> str | None:
        return self.aircraft.type_code or (self.info.type_code if self.info else None)

    @property
    def registration(self) -> str | None:
        return self.aircraft.registration or (self.info.registration if self.info else None)

    def to_dict(self) -> dict:
        return asdict(self)
