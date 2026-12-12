"""Idle screen: big clock, date, local weather, flights seen today."""

from __future__ import annotations

from PIL import Image

from .. import draw, fonts
from ..context import weather_fields
from .base import Screen, register
from .stats import flights_today

DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
W = 128


def clock_strings(now, h24: bool) -> tuple[str, str]:
    """('14:05', '') or ('2:05', 'PM')."""
    if h24:
        return f"{now.hour:02d}:{now.minute:02d}", ""
    h = now.hour % 12 or 12
    return f"{h}:{now.minute:02d}", ("AM" if now.hour < 12 else "PM")


def date_string(now) -> str:
    return f"{DAYS[now.weekday()]} {now.day} {MONTHS[now.month - 1]}"


@register
class IdleScreen(Screen):
    id = "idle"
    default_duration = 30.0

    def content_key(self) -> str | None:
        return "idle"

    def render(self, img: Image.Image, t: float, ctx) -> None:
        pal = ctx.palette
        now = ctx.now
        clock_font = fonts.get("7x13B")
        small = fonts.get("5x7")
        head = fonts.get("6x10")

        # ---- clock -----------------------------------------------------
        if ctx.clock_ok:
            hm, ampm = clock_strings(now, ctx.config.display.clock_24h)
        else:  # time not synced yet (no RTC on the Pi): better no time than a wrong one
            hm, ampm = "--:--", ""
        scale = 2
        cw = draw.big_digits(img, 0, 0, hm, clock_font, pal.primary, scale, measure_only=True)
        ampm_w = small.width(ampm) + 3 if ampm else 0
        x = (W - cw - ampm_w) // 2
        y = 3 - clock_font.metrics.cap_top * scale + 2   # digit ink rows 5..22
        colon = draw.scale(pal.primary, 0.55)
        draw.big_digits(img, x, y, hm, clock_font, pal.primary, scale, colon_color=colon)
        if ampm:
            cap_bottom = y + (clock_font.metrics.cap_top + clock_font.metrics.cap_height) * scale
            draw.text(img, x + cw + 3, cap_bottom - small.metrics.cap_height - small.metrics.cap_top,
                      ampm, small, draw.readable(draw.scale(pal.primary, 0.7)))

        # ---- date --------------------------------------------------------
        if ctx.clock_ok:
            draw.text(img, W // 2, 28, date_string(now), head, pal.soft, align="center")
        else:
            msg = "WAITING FOR TIME SYNC" if ctx.large else "waiting for time sync"
            draw.text(img, W // 2, 30, msg, small, pal.muted, align="center")

        # ---- bottom row: weather (left), flights today (right) -----------
        row_y = 47
        draw.dotted_hline(img, 8, W - 9, 42, pal.dim, step=2)
        left_used = False
        if ctx.config.widgets.idle_weather:
            temp, code, is_day = weather_fields(ctx.home_weather())
            if temp is not None:
                draw.icon(img, 6, row_y - 1, draw.weather_icon_name(code, is_day))
                draw.text(img, 18, row_y - 2, f"{temp:.0f}°C", head, pal.secondary)
                left_used = True
        n = flights_today(ctx.stats)
        if n is not None:
            label = f"{n}"
            if left_used:
                x_r = W - 6
                tw = head.width(label)
                draw.text(img, x_r, row_y - 2, label, head, pal.accent, align="right")
                draw.icon(img, x_r - tw - 12, row_y - 1, "plane", tint=draw.scale(pal.accent, 0.8))
                draw.text(img, x_r, row_y + 9, "TODAY", small if ctx.large else fonts.get("4x6"), pal.muted,
                          align="right")
            else:
                msg = f"{n} flight{'s' if n != 1 else ''} today"
                if ctx.large:
                    msg = msg.upper()
                tw = small.width(msg)
                x0 = (W - tw - 12) // 2
                draw.icon(img, x0, row_y, "plane", tint=draw.scale(pal.accent, 0.8))
                draw.text(img, x0 + 12, row_y + 1, msg, small, pal.accent)

        if not ctx.online:
            draw.offline_dot(img, t)
