"""Turn a (possibly very incomplete) Flight into short display strings.

Every function copes with missing data and returns "" / None rather than raising.
"""

from __future__ import annotations

import re

from ..models import Airport, Flight

_GENERIC = {
    "AIRLINES", "AIRLINE", "AIRWAYS", "AIR LINES", "INTERNATIONAL", "AVIATION", "LTD", "LTD.",
    "LIMITED", "AG", "SA", "S.A.", "GMBH", "PLC", "INC", "INC.", "CORPORATION", "CORP", "COMPANY",
    "CO.", "GROUP", "HOLDING", "LINES", "TRANSPORT", "AIRLINES)", "S.P.A.", "SPA", "AB", "AS", "ASA",
}


def short_airline_name(name: str | None) -> str:
    """'Swiss International Air Lines' -> 'SWISS', 'Lufthansa' -> 'LUFTHANSA'."""
    if not name:
        return ""
    s = re.sub(r"\(.*?\)", "", name).upper().replace("AIR LINES", "AIRLINES")
    words = [w for w in re.split(r"\s+", s.strip()) if w]
    while len(words) > 1 and words[-1].strip(",") in _GENERIC:
        words.pop()
    # drop generic words in the middle too ("SWISS INTERNATIONAL")
    kept = [w for w in words if w.strip(",") not in _GENERIC] or words
    return " ".join(kept)


def airline_code(f: Flight) -> str:
    """IATA code for the badge (LX), else ICAO (SWR), else ''."""
    r = f.route
    if r and r.airline:
        if r.airline.iata:
            return r.airline.iata.upper()
        if r.airline.icao:
            return r.airline.icao.upper()
    if r and r.flight_iata:
        m = re.match(r"^([A-Z0-9]{2})\d", r.flight_iata.upper())
        if m and not m.group(1).isdigit():
            return m.group(1)
    return ""


def airline_name_candidates(f: Flight) -> list[str]:
    r = f.route
    al = r.airline if r else None
    out: list[str] = []
    if al:
        if al.name:
            out.append(al.name.upper())
            out.append(short_airline_name(al.name))
        if al.callsign:
            out.append(al.callsign.upper())
        if al.name:
            first = short_airline_name(al.name).split(" ")[0]
            if len(first) >= 4 and first not in ("AIR", "AERO"):
                out.append(first)
        if al.icao:
            out.append(al.icao.upper())
    return [c for i, c in enumerate(out) if c and c not in out[:i]]


def flight_number(f: Flight) -> str:
    """'LX 318' from the IATA flight number; falls back to the ICAO callsign."""
    r = f.route
    if r and r.flight_iata:
        m = re.match(r"^([A-Z0-9]{2})(\d{1,4}[A-Z]?)$", r.flight_iata.upper())
        if m and not m.group(1).isdigit():
            return f"{m.group(1)} {m.group(2)}"
    cs = f.aircraft.callsign or (r.callsign if r else None)
    return (cs or "").upper()


def registration(f: Flight) -> str:
    return (f.registration or "").upper()


def identity(f: Flight) -> str:
    """Something to call this aircraft by, never empty."""
    return (f.aircraft.callsign or registration(f) or f"ICAO {f.aircraft.hex.upper()}").upper()


def type_label(f: Flight) -> str:
    return (f.type_code or "").upper()


