"""'Cheapest seat on this route': price of a recently seen one-way fare for the
route of a flight in range, or a QR code to a flight search if no price is known.

Data comes from the context (ctx.fares, filled off the frame loop from
tracker.fare_for()/fare_search_url()). Prices are the cheapest tickets found in
searches during the last ~48 h, not live quotes; the screen says so.

    +--------------------------------------------------------------+
    | CHEAPEST SEAT                              ROUTE OF LX318   |
    | ZRH --> LHR                                                  |
    |              CHF  73                                         |
    |        BA 717 · 14 JAN · NONSTOP                             |
    | seen in recent searches                                      |
    +--------------------------------------------------------------+
"""

from __future__ import annotations

from datetime import date

from PIL import Image

from ...models import Flight
from .. import draw, fonts
from .. import flightinfo as fi
from .base import Screen, register
from .boot_info import QR_LIGHT, qr_mask

W, H = 128, 64
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]


def pick(ctx) -> tuple[Flight, object, str | None] | None:
    """Nearest routed flight with a fare; else the nearest one with a search URL."""
    fares = ctx.fares or {}
    with_url = None
    for f in ctx.flights:  # sorted by distance
        entry = fares.get(f.aircraft.hex)
        if not entry:
            continue
        fare, url = entry
        if fare is not None and _price(fare) is not None and not _departed(fare, ctx):
            return f, fare, url
        if url and with_url is None:
            with_url = (f, None, url)
    return with_url


def _price(fare) -> int | None:
    try:
        p = float(fare.price)
    except (TypeError, ValueError, AttributeError):
        return None
    if p != p or p < 0 or p > 999_999:
        return None
    return int(round(p))


def departure_day(fare) -> date | None:
    """Departure date from the ISO departure_at string; None if missing or malformed."""
    d = getattr(fare, "departure_at", None)
    if not isinstance(d, str) or len(d) < 10:
        return None
    try:
        return date.fromisoformat(d[:10])
    except (TypeError, ValueError):
        return None


def _departed(fare, ctx) -> bool:
    """A fare whose flight already left is useless: show the search QR instead.
    Only judged with a trusted clock (no NTP yet -> keep it)."""
    day = departure_day(fare)
    if day is None or not getattr(ctx, "clock_ok", True):
        return False
    try:
        return day < ctx.now.date()
    except (AttributeError, TypeError):
        return False


def fare_date(fare) -> str:
    day = departure_day(fare)
    return f"{day.day} {MONTHS[day.month - 1]}" if day else ""


def fare_stops(fare) -> str:
    n = getattr(fare, "transfers", None)
    if n is None:
        return ""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return ""
    return "NONSTOP" if n == 0 else f"{n} STOP" + ("S" if n > 1 else "")


def fare_flight(fare) -> str:
    al = (getattr(fare, "airline", None) or "").strip().upper()
    no = str(getattr(fare, "flight_number", None) or "").strip().upper()
    if al and no:
        return f"{al} {no}"
    return al


def detail_line(fare, fonts_: list, width: int) -> tuple[str, object]:
    """('BA 717 · 14 JAN · NONSTOP', font): the largest font that fits everything.
    The fare's own flight ('BA 717') is always kept - without it the price could be
    mistaken for a seat on the aircraft overhead; stops, then the date, go first."""
    flight = fare_flight(fare)
    extras = [p for p in (fare_date(fare), fare_stops(fare)) if p]
    while True:
        parts = ([flight] if flight else []) + extras
        if not parts:
            return "", fonts_[-1]
        s = " \u00b7 ".join(parts)
        for font in fonts_:
            if font.width(s) <= width:
                return s, font
        if not extras:
            return draw.fit(s, fonts_[-1], width), fonts_[-1]
        extras.pop()


