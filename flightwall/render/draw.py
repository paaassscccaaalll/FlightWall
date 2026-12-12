"""Drawing helpers for the 128x64 panel: text, marquee, badges, icons, transitions.

Everything draws into a Pillow RGB image with C-level operations (paste with a
cached mask); nothing loops over pixels in Python on the hot path. Masks that are
expensive to build (rotated arrows, icons) are cached.
"""

from __future__ import annotations

import colorsys
import math
import zlib
from functools import lru_cache

from PIL import Image, ImageChops, ImageDraw

from .fonts import Font

Color = tuple[int, int, int]
BLACK: Color = (0, 0, 0)


# ------------------------------------------------------------------- colours

@lru_cache(maxsize=256)
def rgb(hex_or_tuple) -> Color:
    if isinstance(hex_or_tuple, tuple):
        return hex_or_tuple
    s = hex_or_tuple.lstrip("#")
    return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))


def scale(c: Color, f: float) -> Color:
    return (max(0, min(255, int(c[0] * f))), max(0, min(255, int(c[1] * f))), max(0, min(255, int(c[2] * f))))


def mix(a: Color, b: Color, f: float) -> Color:
    """f=0 -> a, f=1 -> b."""
    return (int(a[0] + (b[0] - a[0]) * f), int(a[1] + (b[1] - a[1]) * f), int(a[2] + (b[2] - a[2]) * f))


TEXT_MIN_LUM = 144   # ~#909090: dimmer text is hard to read on the LED panel at 50 % brightness


def luminance(c: Color) -> float:
    return 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]


def readable(c: Color, min_lum: float = TEXT_MIN_LUM) -> Color:
    """Brighten a text colour (keeping its hue) until it reaches min_lum; dark blues
    that cannot get there by scaling are mixed towards white."""
    lum = luminance(c)
    if lum >= min_lum:
        return c
    mx = max(c)
    if mx <= 0:
        return (int(min_lum),) * 3
    k = min(min_lum / max(lum, 1e-6), 255.0 / mx)
    out = scale(c, k)
    lum2 = luminance(out)
    if lum2 + 0.5 < min_lum:
        f = (min_lum - lum2) / max(1e-6, 255.0 - lum2)
        out = mix(out, (255, 255, 255), f)
    return out


def hsv(h: float, s: float, v: float) -> Color:
    r, g, b = colorsys.hsv_to_rgb((h % 360) / 360.0, s, v)
    return (int(r * 255), int(g * 255), int(b * 255))


# ---------------------------------------------------------------------- text

def text(img: Image.Image, x: int, y: int, s: str, font: Font, color: Color,
         align: str = "left") -> int:
    """Draw `s` with its cell top at y. align: left (x = left edge), center, right
    (x = right edge, exclusive). Returns the rendered width."""
    if not s:
        return 0
    m = font.mask(s)
    w = m.width
    if align == "center":
        x = x - w // 2
    elif align == "right":
        x = x - w
    img.paste(color, (int(x), int(y)), m)
    return w


def text_clipped(img: Image.Image, x: int, y: int, w: int, s: str, font: Font, color: Color,
                 offset: int = 0) -> None:
    """Draw the window [offset, offset+w) of the string's mask at (x, y)."""
    if not s or w <= 0:
        return
    m = font.mask(s)
    off = max(0, int(offset))
    if off == 0 and m.width <= w:
        img.paste(color, (x, y), m)
        return
    part = m.crop((off, 0, min(m.width, off + w), m.height))
    if part.width > 0:
        img.paste(color, (x, y), part)


def fit(s: str, font: Font, w: int, ellipsis: str = ".") -> str:
    """Truncate `s` so it fits in w pixels (with a trailing ellipsis char)."""
    if font.width(s) <= w:
        return s
    while s and font.width(s + ellipsis) > w:
        s = s[:-1]
    return s.rstrip() + ellipsis if s else ""


def first_fitting(candidates, font: Font, w: int) -> str:
    """First non-empty candidate that fits in w px; else the last one, truncated."""
    last = ""
    for c in candidates:
        if not c:
            continue
        last = c
        if font.width(c) <= w:
            return c
    return fit(last, font, w) if last else ""


@lru_cache(maxsize=256)
def _glyph_ink(font_name: str, ch: str, scale: int) -> Image.Image:
    from . import fonts as _fonts
    f = _fonts.get(font_name)
    m = f.mask(ch)
    if scale > 1:
        m = m.resize((m.width * scale, m.height * scale), Image.NEAREST)
    return m


