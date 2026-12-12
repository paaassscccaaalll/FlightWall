"""Overhead (default) screen: the closest flights, one at a time.

    +--------------------------------------------------------------+
    | [LX] SWISS                                         LX 318    |  header
    | ZRH --> LHR                                         (plane)  |  route (big)
    | Zurich - London  (scrolls if too long)                       |  cities
    | A20N    FL350^    452KT    12NM                              |  details
    | HB-JDA            . o . .                 AIRBUS A320NEO     |  footer
    +--------------------------------------------------------------+
"""

from __future__ import annotations

import math

from PIL import Image

from ... import units
from ...models import Flight
from .. import draw, fonts
from .. import flightinfo as fi
from .base import Screen, register

MAX_PER_VISIT = 5   # flights cycled per visit of this screen (nearest first)
W = 128


def _fonts():
    return {
        "head": fonts.get("6x10"),
        "badge": fonts.get("5x7"),
        "big": fonts.get("9x15B"),
        "mid": fonts.get("7x13B"),
        "small": fonts.get("5x7"),
        "tiny": fonts.get("4x6"),
    }


TREND_W = 5
LOGO_X = 20           # text indent next to a 16x16 airline logo


def _trend_arrow(img: Image.Image, x: int, y: int, trend: int, color) -> None:
    """5x3 px solid triangle (climb: up, descent: down), top row at y."""
    rows = [(2, 3), (1, 4), (0, 5)]
    if trend < 0:
        rows = rows[::-1]
    elif trend == 0:
        return
    for i, (a, b) in enumerate(rows):
        img.paste(color, (x + a, y + i, x + b, y + i + 1))


