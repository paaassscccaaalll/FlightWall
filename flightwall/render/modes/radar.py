"""Radar screen: a round scope with every flight in range plus details of one.

    +-------------------------------+--------------------------------+
    |        .-~~~~-.     N         | [LX] LX 318                    |
    |      /    .     \\             | ZRH>LHR                        |
    |     |  .  +  *-  |            | FL350 ^                        |
    |      \\    sweep  /            | 452KT                          |
    |  15KM `-.____.-'              | NE 3.5NM              A20N     |
    +-------------------------------+--------------------------------+

Home is the centre, the outer ring is config.location.radius_km, "up" is
config.display.radar_up_deg (0 = north). The sweep turns once per SWEEP_S;
blips light up as it passes and fade to a faint glow (phosphor look).
Faint reference points (well-known cities, mountains as a small "^", airports;
see render/landmarks.py) show where things are. Everything static (rings, N,
labels, landmarks) is cached; per frame we paste one rotated sweep mask and a
few small blips.
"""

from __future__ import annotations

import heapq
import math
from collections import deque
from functools import lru_cache

from PIL import Image, ImageDraw

from ... import units
from ...models import Flight
from .. import draw, fonts
from .. import flightinfo as fi
from .base import Screen, enabled_modes, register

W, H = 128, 64
S = 61                    # scope box (odd: exact centre pixel)
SX, SY = 1, 1             # scope box top-left
R = S // 2                # 30 px radius
CX, CY = SX + R, SY + R   # centre pixel (31, 31)
SWEEP_S = 4.0             # seconds per revolution
TRAIL_DEG = 70.0          # sweep afterglow
TEXT_X = 66
MAX_SELECT = 5
HIST_LEN = 8              # positions kept per aircraft
HIST_EVERY = 3.0          # s between stored positions
HIST_MAX_AGE = 90.0       # s; older points/aircraft are dropped
HIST_MAX_HEX = 200
VEC_X_MAX = SX + S - 1    # heading vector never leaves the scope box (text column starts at 64+)
BLIP_LEVELS = 8           # quantised blip brightness (pre-scaled colours)
MAX_LANDMARKS = 6         # reference points (cities, mountains, airports) on the scope


# ------------------------------------------------------------------ geometry

def _finite(v, default: float = 0.0) -> float:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def blip_xy(bearing_deg: float, distance_km: float, radius_km: float, up_deg: float = 0.0,
            cx: int = CX, cy: int = CY, r: int = R) -> tuple[int, int] | None:
    """Pixel of an aircraft at bearing/distance from home. Beyond the range it is
    clamped to the edge, so 'just outside' aircraft still show on the rim.
    None if the position is not a finite number (NaN/inf from a bad feed)."""
    b = 0.0 if bearing_deg is None else _finite(bearing_deg, math.nan)
    dkm = 0.0 if distance_km is None else _finite(distance_km, math.nan)
    if math.isnan(b) or math.isnan(dkm):
        return None
    radius_km = max(0.1, _finite(radius_km, 0.1))
    frac = max(0.0, dkm) / radius_km
    rr = min(frac, 1.0) * (r - 1)
    a = math.radians(b - _finite(up_deg))
    return int(round(cx + rr * math.sin(a))), int(round(cy - rr * math.cos(a)))


def range_label(radius_km: float, unit_sys: str) -> str:
    """Outer-ring range, whole numbers from 5 up so it stays tiny: '15KM', '8NM', '2.5MI'."""
    s = units.format_distance(radius_km, unit_sys)
    num = s.rstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    unit = s[len(num):]
    try:
        v = float(num)
    except ValueError:
        return s
    return (f"{v:.0f}" if v >= 5 else f"{v:g}") + unit