def big_digits(img: Image.Image, x: int, y: int, s: str, font: Font, color: Color,
               scale: int = 2, colon_color: Color | None = None, align: str = "left",
               measure_only: bool = False) -> int:
    """Clock-style text: glyphs of `font` scaled by `scale`, digits monospaced,
    ':' drawn as two square dots. y = top of the (scaled) cell. Returns width."""
    m = font.metrics
    cw = _glyph_ink(font.name, "0", scale).width
    dot = max(2, scale + (1 if scale > 1 else 0))
    colon_w = dot + 2 * scale
    widths = [colon_w if ch == ":" else cw for ch in s]
    total = sum(widths)
    if measure_only:
        return total
    if align == "center":
        x -= total // 2
    elif align == "right":
        x -= total
    cap_top = y + m.cap_top * scale
    cap_h = m.cap_height * scale
    for ch, w in zip(s, widths):
        if ch == ":":
            cx = x + (w - dot) // 2
            c = colon_color or color
            y1 = cap_top + cap_h // 3 - dot // 2
            y2 = cap_top + (2 * cap_h) // 3 - dot // 2 + 1
            img.paste(c, (cx, y1, cx + dot, y1 + dot))
            img.paste(c, (cx, y2, cx + dot, y2 + dot))
        elif ch != " ":
            img.paste(color, (x, y), _glyph_ink(font.name, ch, scale))
        x += w
    return total


# ------------------------------------------------------------------- marquee

def marquee_offset(content_w: int, box_w: int, elapsed: float,
                   speed: float = 18.0, pause: float = 2.0) -> int:
    """Horizontal scroll offset (px) for a text `content_w` wide in a `box_w` box.

    Pure function of elapsed time: pause at the start, scroll at `speed` px/s
    until the end is visible, pause, jump back. Integer pixels only (crisp).
    """
    over = content_w - box_w
    if over <= 0 or elapsed <= 0:
        return 0
    scroll_t = over / speed
    period = pause + scroll_t + pause
    p = elapsed % period
    if p < pause:
        return 0
    p -= pause
    if p < scroll_t:
        return int(p * speed)
    return over


class Marquee:
    """Text in a fixed box that scrolls if it does not fit (convenience wrapper)."""

    def __init__(self, font: Font, box_w: int, speed: float = 18.0, pause: float = 2.0):
        self.font, self.box_w, self.speed, self.pause = font, box_w, speed, pause

    def draw(self, img: Image.Image, x: int, y: int, s: str, color: Color, elapsed: float,
             align: str = "left") -> None:
        if not s:
            return
        w = self.font.width(s)
        if w <= self.box_w:
            if align == "center":
                x += (self.box_w - w) // 2
            elif align == "right":
                x += self.box_w - w
            text(img, x, y, s, self.font, color)
            return
        off = marquee_offset(w, self.box_w, elapsed, self.speed, self.pause)
        text_clipped(img, x, y, self.box_w, s, self.font, color, off)


# -------------------------------------------------------------------- badges

# Hue (degrees) for well-known airlines so the badge feels "right"; others hash.
# Keys: ICAO and IATA codes. Only hues, never logos (no licensing concerns).
_BRAND_HUES = {
    "SWR": 0, "LX": 0, "EDW": 0, "WK": 0, "DLH": 45, "LH": 45, "EWG": 330, "EW": 330,
    "BAW": 225, "BA": 225, "AFR": 220, "AF": 220, "KLM": 200, "KL": 200, "EZY": 25, "U2": 25,
    "EJU": 25, "EZS": 25, "DS": 25, "RYR": 220, "FR": 220, "UAE": 0, "EK": 0, "AUA": 0,
    "OS": 0, "THY": 0, "TK": 0, "QTR": 330, "QR": 330, "UAL": 215, "UA": 215, "DAL": 210,
    "DL": 210, "AAL": 205, "AA": 205, "SAS": 220, "SK": 220, "IBE": 5, "IB": 5,
    "VLG": 50, "VY": 50, "WZZ": 310, "W6": 310, "TAP": 140, "TP": 140, "ITY": 210, "AZ": 210,
    "FIN": 215, "AY": 215, "LOT": 215, "LO": 215, "BEL": 215, "SN": 215, "ETD": 35, "EY": 35,
    "SIA": 40, "SQ": 40, "CPA": 170, "CX": 170, "ACA": 0, "AC": 0, "CFG": 45, "DE": 45,
    "TUI": 205, "X3": 205, "HV": 140, "TRA": 140, "PGT": 0, "PC": 0, "CLH": 45,
    "BCS": 55, "QY": 55, "FDX": 270, "UPS": 35, "GEC": 45, "REGA": 0, "SHT": 225,
}