def _route(img: Image.Image, x: int, y: int, o: str, d: str, font, col, arrow_col) -> int:
    w1 = draw.text(img, x, y, o, font, col)
    m = font.metrics
    ax = x + w1 + 3
    aw = 11 if font.metrics.height < 15 else 13
    draw.route_arrow(img, ax, y + m.cap_top + m.cap_height // 2 - 2, aw, arrow_col)
    w2 = draw.text(img, ax + aw + 3, y, d, font, col)
    return ax + aw + 3 + w2 - x


@register
class FaresScreen(Screen):
    id = "fares"
    widget = "fare_finder"
    default_duration = 10.0

    def shown_flight(self, ctx):
        p = pick(ctx)
        return p[0] if p else None

    def __init__(self) -> None:
        self._key: str | None = None

    def wants_display(self, ctx) -> bool:
        return pick(ctx) is not None

    def update(self, ctx, t: float) -> None:
        p = pick(ctx)
        self._key = p[0].aircraft.hex if p else None

    def content_key(self) -> str | None:
        return f"fares-{self._key}"

    def render(self, img: Image.Image, t: float, ctx) -> None:
        p = pick(ctx)
        if p is None:
            return
        f, fare, url = p
        r = f.route
        o = fi.airport_code(r.origin if r else None) or "???"
        d = fi.airport_code(r.destination if r else None) or "???"
        if fare is not None:
            self._render_price(img, t, ctx, f, fare, o, d)
        else:
            self._render_qr(img, t, ctx, f, url, o, d)

    # ------------------------------------------------------------------ price
    def _render_price(self, img, t, ctx, f, fare, o, d) -> None:
        pal = ctx.palette
        tiny = fonts.get("4x6")
        small = fonts.get("5x7")
        head = fonts.get("6x10")
        big = fonts.get("9x15B")
        digits = fonts.get("7x13B")

        fno = fi.flight_number(f)
        if ctx.large:
            # one 5x7 caps line; "on route" keeps it from reading as a seat on this aircraft
            label = "CHEAPEST SEAT ON ROUTE"
            if fno and small.width(f"CHEAPEST ON {fno.replace(' ', '')} ROUTE") <= W - 2:
                label = f"CHEAPEST ON {fno.replace(' ', '')} ROUTE"
            draw.text(img, W // 2, 1, label, small, pal.muted, align="center")
        else:
            draw.text(img, 2, 2, "CHEAPEST SEAT", tiny, pal.muted)
        if fno and not ctx.large:
            # the price is for the route, not for the aircraft overhead: say so
            label = f"ROUTE OF {fno.replace(' ', '')}"
            if tiny.width(label) <= W - 2 - tiny.width("CHEAPEST SEAT") - 6 - 2:
                draw.text(img, W - 2, 2, label, tiny, draw.readable(draw.scale(pal.primary, 0.6)), align="right")

        # route, centred
        route_w = big.width(o) + 3 + 13 + 3 + big.width(d)
        _route(img, (W - route_w) // 2, 9, o, d, big, pal.secondary, draw.scale(pal.secondary, 0.55))

        # price: currency small + amount as big clock-style digits (falls back to 9x15B)
        price = _price(fare)
        amount = str(price)
        cur = (getattr(fare, "currency", "") or "").strip().upper()[:4]
        cur_w = head.width(cur) + 4 if cur else 0
        y_top = 24 - digits.metrics.cap_top * 2   # digit ink rows 24..41
        scale = 2
        aw = draw.big_digits(img, 0, 0, amount, digits, pal.accent, scale, measure_only=True)
        if cur_w + aw > W - 4:
            scale = 1
            aw = big.width(amount)
        # the fare airline's logo left of the price, if the row still has room
        lg = ctx.airline_logo(getattr(fare, "airline", None)) if hasattr(ctx, "airline_logo") else None
        lg_w = lg.width + 4 if lg is not None else 0
        if lg_w and lg_w + cur_w + aw > W - 4:
            lg, lg_w = None, 0
        x = (W - lg_w - cur_w - aw) // 2 + lg_w
        if lg is not None:
            mid_y = 33 if scale == 2 else 31          # centre of the digit ink rows
            draw.logo(img, x - lg_w, mid_y - lg.height // 2, lg)
        if scale == 2:
            cap_bottom = y_top + (digits.metrics.cap_top + digits.metrics.cap_height) * 2
            draw.big_digits(img, x + cur_w, y_top, amount, digits, pal.accent, 2)
        else:
            by = 26 - big.metrics.cap_top
            draw.text(img, x + cur_w, by, amount, big, pal.accent)
            cap_bottom = by + big.metrics.cap_top + big.metrics.cap_height
        if cur:
            draw.text(img, x, cap_bottom - head.metrics.cap_top - head.metrics.cap_height, cur, head,
                      draw.scale(pal.accent, 0.7))

        line, lf = detail_line(fare, [small] if ctx.large else [small, tiny], W - 4)
        if line:
            draw.text(img, W // 2, 46 if lf is small else 47, line, lf, pal.soft, align="center")
        # honest: cheapest ticket found in searches of the last ~48 h, not a live quote
        if ctx.large:
            draw.text(img, W // 2, H - small.height, "ONE-WAY \u00b7 RECENT SEARCHES", small, pal.muted,
                      align="center")
        else:
            draw.text(img, W // 2, 57, "ONE-WAY \u00b7 RECENT SEARCHES", tiny, pal.muted, align="center")

    # ------------------------------------------------------------------ QR
    def _render_qr(self, img, t, ctx, f, url, o, d) -> None:
        pal = ctx.palette
        tiny = fonts.get("4x6")
        small = fonts.get("5x7")
        mid = fonts.get("7x13B")
        qr = qr_mask(url, min_scale=2) if url else None   # never 1 px/module: unreadable
        if qr is not None:
            qx = W - qr.width
            img.paste(QR_LIGHT, (qx, (H - qr.height) // 2), qr)
            tw = qx - 3
        else:
            tw = W - 4
        x = 1 if qr is not None else 2
        large = ctx.large
        if large:
            draw.text(img, x, 1, "FARES", small, pal.muted)
        else:
            draw.text(img, x, 2, "CHEAPEST SEAT", tiny, pal.muted)
        route_w = mid.width(o) + 3 + 11 + 3 + mid.width(d)
        if route_w <= tw:
            _route(img, x, 10, o, d, mid, pal.secondary, draw.scale(pal.secondary, 0.55))
        else:
            draw.text(img, x, 10, draw.fit(f"{o}>{d}", mid, tw), mid, pal.secondary)
        r = f.route
        oc = fi.airport_city(r.origin if r else None)
        dc = fi.airport_city(r.destination if r else None)
        cities = f"{oc} - {dc}" if (oc and dc) else (oc or dc)
        if cities:
            city_col = draw.readable(draw.scale(pal.secondary, 0.62))
            if large:
                draw.Marquee(small, tw, speed=14, pause=2.0).draw(img, x, 25, cities.upper(), city_col, t)
            else:
                draw.Marquee(tiny, tw, speed=14, pause=2.0).draw(img, x, 25, cities, city_col, t)
        if qr is not None:
            if large:
                draw.text(img, x, 36, "SCAN FOR", small, pal.soft)
                draw.text(img, x, 45, "PRICES", small, pal.soft)
                draw.text(img, x, 54, "BY PHONE", small, pal.muted)
            else:
                draw.text(img, x, 37, "Scan for", small, pal.soft)
                draw.text(img, x, 46, "fares", small, pal.soft)
                draw.text(img, x, H - 7, "with phone", tiny, pal.muted)
        else:
            draw.text(img, x, 40, "NO PRICE KNOWN YET" if large else "No price known yet", small, pal.soft)
