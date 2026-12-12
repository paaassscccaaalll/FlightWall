"""Interrupting screens: rare-aircraft alert animation and emergency squawk.

They are not part of the normal rotation; the scheduler shows them when a
matching flight appears (ctx.alert_flight is the flight concerned).
"""

from __future__ import annotations

import math
import zlib

from PIL import Image

from ... import units
from ...models import Flight
from .. import draw, fonts
from .. import flightinfo as fi
from .base import Screen, register

W, H = 128, 64


def rare_kind(f: Flight, widgets) -> str | None:
    """Alert label if this flight deserves the rare-aircraft animation, else None."""
    tags = set(f.tags or [])
    wl = widgets.watchlist
    reg = (f.registration or "").upper()
    cs = (f.aircraft.callsign or "").upper()
    tc = (f.type_code or "").upper()
    al = (f.route.airline.icao if f.route and f.route.airline and f.route.airline.icao else "").upper()
    if reg and reg in wl.registrations:
        return "WATCHLIST"
    if any(cs.startswith(p) for p in wl.callsigns if p):
        return "WATCHLIST"
    if al and al in wl.airlines:
        return "WATCHLIST"
    if ("military" in tags or f.aircraft.is_military) and widgets.include_military:
        return "MILITARY"
    if "helicopter" in tags and widgets.include_helicopters:
        return "HELICOPTER"
    if tc and tc in wl.types:
        return "RARE VISITOR"
    if "rare" in tags:
        if ("helicopter" in tags and not widgets.include_helicopters) or (
                ("military" in tags or f.aircraft.is_military) and not widgets.include_military):
            return None
        return "RARE VISITOR"
    return None


def _subline(f: Flight) -> str:
    r = f.route
    parts = [fi.flight_number(f) or fi.identity(f)]
    o = fi.airport_code(r.origin if r else None)
    d = fi.airport_code(r.destination if r else None)
    if o or d:
        parts.append(f"{o or '?'}>{d or '?'}")
    elif f.info and f.info.operator:
        parts.append(f.info.operator.upper())
    return "  ".join(parts)


@register
class RareAlertScreen(Screen):
    id = "rare_alert"
    widget = "rare_alert"
    default_duration = 7.0

    def wants_display(self, ctx) -> bool:
        return ctx.alert_flight is not None

    def shown_flight(self, ctx):
        return ctx.alert_flight

    def content_key(self) -> str | None:
        return "rare"

    def render(self, img: Image.Image, t: float, ctx) -> None:
        f = ctx.alert_flight
        if f is None:
            return
        pal = ctx.palette
        kind = rare_kind(f, ctx.config.widgets) or "RARE VISITOR"
        big = fonts.get("7x13B")
        head = fonts.get("6x10")
        small = fonts.get("5x7")

        # 1) a plane crosses the screen leaving a fading contrail (0 .. 1.8 s)
        fly = min(1.0, t / 1.8)
        px = int(-16 + (W + 32) * draw.ease(fly))
        py = 6
        if fly < 1.0:
            for i in range(1, 30):
                tx = px - i * 2
                if 0 <= tx < W:
                    c = draw.scale(pal.muted, max(0.0, 1.0 - i / 30.0))
                    img.paste(c, (tx, py + 6, tx + 1, py + 7))
            draw.heading_icon(img, px, py, 90, pal.primary, size=13)

        # 2) title types itself in, then sparkles (from 0.8 s)
        if t > 0.8:
            n = min(len(kind), int((t - 0.8) * 14) + 1)
            draw.text(img, W // 2 - big.width(kind) // 2, 3, kind[:n], big, pal.primary)
            if n == len(kind):
                for k in range(6):  # deterministic twinkles around the title
                    seed = zlib.crc32(f"{k}-{int(t * 4)}".encode())
                    sx, sy = seed % W, 1 + (seed >> 8) % 16
                    if abs(sx - W // 2) > big.width(kind) // 2 + 2 or sy < 3 or sy > 15:
                        b = 0.4 + 0.6 * abs(math.sin(t * 5 + k))
                        img.paste(draw.scale(pal.primary, b), (sx, sy, sx + 1, sy + 1))

        # 3) what it is (from 1.6 s, fades in)
        if t > 1.6:
            a = min(1.0, (t - 1.6) / 0.5)
            model = fi.type_long(f) or fi.identity(f)
            draw.Marquee(head, W - 4, speed=16).draw(img, 2, 22, model, draw.scale(pal.secondary, a), t - 1.6,
                                                    align="center")
            sub = _subline(f).upper() if ctx.large else _subline(f)
            draw.text(img, W // 2, 36, draw.fit(sub, small, W - 4), small, draw.scale(pal.soft, a),
                      align="center")
            u = ctx.units
            info = "  ".join(s for s in (
                units.format_altitude(f.aircraft.alt_ft, u, on_ground=fi.is_ground(f)),
                units.format_distance(f.distance_km, u)) if s)
            draw.text(img, W // 2, 48, info, small, draw.scale(pal.accent, a), align="center")
            if f.aircraft.track_deg is not None and not fi.is_ground(f):
                draw.heading_icon(img, W - 13, 50, f.aircraft.track_deg, draw.scale(pal.primary, a), size=11)


@register
class EmergencyScreen(Screen):
    id = "emergency"
    widget = "emergency_alert"
    default_duration = 10.0

    def wants_display(self, ctx) -> bool:
        return ctx.alert_flight is not None

    def shown_flight(self, ctx):
        return ctx.alert_flight

    def content_key(self) -> str | None:
        return "emergency"

    def render(self, img: Image.Image, t: float, ctx) -> None:
        f = ctx.alert_flight
        if f is None:
            return
        pal = ctx.palette
        big = fonts.get("9x15B")
        head = fonts.get("6x10")
        small = fonts.get("5x7")
        tiny = fonts.get("4x6")
        k = 0.3 + 0.7 * (0.5 + 0.5 * math.cos(t * 4.0))
        frame = draw.scale(pal.alert, k)
        draw.hline(img, 0, W - 1, 0, frame)
        draw.hline(img, 0, W - 1, H - 1, frame)
        draw.vline(img, 0, 0, H - 1, frame)
        draw.vline(img, W - 1, 0, H - 1, frame)

        sq = f.aircraft.squawk or "7700"
        draw.text(img, W // 2, 3, f"SQUAWK {sq}", big, pal.alert, align="center")
        draw.text(img, W // 2, 19, fi.squawk_meaning(sq), small if ctx.large else tiny,
                  draw.scale(pal.alert, 0.75), align="center")
        ident = fi.flight_number(f) or fi.identity(f)
        names = fi.airline_name_candidates(f)
        line = draw.first_fitting([f"{n} {ident}" for n in names] + [ident], head, W - 6)
        draw.text(img, W // 2, 28, line, head, pal.primary, align="center")
        r = f.route
        o = fi.airport_code(r.origin if r else None)
        d = fi.airport_code(r.destination if r else None)
        second = f"{o or '?'} > {d or '?'}" if (o or d) else (fi.type_long(f) or fi.registration(f))
        if ctx.large:
            second = second.upper()
        draw.text(img, W // 2, 40, draw.fit(second, small, W - 6), small, pal.secondary, align="center")
        u = ctx.units
        info = "  ".join(s for s in (
            units.format_altitude(f.aircraft.alt_ft, u, on_ground=fi.is_ground(f)),
            units.format_speed(f.aircraft.ground_speed_kt, u),
            units.format_distance(f.distance_km, u)) if s)
        draw.text(img, W // 2, 51, info, small, pal.accent, align="center")