# A few two-tone brand looks (bg, fg); still dark backgrounds.
_NAVY_YELLOW = ((12, 30, 100), (255, 196, 0))
_BRAND_PAIRS: dict[str, tuple[Color, Color]] = {
    "DLH": _NAVY_YELLOW, "LH": _NAVY_YELLOW, "RYR": _NAVY_YELLOW, "FR": _NAVY_YELLOW,
    "CFG": _NAVY_YELLOW, "DE": _NAVY_YELLOW, "EZY": ((150, 50, 0), (255, 222, 200)),
    "U2": ((150, 50, 0), (255, 222, 200)), "EJU": ((150, 50, 0), (255, 222, 200)),
    "EZS": ((150, 50, 0), (255, 222, 200)), "DS": ((150, 50, 0), (255, 222, 200)),
    "WZZ": ((90, 0, 70), (255, 170, 230)), "W6": ((90, 0, 70), (255, 170, 230)),
}


@lru_cache(maxsize=512)
def airline_colors(code: str) -> tuple[Color, Color]:
    """(background, foreground) for a code badge: dark saturated bg, light tinted fg.

    Deterministic for a code; no large bright fills (power budget)."""
    key = (code or "?").upper()
    if key in _BRAND_PAIRS:
        return _BRAND_PAIRS[key]
    hue = _BRAND_HUES.get(key)
    if hue is None:
        hue = zlib.crc32(key.encode()) % 360
    bg = hsv(hue, 0.9, 0.42)
    fg = hsv(hue, 0.28, 1.0)
    return bg, fg


def rounded_box(img: Image.Image, x: int, y: int, w: int, h: int, color: Color) -> None:
    """Filled rectangle with the 4 corner pixels cut (pixel-art rounded corners)."""
    if w <= 0 or h <= 0:
        return
    img.paste(color, (x + 1, y, x + w - 1, y + h))
    img.paste(color, (x, y + 1, x + w, y + h - 1))


def badge(img: Image.Image, x: int, y: int, code: str, font: Font,
          w: int | None = None, h: int | None = None, colors: tuple[Color, Color] | None = None) -> int:
    """Coloured airline-code badge with the code centred. Returns the width."""
    code = (code or "?").upper()
    bg, fg = colors or airline_colors(code)
    tw = font.width(code)
    m = font.metrics
    w = w or tw + 4
    h = h or m.cap_height + 4
    rounded_box(img, x, y, w, h, bg)
    tx = x + (w - tw + 1) // 2
    ty = y + (h - m.cap_height + 1) // 2 - m.cap_top
    text(img, tx, ty, code, font, fg)
    return w


# --------------------------------------------------------------------- icons

def _threshold(im: Image.Image, level: int = 110) -> Image.Image:
    return im.point(lambda v: 255 if v >= level else 0)


_PLANE_HALF = [  # right half of a plane silhouette pointing up, coords in [-1, 1]
    (0.0, -1.0), (0.17, -0.78), (0.17, -0.28), (1.0, 0.2), (1.0, 0.42), (0.17, 0.16),
    (0.15, 0.62), (0.5, 0.84), (0.5, 1.0), (0.0, 0.9),
]
_PLANE = _PLANE_HALF + [(-x, y) for x, y in reversed(_PLANE_HALF[1:-1])]
_ARROW = [(0.0, -1.0), (0.8, 0.85), (0.0, 0.4), (-0.8, 0.85)]


def _plane_ne(n: int) -> Image.Image:
    """Hand-built 45-degree plane (nose top-right) from clean 1-px strokes.

    Swept wings at 45 degrees become exactly horizontal/vertical strokes, which
    stay crisp; supersampled rotation reads as an asterisk at this size."""
    c = n - 1          # symmetry axis: x + y = c (the fuselage)
    m = n // 2
    pts: set[tuple[int, int]] = set()
    for x in range(2, n - 1):          # fuselage, 2 px thick
        pts.add((x, c - x))
    for x in range(3, n - 2):
        pts.add((x, c + 1 - x))
    for x in range(1 if n > 11 else 0, m + 1):   # left wing (swept back -> horizontal)
        pts.add((x, m))
    for x in range(m - 2, m + 1):                # thicker wing root
        pts.add((x, m + 1))
    for x in range(0, 3):                        # left tailplane
        pts.add((x, c - 2))
    pts |= {(c - y, c - x) for (x, y) in pts}   # mirror: right wing + tailplane (vertical)
    im = Image.new("L", (n, n), 0)
    px = im.load()
    for x, y in pts:   # built once per size (cached by the caller)
        if 0 <= x < n and 0 <= y < n:
            px[x, y] = 255
    return im