def render_flight(img: Image.Image, f: Flight, ctx, t: float, index: int = 0, count: int = 1) -> None:
    """Draw one flight card. Shared by the overhead and the alert screens."""
    F = _fonts()
    pal = ctx.palette
    u = ctx.units
    emergency = fi.is_emergency(f)

    # ---- header: logo or badge, airline name, flight number --------------
    big = F["big"]
    r = f.route
    o_code = fi.airport_code(r.origin if r else None)
    d_code = fi.airport_code(r.destination if r else None)
    icon_x, icon_y, icon_s = W - 17, 13, 15
    code = fi.airline_code(f)
    # a 16x16 logo sits top-left over header + route line, both indented next to it;
    # only if the route still fits left of the compass (else: the badge)
    lg = ctx.flight_logo(f) if hasattr(ctx, "flight_logo") else None
    if lg is not None and (o_code or d_code):
        route_w = big.width(o_code or "???") + 3 + 13 + 3 + big.width(d_code or "???")
        if LOGO_X + route_w > icon_x - 2:
            lg = None
    indent = 2
    x = 2
    if lg is not None:
        draw.logo(img, 1, 1, lg)
        x = indent = LOGO_X
    elif code:
        x = 1 + draw.badge(img, 1, 1, code, F["badge"], h=11) + 4
    fno = fi.flight_number(f)
    head = F["head"]
    names = [n for n in fi.airline_name_candidates(f) if n != code]
    head_y = 2
    reg_in_header = not names
    if code and not names:
        # airline known only by its code (badge): callsign left, registration right
        ident = fi.identity(f)
        reg = fi.registration(f)
        draw.text(img, x, head_y, draw.fit(ident, head, W - 4 - x), head, pal.primary)
        if reg and x + head.width(ident) + 8 + head.width(reg) < W:
            draw.text(img, W - 2, head_y, reg, head, draw.readable(draw.scale(pal.primary, 0.72)), align="right")
        reg_in_header = True
    elif names:
        right_w = head.width(fno) + 5 if fno else 0
        avail = W - 2 - x - right_w
        name = draw.first_fitting(names, head, avail)
        draw.text(img, x, head_y, name, head, pal.primary)
        if fno:
            draw.text(img, W - 2, head_y, fno, head, draw.readable(draw.scale(pal.primary, 0.72)), align="right")
    else:
        # no airline: call it by callsign/registration
        ident = fi.identity(f)
        reg = fi.registration(f)
        draw.text(img, x, head_y, draw.fit(ident, head, W - 4 - x), head, pal.primary)
        if reg and reg.replace("-", "") != ident.replace("-", "") and x + head.width(ident) + 8 + head.width(reg) < W:
            draw.text(img, W - 2, head_y, reg, head, draw.readable(draw.scale(pal.primary, 0.72)), align="right")

    # ---- route (big) -----------------------------------------------------
    route_y = 14 - big.metrics.cap_top + 1  # caps occupy rows 15..24
    cap_mid = route_y + big.metrics.cap_top + big.metrics.cap_height // 2
    city_y = 29
    small = F["small"]
    large = getattr(ctx, "large", False)
    city_col = draw.readable(draw.scale(pal.secondary, 0.62))
    if o_code or d_code:
        xo = indent
        w1 = draw.text(img, xo, route_y, o_code or "???", big, pal.secondary if o_code else pal.muted)
        ax = xo + w1 + 3
        draw.route_arrow(img, ax, cap_mid - 2, 13, draw.scale(pal.secondary, 0.55))
        draw.text(img, ax + 13 + 3, route_y, d_code or "???", big, pal.secondary if d_code else pal.muted)
        oc = fi.airport_city(r.origin if r else None)
        dc = fi.airport_city(r.destination if r else None)
        cities = f"{oc} - {dc}" if (oc and dc) else (oc or dc)
        if cities:
            draw.Marquee(small, W - 4, speed=16, pause=2.5).draw(
                img, 2, city_y, cities.upper() if large else cities, city_col, t)
    else:
        # no route known: show what the aircraft is instead
        mid = F["mid"]
        label = fi.type_long(f) or ("GROUND VEHICLE" if fi.is_ground(f) else "")
        if label:
            draw.Marquee(mid, icon_x - 2 - indent, speed=16, pause=2.5).draw(
                img, indent, 14 - mid.metrics.cap_top + 1, label, pal.secondary, t)
        sub = (f.info.operator if f.info and f.info.operator else "") or "Route unknown"
        draw.Marquee(small, W - 4, speed=16, pause=2.5).draw(
            img, 2, city_y, sub.upper() if large else sub, city_col, t)

    # ---- heading icon ---------------------------------------------------
    trk = f.aircraft.track_deg
    if trk is not None and not fi.is_ground(f):
        # ring bright enough to survive low (night) brightness, still clearly secondary
        draw.compass_ring(img, icon_x, icon_y, icon_s, draw.scale(pal.muted, 0.85), north=pal.soft)
        draw.heading_icon(img, icon_x + 2, icon_y + 2, trk, pal.primary, size=icon_s - 4)

    # ---- details line: type, altitude, speed, distance -------------------
    det_y = 41
    ac = f.aircraft
    alt = units.format_altitude(ac.alt_ft, u, on_ground=fi.is_ground(f))
    items: list[tuple[str, tuple]] = []
    tcode = fi.type_label(f)
    big_shows_type = not (o_code or d_code) and fi.type_long(f) == tcode
    if tcode and not big_shows_type:
        items.append((tcode, pal.soft))
    if alt:
        items.append((alt, pal.accent))
    spd = units.format_speed(ac.ground_speed_kt, u)
    if spd and not (fi.is_ground(f) and (ac.ground_speed_kt or 0) < 1):
        items.append((spd, pal.accent))
    dist = units.format_distance(f.distance_km, u)
    if dist:
        items.append((dist, pal.accent))
    trend = fi.vertical_trend(f) if alt and alt != "GND" else 0
    widths = [small.width(s) + (TREND_W + 1 if (s == alt and trend) else 0) for s, _ in items]
    if items:
        total = sum(widths)
        gaps = len(items) - 1
        # spread over the full width (right edge aligned) unless that gets too airy
        gap = max(3, min(14, (W - 4 - total) // gaps)) if gaps else 0
        x = 2
        for i, ((s, col), wdt) in enumerate(zip(items, widths)):
            if gaps and i == len(items) - 1 and gap < 14:
                x = W - 2 - wdt  # last item flush right
            draw.text(img, x, det_y, s, small, col)
            if s == alt and trend:
                _trend_arrow(img, x + small.width(s) + 1, det_y + 2, trend,
                             pal.accent if trend > 0 else pal.primary)
            x += wdt + gap

    # ---- footer: registration + model name, rotation dots ----------------
    tiny = F["tiny"]
    foot_y = 51
    has_route = bool(o_code or d_code)
    model = fi.type_long(f) if has_route else ""
    reg = "" if reg_in_header else fi.registration(f)
    if emergency:
        sq = ac.squawk or "7700"
        reg = f"SQUAWK {sq}"
    model = model if model and model != tcode else ""
    if large:
        # one 5x7 upper-case line: registration left, model right; alternate if both don't fit
        _footer_large(img, small, reg, model.upper(), pal.alert if emergency else pal.muted, pal.muted, t)
    else:
        if reg:
            draw.text(img, 2, foot_y, reg, tiny, pal.alert if emergency else pal.muted)
        if model:
            left = 2 + (tiny.width(reg) + 6 if reg else 0)
            draw.text(img, W - 2, foot_y, draw.fit(model, tiny, W - 2 - left), tiny, pal.muted, align="right")
    if count > 1:
        draw.progress_dots(img, W // 2, 61, count, index, draw.scale(pal.primary, 0.85), pal.dim, gap=4)

    if emergency:
        # pulsing 1-px red frame: visible from across the room, tiny lit area
        k = 0.35 + 0.65 * (0.5 + 0.5 * math.cos(t * 4.0))
        c = draw.scale(pal.alert, k)
        draw.hline(img, 0, W - 1, 0, c)
        draw.hline(img, 0, W - 1, 63, c)
        draw.vline(img, 0, 0, 63, c)
        draw.vline(img, W - 1, 0, 63, c)


FOOT_Y_LARGE = 51
ALTERNATE_S = 3.0


def _footer_large(img, font, reg: str, model: str, reg_col, model_col, t: float) -> None:
    y = FOOT_Y_LARGE
    if reg and model and font.width(reg) + 6 + font.width(model) > W - 4:
        # not enough room for both: show them in turn
        if int(t // ALTERNATE_S) % 2:
            reg = ""
        else:
            model = ""
    if reg:
        draw.text(img, 2, y, draw.fit(reg, font, W - 4), font, reg_col)
    if model:
        left = 2 + (font.width(reg) + 6 if reg else 0)
        draw.text(img, W - 2, y, draw.fit(model, font, W - 2 - left), font, model_col, align="right")


@register
class OverheadScreen(Screen):
    id = "overhead"

    def __init__(self) -> None:
        self._hex: str | None = None
        self._since = 0.0
        self._idx = 0
        self._count = 0

    def wants_display(self, ctx) -> bool:
        return bool(ctx.flights)

    def _candidates(self, ctx) -> list[Flight]:
        return list(ctx.flights[:MAX_PER_VISIT])

    def duration(self, ctx) -> float:
        n = max(1, min(len(ctx.flights), MAX_PER_VISIT))
        return float(ctx.config.display.rotation_seconds * n)

    def on_enter(self, ctx) -> None:
        self._hex = None

    def update(self, ctx, t: float) -> None:
        cands = self._candidates(ctx)
        self._count = len(cands)
        if not cands:
            self._hex = None
            return
        hexes = [f.aircraft.hex for f in cands]
        if ctx.focus_hex:
            focus = next((f for f in ctx.flights if f.aircraft.hex == ctx.focus_hex), None)
            if focus is not None:
                if focus.aircraft.hex not in hexes:
                    cands.insert(0, focus)
                    hexes.insert(0, focus.aircraft.hex)
                    self._count = len(cands)
                if self._hex != ctx.focus_hex:
                    self._hex, self._since = ctx.focus_hex, ctx.mono
            ctx.focus_hex = None
        rot = ctx.config.display.rotation_seconds
        if self._hex not in hexes:
            # first flight of the visit, or the shown one left range: nearest next
            nxt = 0 if self._hex is None else min(self._idx, len(hexes) - 1)
            self._hex, self._since = hexes[nxt], ctx.mono
        elif ctx.mono - self._since >= rot and len(hexes) > 1:
            i = (hexes.index(self._hex) + 1) % len(hexes)
            self._hex, self._since = hexes[i], ctx.mono
        self._idx = hexes.index(self._hex)

    def shown_flight(self, ctx) -> Flight | None:
        return self.current(ctx)

    def current(self, ctx) -> Flight | None:
        for f in ctx.flights:
            if f.aircraft.hex == self._hex:
                return f
        return ctx.flights[0] if ctx.flights else None

    def content_key(self) -> str | None:
        return self._hex

    def render(self, img: Image.Image, t: float, ctx) -> None:
        f = self.current(ctx)
        if f is None:
            return
        render_flight(img, f, ctx, ctx.mono - self._since, self._idx, self._count)
