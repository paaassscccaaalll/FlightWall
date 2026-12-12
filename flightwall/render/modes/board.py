"""Departure-board style list of every flight in range (scrolls if long)."""

from __future__ import annotations

from PIL import Image

from ... import units
from .. import draw, fonts
from .. import flightinfo as fi
from .base import Screen, register

W, H = 128, 64
ROW_H = 9
HEAD_H = 9
PAUSE = 2.5
SPEED = 6.0  # px/s vertical scroll

# column x positions (5x7 font, 5 px per char); DIST is right-aligned
X_FLIGHT, X_TO, X_ALT = 1, 39, 60
# large text: 6x10 rows, 4 visible, no distance column (the list is sorted by it anyway)
ROW_H_L, HEAD_H_L = 13, 10
X_TO_L = 46


def _layout(ctx) -> tuple[int, int]:
    return (ROW_H_L, HEAD_H_L) if getattr(ctx, "large", False) else (ROW_H, HEAD_H)


def _row(f, u: str) -> tuple[str, str, str, str]:
    r = f.route
    flight = (fi.flight_number(f).replace(" ", "") or fi.registration(f).replace("-", "")
              or f.aircraft.hex.upper())
    to = fi.airport_code(r.destination if r else None)
    alt = units.format_altitude(f.aircraft.alt_ft, u, on_ground=fi.is_ground(f))
    dist = units.format_distance(f.distance_km, u)
    return flight, to, alt, dist


@register
class BoardScreen(Screen):
    id = "board"
    widget = "board"
    default_duration = 12.0

    def wants_display(self, ctx) -> bool:
        return len(ctx.flights) >= 2  # a one-line board adds nothing to overhead

    def duration(self, ctx) -> float:
        row_h, head_h = _layout(ctx)
        rows_visible = (H - head_h) // row_h
        extra = max(0, len(ctx.flights) - rows_visible) * row_h
        return max(self.default_duration, 2 * PAUSE + extra / SPEED + 1.0)

    def content_key(self) -> str | None:
        return "board"

    def render(self, img: Image.Image, t: float, ctx) -> None:
        pal = ctx.palette
        small = fonts.get("5x7")
        tiny = fonts.get("4x6")
        u = ctx.units
        rows = [_row(f, u) for f in ctx.flights]
        if ctx.large:
            self._render_large(img, t, ctx, rows)
            return

        # list area (drawn first, header covers it when scrolling)
        content_h = len(rows) * ROW_H
        view_h = H - HEAD_H
        off = draw.marquee_offset(content_h, view_h, t, speed=SPEED, pause=PAUSE)
        first = off // ROW_H
        y0 = HEAD_H + 1 - (off % ROW_H)
        for i in range(first, min(len(rows), first + view_h // ROW_H + 2)):
            flight, to, alt, dist = rows[i]
            y = y0 + (i - first) * ROW_H
            if y >= H:
                break
            col = pal.alert if fi.is_emergency(ctx.flights[i]) else pal.primary
            draw.text(img, X_FLIGHT, y, draw.fit(flight, small, X_TO - X_FLIGHT - 2, ""), small, col)
            draw.text(img, X_TO, y, to or "-", small, pal.secondary if to else pal.muted)
            draw.text(img, X_ALT, y, alt, small, pal.accent)
            draw.text(img, W - 1, y, dist, small, draw.readable(draw.scale(pal.accent, 0.7)), align="right")

        # header
        img.paste((0, 0, 0), (0, 0, W, HEAD_H))
        for x, s in ((X_FLIGHT, "FLIGHT"), (X_TO, "TO"), (X_ALT, "ALT")):
            draw.text(img, x, 1, s, tiny, pal.muted)
        draw.text(img, W - 1, 1, "DIST", tiny, pal.muted, align="right")
        draw.hline(img, 0, W - 1, HEAD_H - 1, pal.dim)
        if not ctx.online:
            draw.offline_dot(img, t)

    def _render_large(self, img: Image.Image, t: float, ctx, rows) -> None:
        pal = ctx.palette
        head = fonts.get("6x10")
        small = fonts.get("5x7")
        content_h = len(rows) * ROW_H_L
        view_h = H - HEAD_H_L
        off = draw.marquee_offset(content_h, view_h, t, speed=SPEED, pause=PAUSE)
        first = off // ROW_H_L
        y0 = HEAD_H_L + 2 - (off % ROW_H_L)
        for i in range(first, min(len(rows), first + view_h // ROW_H_L + 2)):
            flight, to, alt, _dist = rows[i]
            y = y0 + (i - first) * ROW_H_L
            if y >= H:
                break
            col = pal.alert if fi.is_emergency(ctx.flights[i]) else pal.primary
            draw.text(img, X_FLIGHT, y, draw.fit(flight, head, X_TO_L - X_FLIGHT - 3, ""), head, col)
            draw.text(img, X_TO_L, y, to or "-", head, pal.secondary if to else pal.muted)
            draw.text(img, W - 1, y, alt, head, pal.accent, align="right")
        img.paste((0, 0, 0), (0, 0, W, HEAD_H_L))
        draw.text(img, X_FLIGHT, 1, "FLIGHT", small, pal.muted)
        draw.text(img, X_TO_L, 1, "TO", small, pal.muted)
        draw.text(img, W - 1, 1, "ALT", small, pal.muted, align="right")
        draw.hline(img, 0, W - 1, HEAD_H_L - 1, pal.dim)
        if not ctx.online:
            draw.offline_dot(img, t)