def compass8(bearing_deg: float | None) -> str:
    bearing_deg = _finite(bearing_deg, math.nan) if bearing_deg is not None else math.nan
    if math.isnan(bearing_deg):
        return ""
    return ["N", "NE", "E", "SE", "S", "SW", "W", "NW"][int(((bearing_deg % 360) + 22.5) // 45) % 8]


def _vec(x: int, y: int, deg: float, length: float, x_max: float | None = None) -> tuple[int, int]:
    """End point of a vector from (x, y); clipped so that it never passes x_max."""
    deg, length = _finite(deg, math.nan), _finite(length)
    if math.isnan(deg):
        return x, y
    a = math.radians(deg)
    dx, dy = length * math.sin(a), -length * math.cos(a)
    if x_max is not None and x + dx > x_max and dx > 0:
        k = max(0.0, (x_max - x) / dx)
        dx, dy = dx * k, dy * k
    return int(round(x + dx)), int(round(y + dy))


def north_label_xy(up_deg: float, large: bool = False) -> tuple[int, int]:
    """Centre of the 'N' letter: R-5 from home (R-6 for the taller 5x7 letter), clear
    of the rim tick and of the 2/3 ring."""
    return _vec(CX, CY, -up_deg, R - (6 if large else 5))


# ------------------------------------------------------------------ landmarks

def _overlaps(a, b) -> bool:
    """Inclusive pixel boxes (x0, y0, x1, y1)."""
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def _in_scope(box) -> bool:
    """Labels may cross the rim, but stay in the scope's half of the panel."""
    return box[0] >= 0 and box[1] >= 0 and box[2] <= SX + S and box[3] <= H - 1


@lru_cache(maxsize=8)
def landmark_layout(lat: float, lon: float, radius_km: float, up_deg: int, large: bool = False,
                    unit_sys: str = "aviation") -> tuple:
    """Up to MAX_LANDMARKS reference points that fit without overlapping each other,
    the home marker, the N letter or the range label:
    ((kind, x, y, label, text_x, text_cap_top_y), ...)."""
    from .. import landmarks
    f = fonts.get("5x7" if large else "tom-thumb")
    h = f.metrics.cap_height
    nx, ny = north_label_xy(up_deg, large)
    nf = fonts.get("5x7" if large else "tom-thumb")
    nw, nh = nf.width("N"), nf.metrics.cap_height
    lf = fonts.get("5x7" if large else "4x6")
    rw = lf.width(range_label(radius_km, unit_sys)) + 1
    taken = [(CX - 3, CY - 3, CX + 3, CY + 3),                                      # home marker
             (nx - nw // 2 - 1, ny - nh // 2 - 1, nx + nw // 2 + 1, ny + nh // 2 + 1),  # N letter
             (0, H - lf.height - 2, rw + 1, H - 1)]                                 # range label
    out = []
    for lm, dkm, brg in landmarks.nearby(lat, lon, radius_km * 0.95):
        if len(out) >= MAX_LANDMARKS:
            break
        p = blip_xy(brg, dkm, radius_km, up_deg)
        if p is None:
            continue
        x, y = p
        mark = (x - 1, y - 1, x + 1, y + 1)
        if any(_overlaps(mark, t) for t in taken):
            continue
        w = f.width(lm.label)
        for tx, ty in ((x + 3, y - h // 2), (x - 3 - w, y - h // 2), (x - w // 2, y - 3 - h), (x - w // 2, y + 3)):
            box = (tx - 1, ty - 1, tx + w, ty + h)
            if _in_scope(box) and not any(_overlaps(box, t) for t in taken):
                break
        else:
            continue
        taken += [mark, box]
        out.append((lm.kind, x, y, lm.label, tx, ty))
    return tuple(out)


def _draw_landmarks(img: Image.Image, marks: tuple, mark_col: tuple, text_col: tuple, large: bool) -> None:
    if not marks:
        return
    f = fonts.get("5x7" if large else "tom-thumb")
    for kind, x, y, label, tx, ty in marks:
        if kind == "mountain":
            for px, py in ((x, y - 1), (x - 1, y), (x + 1, y)):
                img.putpixel((px, py), mark_col)
        else:
            img.putpixel((x, y), mark_col)
        draw.text(img, tx, ty - f.metrics.cap_top, label, f, text_col)


# ------------------------------------------------------------------ cached layers

@lru_cache(maxsize=8)
def _static_layer(radius_km: float, up_deg: int, unit_sys: str, ring_col: tuple, rim_col: tuple,
                  north_col: tuple, label_col: tuple, large: bool = False, marks: tuple = (),
                  mark_col: tuple = (100, 104, 110), mark_text_col: tuple = (76, 79, 83)) -> Image.Image:
    img = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(img)
    for k, col in ((1, ring_col), (2, ring_col)):
        rr = R * k / 3.0
        d.ellipse((CX - rr, CY - rr, CX + rr, CY + rr), outline=col)
    d.ellipse((CX - R, CY - R, CX + R, CY + R), outline=rim_col)
    # cross hairs: 1 px dots every 4 px, very dim
    for i in range(-R + 2, R - 1, 4):
        img.putpixel((CX + i, CY), ring_col)
        img.putpixel((CX, CY + i), ring_col)
    _draw_landmarks(img, marks, mark_col, mark_text_col, large)
    # north tick on the rim + letter just inside
    nx, ny = _vec(CX, CY, -up_deg, R)
    nx2, ny2 = _vec(CX, CY, -up_deg, R - 2)
    d.line((nx, ny, nx2, ny2), fill=north_col)
    tf = fonts.get("5x7" if large else "tom-thumb")
    lx, ly = north_label_xy(up_deg, large)
    m = tf.metrics
    draw.text(img, lx - tf.width("N") // 2, ly - m.cap_top - m.cap_height // 2, "N", tf, north_col)
    # range label (outer ring) in the bottom-left corner; in 5x7 it touches the rim,
    # so it gets a black backing
    label = range_label(radius_km, unit_sys)
    lf = fonts.get("5x7" if large else "4x6")
    if large:
        img.paste((0, 0, 0), (0, H - lf.height - 1, lf.width(label) + 1, H))
    draw.text(img, 0, H - lf.height, label, lf, label_col)
    return img


@lru_cache(maxsize=1)
def _sweep_base() -> Image.Image:
    """'L' mask of the sweep afterglow pointing up (12 o'clock), trail counter-clockwise."""
    ss = 4
    big = S * ss
    im = Image.new("L", (big, big), 0)
    d = ImageDraw.Draw(im)
    steps = 28
    for i in range(steps):
        # PIL angles: 0 = 3 o'clock, clockwise; "up" = -90
        a1 = -90 - TRAIL_DEG * (i + 1) / steps
        a0 = -90 - TRAIL_DEG * i / steps
        v = int(78 * (1 - i / steps) ** 1.6)
        d.pieslice((0, 0, big - 1, big - 1), a1, a0, fill=v)
    return im.resize((S, S), Image.BOX)


@lru_cache(maxsize=120)
def _sweep_mask(step: int) -> Image.Image:
    """Sweep rotated clockwise by step*3 degrees."""
    return _sweep_base().rotate(-step * 3, resample=Image.BILINEAR)


# ------------------------------------------------------------------ screen

def _priority(f: Flight) -> tuple:
    tags = set(f.tags or [])
    if fi.is_emergency(f):
        p = 0
    elif tags & {"rare", "military", "helicopter"} or f.aircraft.is_military:
        p = 1
    else:
        p = 2
    return (p, _finite(f.distance_km, math.inf) if f.distance_km is not None else math.inf)


class _Frame:
    """Everything about the flight list that only changes when the data does:
    blip pixels, screen angles, emergency flags, the selection candidates."""
    __slots__ = ("flights", "n", "radius", "up", "blips", "cands")

    def __init__(self, flights: list, radius: float, up: int):
        self.flights, self.n, self.radius, self.up = flights, len(flights), radius, up
        blips = []
        for f in flights:
            xy = blip_xy(f.bearing_deg, f.distance_km, radius, up)
            if xy is None:
                continue
            x, y = xy
            a = (_finite(f.bearing_deg) - up) % 360
            # the 2x2 blip as a ready-made point list (drawn in one call per brightness level)
            blips.append((f.aircraft.hex, ((x, y), (x + 1, y), (x, y + 1), (x + 1, y + 1)), a,
                          fi.is_emergency(f)))
        self.blips = blips
        self.cands = heapq.nsmallest(MAX_SELECT, flights, key=_priority)

    def valid(self, flights: list, radius: float, up: int) -> bool:
        return flights is self.flights and len(flights) == self.n and radius == self.radius and up == self.up


def _make_level_lut() -> tuple:
    """Degrees since the sweep passed -> brightness level (full just after, faint glow later)."""
    top = BLIP_LEVELS - 1
    return tuple(int(top * math.exp(-(d / 360.0 * SWEEP_S) / 1.1) + 0.5) for d in range(361))


_LEVEL_LUT = _make_level_lut()


@lru_cache(maxsize=8)
def _level_colours(col: tuple) -> tuple:
    """BLIP_LEVELS pre-scaled colours from the faint glow (0.3) to full (1.0)."""
    return tuple(draw.scale(col, 0.3 + 0.7 * i / (BLIP_LEVELS - 1)) for i in range(BLIP_LEVELS))


@register
class RadarScreen(Screen):
    id = "radar"
    default_duration = 20.0
    can_show_empty = True   # may show an empty scope if it is the only configured mode

    def __init__(self) -> None:
        self._hex: str | None = None
        self._since = 0.0
        self._idx = 0
        self._count = 0
        self.history: dict[str, deque] = {}
        self._hist_at: dict[str, float] = {}
        self._frame: _Frame | None = None

    def wants_display(self, ctx) -> bool:
        if ctx.flights:
            return True
        return enabled_modes(ctx) == ["radar"]

    def duration(self, ctx) -> float:
        n = max(1, min(len(ctx.flights), MAX_SELECT))
        return float(max(self.default_duration, ctx.config.display.rotation_seconds * min(n, 3)))

    def content_key(self) -> str | None:
        return "radar"  # selection changes are not screen transitions

    # selection ----------------------------------------------------------
    def _data(self, ctx) -> _Frame:
        """Per-data-update cache (rebuilt when the flight list object changes)."""
        radius = _finite(ctx.config.location.radius_km, 0.1)
        up = int(_finite(getattr(ctx.config.display, "radar_up_deg", 0) or 0)) % 360
        fr = self._frame
        if fr is None or not fr.valid(ctx.flights, radius, up):
            fr = self._frame = _Frame(ctx.flights, radius, up)
        return fr

    def _candidates(self, ctx) -> list[Flight]:
        return self._data(ctx).cands

    def observe(self, ctx) -> None:
        """Called every frame by the renderer, also while another screen is shown:
        keeps the candidates' trails warm. Cheap: cached per data update."""
        self._record(ctx, self._candidates(ctx))

    def update(self, ctx, t: float) -> None:
        cands = self._candidates(ctx)
        self._record(ctx, cands)
        self._count = len(cands)
        if not cands:
            self._hex = None
            return
        hexes = [f.aircraft.hex for f in cands]
        rot = ctx.config.display.rotation_seconds
        if self._hex not in hexes:
            self._hex, self._since = hexes[0], ctx.mono
        elif ctx.mono - self._since >= rot and len(hexes) > 1:
            self._hex = hexes[(hexes.index(self._hex) + 1) % len(hexes)]
            self._since = ctx.mono
        self._idx = hexes.index(self._hex)

    def _record(self, ctx, flights: list[Flight]) -> None:
        """Bounded position history (bearing, distance) of the selection candidates."""
        now = ctx.mono
        for f in flights:
            if blip_xy(f.bearing_deg, f.distance_km, 1.0) is None:
                continue
            h = f.aircraft.hex
            if now - self._hist_at.get(h, -1e9) < HIST_EVERY:
                continue
            self._hist_at[h] = now
            dq = self.history.get(h)
            if dq is None:
                dq = self.history[h] = deque(maxlen=HIST_LEN)
            dq.append((now, f.bearing_deg, f.distance_km))
        # prune by age, then hard cap
        for h in [h for h, ts in self._hist_at.items() if now - ts > HIST_MAX_AGE]:
            self._hist_at.pop(h, None)
            self.history.pop(h, None)
        if len(self.history) > HIST_MAX_HEX:
            for h, _ in sorted(self._hist_at.items(), key=lambda kv: kv[1])[: len(self.history) - HIST_MAX_HEX]:
                self._hist_at.pop(h, None)
                self.history.pop(h, None)

    def shown_flight(self, ctx) -> Flight | None:
        return self.selected(ctx)

    def selected(self, ctx) -> Flight | None:
        if self._hex is None:
            return None
        for f in self._candidates(ctx):
            if f.aircraft.hex == self._hex:
                return f
        return next((f for f in ctx.flights if f.aircraft.hex == self._hex), None)

    # drawing ------------------------------------------------------------
    def render(self, img: Image.Image, t: float, ctx) -> None:
        pal = ctx.palette
        fr = self._data(ctx)
        up, radius = fr.up, fr.radius
        phosphor = pal.accent
        marks = ()
        if getattr(ctx.config.display, "radar_landmarks", True):
            loc = ctx.config.location
            marks = landmark_layout(round(_finite(loc.lat), 4), round(_finite(loc.lon), 4), radius, up, ctx.large,
                                    ctx.units)
        static = _static_layer(radius, up, ctx.units, (24, 34, 28),
                               draw.scale(phosphor, 0.28), draw.scale(pal.muted, 1.2), pal.muted, ctx.large,
                               marks, draw.scale(pal.soft, 0.6), draw.scale(pal.soft, 0.5))
        img.paste(static, (0, 0))

        # sweep (screen angle; clockwise from up)
        sweep = (ctx.mono % SWEEP_S) / SWEEP_S * 360.0
        img.paste(phosphor, (SX, SY), _sweep_mask(int(sweep // 3) % 120))
        ex, ey = _vec(CX, CY, sweep, R - 1)
        ImageDraw.Draw(img).line((CX, CY, ex, ey), fill=draw.scale(phosphor, 0.45))

        # home marker
        img.paste(pal.soft, (CX - 1, CY, CX + 2, CY + 1))
        img.paste(pal.soft, (CX, CY - 1, CX + 1, CY + 2))

        sel = self.selected(ctx)
        sel_hex = sel.aircraft.hex if sel is not None else None
        # bucket blips by (emergency, brightness level), then one draw call per bucket
        buckets: list[list] = [[] for _ in range(2 * BLIP_LEVELS)]
        lut = _LEVEL_LUT
        for h, pts, a, emerg in fr.blips:
            if h == sel_hex:
                continue
            buckets[lut[int((sweep - a) % 360)] + (BLIP_LEVELS if emerg else 0)].extend(pts)
        dr = ImageDraw.Draw(img)
        for cols, off in ((_level_colours(tuple(phosphor)), 0), (_level_colours(tuple(pal.alert)), BLIP_LEVELS)):
            for lvl in range(BLIP_LEVELS):        # dim first, bright on top
                pts = buckets[off + lvl]
                if pts:
                    dr.point(pts, fill=cols[lvl])

        if sel is not None:
            self._draw_selected(img, ctx, sel, radius, up, t)
            self._draw_text(img, ctx, sel)
        elif not ctx.flights:
            a, b = ("NO AIRCRAFT", "IN RANGE") if ctx.large else ("no aircraft", "in range")
            draw.text(img, TEXT_X + 31, 24, a, fonts.get("5x7"), pal.muted, align="center")
            draw.text(img, TEXT_X + 31, 34, b, fonts.get("5x7"), pal.muted, align="center")

        if not ctx.online:
            draw.offline_dot(img, t)

    def _draw_selected(self, img, ctx, f: Flight, radius: float, up: int, t: float) -> None:
        pal = ctx.palette
        col = pal.alert if fi.is_emergency(f) else pal.primary
        # trail of recent positions (dim dots)
        hist = list(self.history.get(f.aircraft.hex, ()))[:-1]
        for i, (_, b, dkm) in enumerate(hist):
            p = blip_xy(b, dkm, radius, up)
            if p is not None:
                img.paste(draw.scale(col, 0.15 + 0.25 * (i + 1) / max(1, len(hist))), (p[0], p[1], p[0] + 1, p[1] + 1))
        p = blip_xy(f.bearing_deg, f.distance_km, radius, up)
        if p is None:
            return
        x, y = p
        trk = f.aircraft.track_deg
        if trk is not None and not fi.is_ground(f) and math.isfinite(_finite(trk, math.nan)):
            ex, ey = _vec(x, y, trk - up, 6, x_max=VEC_X_MAX)
            ImageDraw.Draw(img).line((x, y, ex, ey), fill=draw.scale(col, 0.75))
        pulse = 0.75 + 0.25 * math.sin(t * 5)
        img.paste(draw.scale(col, pulse), (x - 1, y - 1, x + 2, y + 2))

    def _draw_text(self, img, ctx, f: Flight) -> None:
        pal = ctx.palette
        u = ctx.units
        head = fonts.get("6x10")
        small = fonts.get("5x7")
        tiny = fonts.get("4x6")
        tw = W - TEXT_X - 1
        x = TEXT_X
        # line 1: badge + flight number / identity
        code = fi.airline_code(f)
        ident = fi.flight_number(f) or fi.identity(f)
        lg = ctx.flight_logo(f) if hasattr(ctx, "flight_logo") else None
        x2 = x   # line 2 start: indented next to a logo (logo spans lines 1-2)
        if lg is not None:
            draw.logo(img, x, 1, lg)
            x2 = x + lg.width + 3
            draw.text(img, x2, 2, draw.fit(ident, head, W - 1 - x2), head,
                      pal.alert if fi.is_emergency(f) else pal.primary)
        elif code and ident.replace(" ", "").startswith(code):
            bw = draw.badge(img, x, 1, code, small, h=11)
            rest = ident[len(code):].strip() if ident.startswith(code) else ident
            draw.text(img, x + bw + 3, 2, draw.fit(rest, head, tw - bw - 3), head,
                      pal.alert if fi.is_emergency(f) else pal.primary)
        else:
            draw.text(img, x, 2, draw.fit(ident, head, tw), head, pal.alert if fi.is_emergency(f) else pal.primary)
        # line 2: route, else model / operator
        r = f.route
        o = fi.airport_code(r.origin if r else None)
        d = fi.airport_code(r.destination if r else None)
        if o or d:
            line2, c2 = f"{o or '?'}>{d or '?'}", pal.secondary
        else:
            line2, c2 = (fi.type_long(f) or (f.info.operator if f.info and f.info.operator else "")), pal.secondary
        if line2:
            if ctx.large:
                line2 = line2.upper()
            draw.Marquee(small, W - 1 - x2, speed=14, pause=2.0).draw(img, x2, 15, line2, c2, ctx.mono)
        # altitude (+ trend), speed, direction + distance
        ac = f.aircraft
        alt = units.format_altitude(ac.alt_ft, u, on_ground=fi.is_ground(f))
        if alt:
            w = draw.text(img, x, 25, alt, head, pal.accent)
            trend = fi.vertical_trend(f) if alt != "GND" else 0
            if trend:
                rows = [(2, 3), (1, 4), (0, 5)]
                if trend < 0:
                    rows = rows[::-1]
                c = pal.accent if trend > 0 else pal.primary
                for i, (a, b) in enumerate(rows):
                    img.paste(c, (x + w + 2 + a, 29 + i, x + w + 2 + b, 30 + i))
        spd = units.format_speed(ac.ground_speed_kt, u)
        if spd:
            draw.text(img, x, 37, spd, small, draw.scale(pal.accent, 0.85))
        dist = units.format_distance(f.distance_km, u)
        where = " ".join(s for s in (compass8(f.bearing_deg) if f.distance_km and f.distance_km > 0.05 else "",
                                     dist) if s)
        if where:
            draw.text(img, x, 46, where, small, pal.soft)
        tc = fi.type_label(f)
        if tc:
            if ctx.large:
                draw.text(img, W - 1, H - small.height, tc.upper(), small, pal.muted, align="right")
            else:
                draw.text(img, W - 1, 57, tc, tiny, pal.muted, align="right")
        if self._count > 1:
            draw.progress_dots(img, x + 12, 60, self._count, self._idx, draw.scale(pal.primary, 0.85), pal.dim,
                               gap=4)
