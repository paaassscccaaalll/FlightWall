"""'Where is it going?': destination city, its local time and current weather.

For arrivals into the home area the origin is used instead ("coming from").
Needs weather (Open-Meteo via flightwall.data.weather) for the local time
(utc_offset_seconds); the screen skips itself until that is available.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

from PIL import Image

from ...models import Airport, Flight
from .. import draw, fonts
from .. import flightinfo as fi
from ..context import weather_fields
from .base import Screen, register
from .idle import clock_strings

W = 128
NEAR_HOME_KM = 80.0


def _km(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(a)))


def pick(ctx) -> tuple[Flight, Airport, bool] | None:
    """(flight, airport, is_origin) for the nearest flight with a far-away end."""
    loc = ctx.config.location
    for f in ctx.flights:
        r = f.route
        if not r:
            continue
        for ap, is_origin in ((r.destination, False), (r.origin, True)):
            if ap is None or ap.lat is None or ap.lon is None:
                continue
            if _km(loc.lat, loc.lon, ap.lat, ap.lon) > NEAR_HOME_KM:
                return f, ap, is_origin
    return None


def _offset(w) -> int | None:
    if w is None:
        return None
    v = w.get("utc_offset_seconds") if isinstance(w, dict) else getattr(w, "utc_offset_seconds", None)
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


@register
class DestinationScreen(Screen):
    id = "destination"
    widget = "destination_weather"
    default_duration = 8.0

    def __init__(self) -> None:
        self._key: str | None = None

    def _data(self, ctx):
        p = pick(ctx)
        if p is None or ctx.weather is None:
            return None
        f, ap, is_origin = p
        w = ctx.weather.get(ap.lat, ap.lon)  # also starts the background fetch
        if w is None:
            return None
        return f, ap, is_origin, w

    def wants_display(self, ctx) -> bool:
        return self._data(ctx) is not None

    def shown_flight(self, ctx):
        p = pick(ctx)
        return p[0] if p else None

    def update(self, ctx, t: float) -> None:
        d = self._data(ctx)
        self._key = d[0].aircraft.hex if d else None

    def content_key(self) -> str | None:
        return f"dest-{self._key}"

    def render(self, img: Image.Image, t: float, ctx) -> None:
        d = self._data(ctx)
        if d is None:
            return
        f, ap, is_origin, w = d
        pal = ctx.palette
        tiny = fonts.get("4x6")
        small = fonts.get("5x7")
        mid = fonts.get("7x13B")
        head = fonts.get("6x10")
        large = ctx.large
        label_f = small if large else tiny   # labels: 5x7 caps when large

        fno = fi.flight_number(f) or fi.identity(f)
        lead = f"{fno} {'FROM' if is_origin else 'TO'}"
        draw.text(img, 2, 2 if not large else 1, lead.upper(), label_f, pal.muted)
        code = fi.airport_code(ap)
        if code:
            draw.text(img, W - 2, 2 if not large else 1, code, label_f, pal.secondary, align="right")
        city = (ap.city or ap.name or code).upper()
        draw.Marquee(mid, W - 4, speed=16, pause=2.0).draw(img, 2, 9, city, pal.secondary, t)

        # local time (big) + weather
        off = _offset(w)
        y = 28
        if off is not None and ctx.clock_ok:
            local = datetime.now(timezone.utc) + timedelta(seconds=off)
            hm, ampm = clock_strings(local, ctx.config.display.clock_24h)
            draw.text(img, 2, y + 13, "LOCAL TIME", label_f, pal.muted)
            draw.big_digits(img, 2, y - 1, hm + (" " + ampm if ampm else ""), head, pal.primary, 1)
            home_off = ctx.now.astimezone().utcoffset() if ctx.now.tzinfo else datetime.now().astimezone().utcoffset()
            if home_off is not None:
                diff_h = (off - home_off.total_seconds()) / 3600.0
                if abs(diff_h) >= 0.5:
                    s = f"{diff_h:+.0f}H" if diff_h == int(diff_h) else f"{diff_h:+.1f}H"
                    draw.text(img, 2 + head.width(hm) + 4, y + 1, s, small,
                              draw.readable(draw.scale(pal.primary, 0.6)))
        temp, wcode, is_day = weather_fields(w)
        if temp is not None:
            tx = W - 2
            label = f"{temp:.0f}°C"
            tw = draw.text(img, tx, y, label, head, pal.secondary, align="right")
            draw.icon(img, tx - tw - 12, y, draw.weather_icon_name(wcode, is_day))
            draw.text(img, W - 2, y + 13, "WEATHER", label_f, pal.muted, align="right")
        if large:
            return   # the airport's full name is the least important line: dropped
        draw.hline(img, 2, W - 3, 50, pal.dim)
        country = (ap.country or "").upper()
        name = ap.name or ""
        draw.Marquee(tiny, W - 4, speed=14, pause=2.0).draw(
            img, 2, 54, (name + (f", {country}" if country else "")).upper(), pal.muted, t)