_TYPE_NAMES = {
    "A318": "AIRBUS A318", "A319": "AIRBUS A319", "A320": "AIRBUS A320", "A321": "AIRBUS A321",
    "A19N": "AIRBUS A319NEO", "A20N": "AIRBUS A320NEO", "A21N": "AIRBUS A321NEO",
    "A332": "AIRBUS A330-200", "A333": "AIRBUS A330-300", "A338": "AIRBUS A330-800NEO",
    "A339": "AIRBUS A330-900NEO", "A343": "AIRBUS A340-300", "A346": "AIRBUS A340-600",
    "A359": "AIRBUS A350-900", "A35K": "AIRBUS A350-1000", "A388": "AIRBUS A380",
    "BCS1": "AIRBUS A220-100", "BCS3": "AIRBUS A220-300", "A124": "ANTONOV AN-124",
    "A225": "ANTONOV AN-225", "A400": "AIRBUS A400M", "BLCF": "BOEING 747 DREAMLIFTER",
    "B737": "BOEING 737-700", "B738": "BOEING 737-800", "B739": "BOEING 737-900",
    "B37M": "BOEING 737 MAX 7", "B38M": "BOEING 737 MAX 8", "B39M": "BOEING 737 MAX 9",
    "B744": "BOEING 747-400", "B748": "BOEING 747-8", "B752": "BOEING 757-200",
    "B763": "BOEING 767-300", "B764": "BOEING 767-400", "B772": "BOEING 777-200",
    "B77L": "BOEING 777-200LR", "B77W": "BOEING 777-300ER", "B773": "BOEING 777-300",
    "B778": "BOEING 777-8", "B779": "BOEING 777-9", "B788": "BOEING 787-8",
    "B789": "BOEING 787-9", "B78X": "BOEING 787-10", "E170": "EMBRAER 170",
    "E175": "EMBRAER 175", "E190": "EMBRAER 190", "E195": "EMBRAER 195", "E290": "EMBRAER E190-E2",
    "E295": "EMBRAER E195-E2", "CRJ9": "BOMBARDIER CRJ900", "CRJX": "BOMBARDIER CRJ1000",
    "DH8D": "DASH 8-400", "AT72": "ATR 72", "AT76": "ATR 72-600", "AT75": "ATR 72-500",
    "AT45": "ATR 42-500", "SF34": "SAAB 340", "C172": "CESSNA 172", "C182": "CESSNA 182",
    "C208": "CESSNA CARAVAN", "PC12": "PILATUS PC-12", "PC24": "PILATUS PC-24",
    "PC21": "PILATUS PC-21", "PC7": "PILATUS PC-7", "PC6T": "PILATUS PORTER",
    "EC35": "AIRBUS H135", "EC45": "AIRBUS H145", "EC30": "AIRBUS H130", "AS50": "AIRBUS H125",
    "H160": "AIRBUS H160", "A109": "LEONARDO AW109", "A139": "LEONARDO AW139",
    "R44": "ROBINSON R44", "F18": "F/A-18 HORNET", "F35": "F-35", "C130": "HERCULES C-130",
    "C17": "BOEING C-17", "C5M": "LOCKHEED C-5", "B52": "BOEING B-52", "K35R": "KC-135",
    "GLF6": "GULFSTREAM G650", "GLEX": "GLOBAL EXPRESS", "C68A": "CITATION LATITUDE",
    "C25A": "CITATION CJ2", "PA28": "PIPER PA-28", "DA40": "DIAMOND DA40", "DA42": "DIAMOND DA42",
    "SR22": "CIRRUS SR22", "BE20": "KING AIR 200",
}


def type_long(f: Flight) -> str:
    """Human-ish model name: A20N -> 'AIRBUS A320NEO'; else the database type name."""
    tc = type_label(f)
    if tc in _TYPE_NAMES:
        return _TYPE_NAMES[tc]
    info = f.info
    if info and info.type_name and info.type_name.strip():
        name = info.type_name.strip().upper()
        maker = (info.manufacturer or "").split()  # may be blank/whitespace-only
        if maker and not name.startswith(maker[0].upper()):
            name = f"{maker[0].upper()} {name}"
        return name
    return type_label(f)


def airport_code(a: Airport | None) -> str:
    if a is None:
        return ""
    return (a.iata or a.icao or "").upper()


def airport_city(a: Airport | None) -> str:
    if a is None:
        return ""
    return a.city or a.name or ""


def is_ground(f: Flight) -> bool:
    ac = f.aircraft
    return bool(ac.on_ground or (ac.category or "").upper().startswith("C"))


def vertical_trend(f: Flight) -> int:
    """+1 climbing, -1 descending, 0 level/unknown (threshold 300 ft/min)."""
    vr = f.aircraft.vertical_rate_fpm
    if vr is None:
        return 0
    if vr > 300:
        return 1
    if vr < -300:
        return -1
    return 0


def is_emergency(f: Flight) -> bool:
    return f.is_emergency or "emergency" in (f.tags or [])


def squawk_meaning(sq: str | None) -> str:
    # deliberately sober wording (it is a living-room display)
    return {"7600": "RADIO PROBLEM", "7700": "EMERGENCY"}.get(sq or "", "SPECIAL SQUAWK")


def from_to(origin_city: str | None, dest_city: str | None) -> str:
    """City line that says which way the plane goes: "from Zurich to London",
    "from Zurich" or "to London" ("" if neither is known)."""
    parts = []
    if origin_city:
        parts.append(f"from {origin_city}")
    if dest_city:
        parts.append(f"to {dest_city}")
    return " ".join(parts)
