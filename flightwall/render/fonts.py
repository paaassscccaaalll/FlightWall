"""Bitmap fonts (hzeller / X11 misc-fixed BDF) for crisp, non-antialiased panel text.

BDF files in assets/fonts are converted once with Pillow's BdfFontFile into
.pil/.pbm files in paths.cache_dir()/fonts and loaded as ImageFont bitmap fonts.
Rendered text is cached as "L" masks, so drawing a string per frame is a single
C-level Image.paste(colour, box, mask).

Pillow keeps glyphs U+0000..U+00FF (Latin-1); anything else is transliterated
(`clean()`), e.g. "Łódź" -> "Lodz", "–" -> "-".
"""

from __future__ import annotations

import hashlib
import logging
import threading
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import BdfFontFile, Image, ImageDraw, ImageFont

from .. import paths

log = logging.getLogger(__name__)

# Logical names -> file stems. Screens use the logical names so fonts can be swapped.
AVAILABLE = [
    "4x6", "5x7", "5x8", "6x9", "6x10", "6x12", "6x13", "6x13B", "7x13", "7x13B",
    "7x14B", "8x13B", "9x15B", "10x20", "tom-thumb",
]

# Characters outside Latin-1 that NFKD does not reduce to something useful.
_TRANSLIT = {
    "→": ">", "←": "<", "–": "-", "—": "-", "−": "-",
    "‘": "'", "’": "'", "‚": ",", "“": '"', "”": '"',
    "„": '"', "…": "...", " ": " ", "•": "·",
    "Ł": "L", "ł": "l", "Đ": "D", "đ": "d", "ı": "i",
    "Œ": "OE", "œ": "oe", "Ő": "Ö", "ő": "ö",
    "Ű": "Ü", "ű": "ü", "Ħ": "H", "ħ": "h",
    "′": "'", "″": '"', "€": "EUR", "™": "TM",
}


@dataclass(slots=True)
class Metrics:
    height: int      # cell height (mask height)
    ascent: int      # baseline offset from the top of the cell
    cap_top: int     # first ink row of capital letters within the cell
    cap_height: int  # ink height of "H"


class Font:
    """A loaded bitmap font with cached text masks."""

    def __init__(self, name: str, pil: ImageFont.ImageFont, ascent: int):
        self.name = name
        self.pil = pil
        h = max(1, pil.getbbox("Hg")[3])
        hb = _ink_bbox(pil, "H", h)
        self.metrics = Metrics(height=h, ascent=ascent, cap_top=hb[1], cap_height=hb[3] - hb[1])
        self._lock = threading.Lock()
        self._masks: dict[str, Image.Image] = {}
        self._clean: dict[str, str] = {}

    # metrics -------------------------------------------------------------
    @property
    def height(self) -> int:
        return self.metrics.height

    def has(self, ch: str) -> bool:
        if ch == " ":
            return True
        if ord(ch) > 0xFF:
            return False
        try:
            return self.pil.getlength(ch) > 0
        except Exception:  # pragma: no cover - defensive
            return False

    def clean(self, text: str) -> str:
        """Return `text` reduced to glyphs this font has (transliterating the rest)."""
        c = self._clean.get(text)
        if c is not None:
            return c
        out = []
        for ch in text:
            if self.has(ch):
                out.append(ch)
                continue
            rep = _TRANSLIT.get(ch)
            if rep is None:
                dec = unicodedata.normalize("NFKD", ch)
                rep = "".join(c2 for c2 in dec if not unicodedata.combining(c2))
            for c2 in rep or "?":
                out.append(c2 if self.has(c2) else "?")
        c = "".join(out)
        if len(self._clean) > 2048:
            self._clean.clear()
        self._clean[text] = c
        return c

    def width(self, text: str) -> int:
        if not text:
            return 0
        return int(self.pil.getlength(self.clean(text)))

    # rendering -----------------------------------------------------------
    def mask(self, text: str) -> Image.Image:
        """'L' mask (255 = ink) of the whole string, cell height tall. Cached."""
        m = self._masks.get(text)
        if m is not None:
            return m
        s = self.clean(text)
        w = max(1, int(self.pil.getlength(s)))
        m = Image.new("L", (w, self.metrics.height), 0)
        if s:
            ImageDraw.Draw(m).text((0, 0), s, font=self.pil, fill=255)
        with self._lock:
            if len(self._masks) > 1024:  # crude bound; strings are tiny
                self._masks.clear()
            self._masks[text] = m
        return m

    def __repr__(self) -> str:
        return f"<Font {self.name} h={self.height}>"


def _ink_bbox(pil: ImageFont.ImageFont, text: str, h: int) -> tuple[int, int, int, int]:
    w = max(1, int(pil.getlength(text)))
    m = Image.new("L", (w, h), 0)
    ImageDraw.Draw(m).text((0, 0), text, font=pil, fill=255)
    return m.getbbox() or (0, 0, w, h)


def _bdf_ascent(path: Path) -> int | None:
    try:
        with path.open("rb") as f:
            for _ in range(60):
                line = f.readline()
                if not line:
                    break
                if line.startswith(b"FONT_ASCENT"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return None


def _load_pil(src: Path) -> ImageFont.ImageFont:
    """Convert BDF -> .pil/.pbm (cached by content hash) and load it."""
    data = src.read_bytes()
    digest = hashlib.sha1(data).hexdigest()[:10]
    try:
        cache = paths.cache_dir() / "fonts"
        cache.mkdir(parents=True, exist_ok=True)
        stem = cache / f"{src.stem}-{digest}"
        pil_file = stem.with_suffix(".pil")
        if pil_file.exists() and stem.with_suffix(".pbm").exists():
            return ImageFont.load(str(pil_file))
    except OSError:
        cache = None
    with src.open("rb") as f:
        ff = BdfFontFile.BdfFontFile(f)
    if cache is not None:
        try:
            ff.save(str(stem))
            return ImageFont.load(str(stem.with_suffix(".pil")))
        except OSError as e:
            log.warning("font cache not writable (%s); converting in memory", e)
    return ff.to_imagefont()


_fonts: dict[str, Font] = {}
_fonts_lock = threading.Lock()


def get(name: str) -> Font:
    """Load (once) and return the named font, e.g. get("6x10")."""
    f = _fonts.get(name)
    if f is not None:
        return f
    with _fonts_lock:
        f = _fonts.get(name)
        if f is None:
            src = paths.FONTS_DIR / f"{name}.bdf"
            if not src.exists():
                raise KeyError(f"font {name!r} not found in {paths.FONTS_DIR}")
            pil = _load_pil(src)
            asc = _bdf_ascent(src) or pil.getbbox("H")[3]
            f = Font(name, pil, asc)
            _fonts[name] = f
    return f


@lru_cache(maxsize=None)
def available() -> tuple[str, ...]:
    return tuple(n for n in AVAILABLE if (paths.FONTS_DIR / f"{n}.bdf").exists())
