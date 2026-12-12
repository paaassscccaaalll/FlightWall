"""Display-time unit conversion and compact formatting for the panel.

Internal units (see models.py): feet, knots, degrees, kilometres.
All formatters return "" for unknown (None, NaN, inf) values so callers can just skip
empty parts. Output is upper-case and short ("FL350", "4500FT", "450KT",
"12KM", "6.5NM") because the panel is only 128 px wide.
"""

from __future__ import annotations

import math

FT_TO_M = 0.3048
KT_TO_KMH = 1.852
KT_TO_MPH = 1.150779
KM_TO_NM = 1 / 1.852
KM_TO_MI = 0.621371
FPM_TO_MS = 0.00508

TRANSITION_ALT_FT = 6000  # show flight levels at/above this (Swiss TA is 7000, DE 5000)


def _bad(v) -> bool:
    """None or not a finite number (NaN/inf from a broken feed): treated as unknown."""
    if v is None:
        return True
    try:
        return not math.isfinite(v)
    except TypeError:
        return True


def format_altitude(ft: float | None, units: str = "aviation", on_ground: bool = False) -> str:
    if on_ground:
        return "GND"
    if _bad(ft):
        return ""
    if ft <= 0:
        return "GND"
    if units == "metric":
        m = ft * FT_TO_M
        return f"{int(round(m / 10.0)) * 10}M"
    if units == "aviation" and ft >= TRANSITION_ALT_FT:
        return f"FL{int(round(ft / 100.0)):03d}"
    return f"{int(round(ft / 100.0)) * 100}FT"


def format_speed(kt: float | None, units: str = "aviation") -> str:
    if _bad(kt) or kt < 0:
        return ""
    if units == "metric":
        return f"{int(round(kt * KT_TO_KMH))}KM/H"
    if units == "imperial":
        return f"{int(round(kt * KT_TO_MPH))}MPH"
    return f"{int(round(kt))}KT"


def _short_number(v: float) -> str:
    """One decimal below 10, integer above: 0.4, 6.5, 12, 148."""
    if v < 9.95:
        return f"{v:.1f}"
    return f"{int(round(v))}"


def format_distance(km: float | None, units: str = "aviation") -> str:
    if _bad(km) or km < 0:
        return ""
    if units == "aviation":
        return _short_number(km * KM_TO_NM) + "NM"
    if units == "imperial":
        return _short_number(km * KM_TO_MI) + "MI"
    return _short_number(km) + "KM"


def format_vertical_rate(fpm: float | None, units: str = "aviation") -> str:
    if _bad(fpm):
        return ""
    if units == "metric":
        return f"{fpm * FPM_TO_MS:+.0f}M/S"
    return f"{int(round(fpm / 100.0)) * 100:+d}FPM"


def altitude_value(ft: float | None, units: str) -> tuple[str, str]:
    """(number, unit) split for layouts that render the unit smaller."""
    s = format_altitude(ft, units)
    if not s or s == "GND":
        return s, ""
    if s.startswith("FL"):
        return s[2:], "FL"
    for u in ("FT", "M"):
        if s.endswith(u):
            return s[: -len(u)], u
    return s, ""
