"""Stats screen: today's count, highest, fastest, furthest, most common airline.

tracker.stats() is written by the data layer; we read it defensively and accept
several key spellings so either side can evolve without breaking the display:
    flights_today | count | total            int
    highest  {callsign|flight, alt_ft, type}
    fastest  {callsign|flight, speed_kt|ground_speed_kt, type}
    furthest {callsign|flight, destination|origin, route_km|distance_km}
    top_airline | most_common_airline  {name|icao|iata, count}  or a plain string
"""

from __future__ import annotations

from typing import Any

from PIL import Image

from ... import units
from .. import draw, fonts
from .base import Screen, register

W = 128


def _get(d: Any, *names: str) -> Any:
    if not isinstance(d, dict):
        return None
    for n in names:
        v = d.get(n)
        if v not in (None, "", [], {}):
            return v
    return None


def flights_today(stats: dict | None) -> int | None:
    v = _get(stats or {}, "flights_today", "count", "total", "flights", "seen_today")
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _ident(rec: Any) -> str:
    if isinstance(rec, str):
        return rec.upper()
    v = _get(rec, "flight", "flight_iata", "callsign", "registration", "hex")
    return str(v).upper() if v else ""


def stat_rows(stats: dict, unit_sys: str) -> list[tuple[str, str, str]]:
    """[(label, who, value)] for the rows that have data."""
    rows: list[tuple[str, str, str]] = []
    hi = _get(stats, "highest")
    if hi:
        rows.append(("HIGHEST", _ident(hi), units.format_altitude(_get(hi, "alt_ft", "altitude_ft"), unit_sys)))
    fa = _get(stats, "fastest")
    if fa:
        rows.append(("FASTEST", _ident(fa), units.format_speed(_get(fa, "speed_kt", "ground_speed_kt"), unit_sys)))
    fu = _get(stats, "furthest")
    if fu:
        where = _get(fu, "destination", "origin", "airport")
        if isinstance(where, dict):
            where = _get(where, "iata", "icao", "city")
        dist = _get(fu, "route_km", "distance_km")
        val = str(where).upper() if where else units.format_distance(dist, unit_sys)
        rows.append(("FURTHEST", _ident(fu), val))
    top = _get(stats, "top_airline", "most_common_airline", "airline")
    if top:
        if isinstance(top, (list, tuple)) and top:
            top = top[0]
        if isinstance(top, str):
            name = top
        else:
            from ..flightinfo import short_airline_name
            full = _get(top, "name")
            name = short_airline_name(full) if full and len(short_airline_name(full)) <= 12 else None
            name = name or _get(top, "callsign", "icao", "iata")
        cnt = None if isinstance(top, str) else _get(top, "count", "n")
        rows.append(("AIRLINE", str(name or "").upper(), f"{cnt}x" if cnt else ""))
    return [r for r in rows if r[1] or r[2]]


@register
class StatsScreen(Screen):
    id = "stats"
    widget = "stats"
    default_duration = 8.0

    def wants_display(self, ctx) -> bool:
        return bool(ctx.stats) and (flights_today(ctx.stats) or 0) > 0

    def content_key(self) -> str | None:
        return "stats"

    def render(self, img: Image.Image, t: float, ctx) -> None:
        pal = ctx.palette
        head = fonts.get("6x10")
        small = fonts.get("5x7")
        tiny = fonts.get("4x6")
        n = flights_today(ctx.stats) or 0
        draw.icon(img, 2, 2, "plane", tint=draw.scale(pal.primary, 0.9))
        draw.text(img, 14, 2, "TODAY", head, pal.primary)
        draw.text(img, W - 2, 2, f"{n}", head, pal.accent, align="right")
        draw.text(img, W - 4 - head.width(f"{n}"), 4, "FLIGHTS", tiny, pal.muted, align="right")
        draw.hline(img, 2, W - 3, 13, pal.dim)
        y = 17
        for label, who, val in stat_rows(ctx.stats, ctx.units)[:4]:
            draw.text(img, 2, y + 1, label, tiny, pal.muted)
            draw.text(img, W - 2, y, val, small, pal.accent, align="right")
            lx = 2 + 44
            draw.text(img, lx, y, draw.fit(who, small, W - 2 - small.width(val) - 4 - lx), small, pal.secondary)
            y += 11