@lru_cache(maxsize=64)
def _base_mask(shape: str, size: int, deg: int) -> Image.Image:
    if shape == "plane" and deg == 45 and size >= 9:
        return _plane_ne(size)
    pts = _PLANE if shape == "plane" else _ARROW
    ss = 16
    big = size * ss
    c = big / 2.0
    r = big / 2.0 - ss * 0.1
    a = math.radians(deg)
    ca, sa = math.cos(a), math.sin(a)
    poly = [(c + r * (px * ca - py * sa), c + r * (px * sa + py * ca)) for px, py in pts]
    im = Image.new("L", (big, big), 0)
    ImageDraw.Draw(im).polygon(poly, fill=255)
    m = _threshold(im.resize((size, size), Image.BOX), 100)
    if deg == 0:  # force exact left/right symmetry
        half = m.crop((0, 0, (size + 1) // 2, size))
        m.paste(half.transpose(Image.FLIP_LEFT_RIGHT), (size // 2, 0))
    return m


_ROT_CW = {0: None, 1: Image.ROTATE_270, 2: Image.ROTATE_180, 3: Image.ROTATE_90}


@lru_cache(maxsize=64)
def _shape_mask(shape: str, size: int, octant: int) -> Image.Image:
    """Mask for one of 8 directions. Only 0 and 45 degrees are rasterised; the
    others are exact 90-degree rotations, so the icon looks identical every way."""
    base = _base_mask(shape, size, 45 if octant % 2 else 0)
    op = _ROT_CW[octant // 2]
    return base if op is None else base.transpose(op)


def heading_icon(img: Image.Image, x: int, y: int, deg: float | None, color: Color,
                 size: int = 13, shape: str = "plane") -> None:
    """Aircraft track icon in a size x size box at (x, y); 0 deg = up (north),
    snapped to 8 directions (crisper than arbitrary rotation at this size)."""
    if deg is None:
        return
    octant = int(round((deg % 360) / 45.0)) % 8
    img.paste(color, (x, y), _shape_mask(shape, size, octant))


@lru_cache(maxsize=16)
def _ring_mask(size: int) -> Image.Image:
    ss = 8
    big = size * ss
    im = Image.new("L", (big, big), 0)
    d = ImageDraw.Draw(im)
    d.ellipse((ss * 0.5, ss * 0.5, big - ss * 0.5, big - ss * 0.5), outline=255, width=int(ss * 0.9))
    return _threshold(im.resize((size, size), Image.BOX), 100)


def compass_ring(img: Image.Image, x: int, y: int, size: int, color: Color, north: Color | None = None) -> None:
    """Thin circle with a north tick, to frame the heading icon."""
    img.paste(color, (x, y), _ring_mask(size))
    if north:
        cx = x + size // 2
        img.paste(north, (cx, y, cx + 1, y + 2))


# 1-bit pixel-art icons; characters map to palette entries, '.' = transparent.
_ICONS: dict[str, list[str]] = {
    "sun": [
        "....y....",
        ".y.....y.",
        "...yyy...",
        "..yyyyy..",
        "y.yyyyy.y",
        "..yyyyy..",
        "...yyy...",
        ".y.....y.",
        "....y....",
    ],
    "moon": [
        "...yyy...",
        "..yy.....",
        ".yy......",
        ".yy......",
        ".yy......",
        ".yy......",
        "..yy...y.",
        "...yyyy..",
        ".........",
    ],
    "partly": [
        "..y......",
        "y.yyy....",
        "..yyyy...",
        ".yyy.www.",
        "..y.wwwww",
        "...wwwwww",
        "..wwwwwww",
        "..wwwwww.",
        ".........",
    ],
    "cloud": [
        ".........",
        ".........",
        "...www...",
        "..wwwww..",
        ".wwwwwww.",
        "wwwwwwwww",
        "wwwwwwwww",
        ".wwwwwww.",
        ".........",
    ],
    "fog": [
        ".........",
        "wwwwwww..",
        ".........",
        "..wwwwwww",
        ".........",
        "wwwwwww..",
        ".........",
        "..wwwwwww",
        ".........",
    ],
    "rain": [
        "...www...",
        "..wwwww..",
        ".wwwwwww.",
        "wwwwwwwww",
        ".wwwwwww.",
        ".........",
        ".b..b..b.",
        "b..b..b..",
        ".........",
    ],
    "snow": [
        "...www...",
        "..wwwww..",
        ".wwwwwww.",
        "wwwwwwwww",
        ".wwwwwww.",
        ".........",
        ".w...w...",
        "...w...w.",
        ".w...w...",
    ],
    "thunder": [
        "...www...",
        "..wwwww..",
        ".wwwwwww.",
        "wwwwwwwww",
        ".wwwyww..",
        "....y....",
        "...yy....",
        "....y....",
        "...y.....",
    ],
    "plane": [
        "....w....",
        "....w....",
        "...www...",
        ".wwwwwww.",
        "ww.www.ww",
        "....w....",
        "...www...",
        "..w.w.w..",
        ".........",
    ],
}
_PALETTE: dict[str, Color] = {"y": (255, 190, 0), "w": (150, 160, 175), "b": (40, 120, 255)}


@lru_cache(maxsize=64)
def _icon_layers(name: str) -> tuple[tuple[Color, Image.Image], ...]:
    rows = _ICONS[name]
    h, w = len(rows), len(rows[0])
    layers = []
    for key, col in _PALETTE.items():
        m = Image.new("L", (w, h), 0)
        px = m.load()
        any_px = False
        for yy, row in enumerate(rows):
            for xx, ch in enumerate(row):
                if ch == key:
                    px[xx, yy] = 255
                    any_px = True
        if any_px:
            layers.append((col, m))
    return tuple(layers)


def icon(img: Image.Image, x: int, y: int, name: str, tint: Color | None = None, dim: float = 1.0) -> None:
    """Draw a 9x9 pixel-art icon (sun, moon, partly, cloud, fog, rain, snow, thunder, plane)."""
    if name not in _ICONS:
        return
    for col, m in _icon_layers(name):
        c = tint if (tint is not None and col == _PALETTE["w"]) else col
        img.paste(scale(c, dim) if dim != 1.0 else c, (x, y), m)


def weather_icon_name(code: int | None, is_day: bool = True) -> str:
    """WMO weather code (Open-Meteo) -> icon name."""
    if code is None:
        return "cloud"
    if code == 0:
        return "sun" if is_day else "moon"
    if code in (1, 2):
        return "partly" if is_day else "moon"
    if code == 3:
        return "cloud"
    if code in (45, 48):
        return "fog"
    if code in (71, 73, 75, 77, 85, 86):
        return "snow"
    if code in (95, 96, 99):
        return "thunder"
    if 51 <= code <= 67 or 80 <= code <= 82:
        return "rain"
    return "cloud"


# ------------------------------------------------------------ small elements

def hline(img: Image.Image, x0: int, x1: int, y: int, color: Color) -> None:
    img.paste(color, (x0, y, x1 + 1, y + 1))


def vline(img: Image.Image, x: int, y0: int, y1: int, color: Color) -> None:
    img.paste(color, (x, y0, x + 1, y1 + 1))


def dotted_hline(img: Image.Image, x0: int, x1: int, y: int, color: Color, step: int = 2) -> None:
    for x in range(x0, x1 + 1, step):  # at most ~64 tiny pastes, only on static layouts
        img.paste(color, (x, y, x + 1, y + 1))


def route_arrow(img: Image.Image, x: int, y: int, w: int, color: Color) -> None:
    """Thin arrow '-->' w px wide, 5 px tall, vertical centre at y+2."""
    hline(img, x, x + w - 2, y + 2, color)
    img.paste(color, (x + w - 3, y + 1, x + w - 1, y + 4))
    img.paste(color, (x + w - 1, y + 2, x + w, y + 3))
    img.paste(color, (x + w - 4, y, x + w - 3, y + 5))


def offline_dot(img: Image.Image, t: float, x: int | None = None, y: int | None = None) -> None:
    """Subtle 2x2 dim-red dot (bottom-right by default), slowly breathing."""
    x = img.width - 3 if x is None else x
    y = img.height - 3 if y is None else y
    f = 0.55 + 0.45 * (0.5 + 0.5 * math.sin(t * 2.0))
    img.paste((int(150 * f), 0, 0), (x, y, x + 2, y + 2))


def progress_dots(img: Image.Image, cx: int, y: int, n: int, active: int,
                  on: Color, off: Color, gap: int = 3) -> None:
    """Row of n 1-px dots centred on cx (max 12), the active one lit."""
    n = min(n, 12)
    if n <= 1:
        return
    x0 = cx - ((n - 1) * gap) // 2
    for i in range(n):
        c = on if i == active else off
        img.paste(c, (x0 + i * gap, y, x0 + i * gap + 1, y + 1))


# --------------------------------------------------------------- transitions

def ease(p: float) -> float:
    p = max(0.0, min(1.0, p))
    return p * p * (3 - 2 * p)


def transition(old: Image.Image, new: Image.Image, p: float, kind: str = "slide_left") -> Image.Image:
    """Composite two frames, p in [0, 1]. Kinds: slide_left, slide_up, fade, fade_black."""
    p = ease(p)
    w, h = new.size
    if kind == "fade":
        return Image.blend(old, new, p)
    if kind == "fade_black":
        if p < 0.5:
            return Image.blend(old, Image.new("RGB", old.size), p * 2)
        return Image.blend(Image.new("RGB", new.size), new, (p - 0.5) * 2)
    out = Image.new("RGB", (w, h))
    if kind == "slide_up":
        dy = int(round(p * h))
        out.paste(old, (0, -dy))
        out.paste(new, (0, h - dy))
    else:
        dx = int(round(p * w))
        out.paste(old, (-dx, 0))
        out.paste(new, (w - dx, 0))
    return out


def apply_dim(img: Image.Image, factor: float) -> Image.Image:
    """Multiply all channels by factor (used for the emulator brightness preview)."""
    if factor >= 0.999:
        return img
    lut = [int(i * factor) for i in range(256)] * 3
    return img.point(lut)


def darken_region(img: Image.Image, box: tuple[int, int, int, int], factor: float) -> None:
    region = img.crop(box)
    img.paste(apply_dim(region, factor), box[:2])


def screen_add(a: Image.Image, b: Image.Image) -> Image.Image:
    return ImageChops.add(a, b)


# --------------------------------------------------------------------- logos

class Logo:
    """A logo ready to paste: RGB pixels plus a hard 1-bit-style 'L' mask."""
    __slots__ = ("rgb", "mask", "size")

    def __init__(self, rgb: Image.Image, mask: Image.Image):
        self.rgb, self.mask, self.size = rgb, mask, rgb.size

    @property
    def width(self) -> int:
        return self.size[0]

    @property
    def height(self) -> int:
        return self.size[1]


def prepare_logo(im, size: int = 16) -> Logo | None:
    """Any PIL image (RGBA/RGB/P/LA/L/..., any size) -> Logo fitting size x size, or None.
    Never modifies `im` (it is shared with the data layer). Aspect ratio is kept and
    the result centred on a transparent square; alpha is hard-cut at 50 %."""
    if isinstance(im, Logo):
        return im if im.size == (size, size) else None
    if im is None or not hasattr(im, "convert"):
        return None
    try:
        src = im.convert("RGBA")          # always a new image: P/LA/RGB transparency handled
        w, h = src.size
        if w < 1 or h < 1:
            return None
        if (w, h) != (size, size):
            k = min(size / w, size / h)
            nw, nh = max(1, round(w * k)), max(1, round(h * k))
            src = src.resize((nw, nh), Image.NEAREST if k >= 1 else Image.BOX)
            sq = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            sq.paste(src, ((size - nw) // 2, (size - nh) // 2))
            src = sq
        mask = src.getchannel("A").point(lambda v: 255 if v >= 128 else 0)
        if mask.getbbox() is None:
            return None
        rgb = Image.new("RGB", (size, size))
        rgb.paste(src.convert("RGB"), (0, 0), mask)
        return Logo(rgb, mask)
    except Exception:
        return None


def logo(img: Image.Image, x: int, y: int, lg) -> int:
    """Paste a Logo (or a raw image, prepared on the fly). Returns its width, 0 if nothing drawn."""
    if lg is not None and not isinstance(lg, Logo):
        lg = prepare_logo(lg)
    if lg is None:
        return 0
    img.paste(lg.rgb, (x, y), lg.mask)
    return lg.width
