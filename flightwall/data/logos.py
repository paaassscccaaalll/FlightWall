"""Airline logos for the LED panel, fetched at runtime and cached on the device.

Source: the Aviasales/Travelpayouts image CDN, square variant
    https://pics.avs.io/al_square/64/64/{IATA}.png
(public, no token; see docs/DATA_SOURCES.md). Logos are airline trademarks:
they are NEVER bundled or committed, only downloaded on the device and kept in
cache_dir()/logos/ (raw PNG per airline, written once; "{IATA}.none" marks a
negative result, retried after 30 days).

logo_for() never blocks and never decodes or processes images: it only reads
the in-RAM result cache and otherwise queues a job for the background worker
(load + process from disk, or a download: at most one request every few
seconds, only for airlines the tracker actually sees in range).

Untrusted input: downloaded/cached files are opened as PNG only, and their
header size/frame count is checked before any pixel data is decoded
(decompression bombs, animated PNGs are rejected and recorded as "no logo").

Processing for a 128x64 LED panel (process_logo):
  1. remove the flat light background connected to the image border
     (flood fill, so white details inside the logo survive), drop
     near-transparent pixels
  2. crop to content, pad to a square
  3. downscale (area average), then threshold alpha at 50 % (no muddy edges)
  4. pixel-art snap: find the logo's few main colours on the full-size image
     and snap every panel pixel to the nearest one (no blended edge shades);
     slight saturation boost
  5. power/brightness cap: no channel above ~80 %, and logos that are mostly
     near-white are dimmed further (a white wordmark stays visible, but grey)
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections import OrderedDict, deque
from pathlib import Path
from typing import Callable

import requests
from PIL import Image, ImageEnhance

from ..config import Config
from .http import ResponseTooLarge
from .http import fetch as http_fetch
from .http import new_session
from .logo_sprites import ALIASES, SPRITES, sprite

log = logging.getLogger(__name__)

URL = "https://pics.avs.io/al_square/64/64/{iata}.png"
NEG_RETRY_S = 30 * 86400
MAX_FILES = 600              # ~1-3 kB each
MAX_PENDING = 50
MAX_LOADS = 64               # queued load/process jobs
MEM_ITEMS = 96               # processed images kept in RAM
RAM_RAW_ITEMS = 64           # raw PNGs kept in RAM when they could not be written
MAX_LEVEL = 0.80             # brightest allowed channel value (fraction of 255)
WHITE_DIM_LEVEL = 0.55       # level for near-white pixels when they dominate the logo
MAX_RAW_BYTES = 256 * 1024
MAX_PIXELS = 512 * 512       # decoded-size limits, checked before decoding
MAX_SIDE = 1024
WARN_EVERY_S = 3600.0

_IATA = re.compile(r"^[A-Z0-9]{2}$")


class _Rejected(Exception):
    """Image refused for safety (too large, animated, not a PNG): a negative result."""


def _check_header(im: Image.Image) -> None:
    w, h = im.size
    if w <= 0 or h <= 0 or w * h > MAX_PIXELS or max(w, h) > MAX_SIDE:
        raise _Rejected(f"image too large ({w}x{h})")
    if getattr(im, "is_animated", False) or getattr(im, "n_frames", 1) > 1:
        raise _Rejected("animated image")


def open_png_safe(src: bytes | Path) -> Image.Image:
    """Decode a PNG from bytes or a file with size/frame checks BEFORE decoding.

    Raises _Rejected for unsafe images, other exceptions for corrupt data.
    Pillow's MAX_IMAGE_PIXELS is process-global, so it is left alone; the
    explicit header check here is much stricter and only affects this module.
    """
    fp = io.BytesIO(src) if isinstance(src, (bytes, bytearray)) else src
    try:
        im = Image.open(fp, formats=["PNG"])
    except Image.DecompressionBombError as e:
        raise _Rejected(str(e)) from None
    with im:
        _check_header(im)
        im.load()
        return im.convert("RGBA")


# ------------------------------------------------------------------ processing

def _remove_border_background(img: Image.Image, tol: int = 40) -> Image.Image:
    """Make the flat background connected to the border transparent (flood fill).

    Only applied when the border is light (typical logo tiles), so a coloured
    full-bleed tile (e.g. orange square with white letter) is kept as a badge.
    """
    w, h = img.size
    px = img.load()
    border = [px[x, y] for x in range(w) for y in (0, h - 1)] + [px[x, y] for y in range(h) for x in (0, w - 1)]
    opaque = [p for p in border if p[3] >= 128]
    if not opaque:
        return img
    # most common opaque border colour = background candidate
    counts: dict[tuple, int] = {}
    for p in opaque:
        counts[p[:3]] = counts.get(p[:3], 0) + 1
    bg = max(counts, key=counts.get)
    if min(bg) < 200:  # not a light background: keep the tile
        return img

    def close(p) -> bool:
        return p[3] < 128 or (abs(p[0] - bg[0]) + abs(p[1] - bg[1]) + abs(p[2] - bg[2])) <= tol

    seen = bytearray(w * h)
    q: deque[tuple[int, int]] = deque()
    for x in range(w):
        q.append((x, 0))
        q.append((x, h - 1))
    for y in range(h):
        q.append((0, y))
        q.append((w - 1, y))
    while q:
        x, y = q.popleft()
        i = y * w + x
        if seen[i]:
            continue
        seen[i] = 1
        p = px[x, y]
        if not close(p):
            continue
        px[x, y] = (0, 0, 0, 0)
        if x > 0:
            q.append((x - 1, y))
        if x < w - 1:
            q.append((x + 1, y))
        if y > 0:
            q.append((x, y - 1))
        if y < h - 1:
            q.append((x, y + 1))
    return img


PALETTE_MAX = 5              # colours kept per logo (pixel-art look)
PALETTE_MIN_SHARE = 0.03     # colours covering less of the logo are dropped
PALETTE_MERGE_DIST = 48      # colours closer than this are merged into the bigger one


def _cdist(a, b) -> int:
    """Cheap perceptual-ish RGB distance (weights roughly match luma)."""
    dr, dg, db = a[0] - b[0], a[1] - b[1], a[2] - b[2]
    return (3 * dr * dr + 4 * dg * dg + 2 * db * db) // 9


def _logo_palette(img: Image.Image) -> list[tuple[int, int, int]]:
    """The logo's main colours, biggest share first (at most PALETTE_MAX).
    Taken from the full-size image, before downscaling blends neighbours."""
    work = img.copy()
    if max(work.size) > 96:
        work.thumbnail((96, 96), Image.NEAREST)   # no blending: only real colours
    ab = work.getchannel("A").tobytes()
    rb = work.convert("RGB").tobytes()
    pix = bytearray()
    for k, a in enumerate(ab):
        if a >= 128:
            pix += rb[3 * k:3 * k + 3]
    n = len(pix) // 3
    if n == 0:
        return []
    strip = Image.frombytes("RGB", (n, 1), bytes(pix))
    q = strip.quantize(colors=12, method=0)  # 0 = median cut (works on old Pillow too)
    pal = q.getpalette() or []
    counts = sorted(q.getcolors(n) or [], reverse=True)
    out: list[list] = []            # [rgb, count]
    for cnt, idx in counts:
        rgb = tuple(pal[3 * idx:3 * idx + 3])
        for o in out:
            if _cdist(o[0], rgb) < PALETTE_MERGE_DIST ** 2:
                o[1] += cnt
                break
        else:
            out.append([rgb, cnt])
    out.sort(key=lambda o: -o[1])
    main = [o[0] for o in out if o[1] / n >= PALETTE_MIN_SHARE] or [out[0][0]]
    # a big anti-aliased edge can outnumber a small detail colour, so blends are
    # checked against every main colour, not just the more frequent ones
    keep = [c for c in main if not _is_blend(c, [o for o in main if o != c])]
    return (keep or main)[:PALETTE_MAX]


def _is_blend(c, palette) -> bool:
    """True if c is just an anti-aliasing mix of two (bigger) palette colours,
    e.g. the pink edge between a red tail and a white cross."""
    for i, a in enumerate(palette):
        for b in palette[i + 1:]:
            d = [b[j] - a[j] for j in range(3)]
            ll = sum(v * v for v in d)
            if ll == 0:
                continue
            t = sum((c[j] - a[j]) * d[j] for j in range(3)) / ll
            if 0.1 <= t <= 0.9:
                mix = tuple(a[j] + t * d[j] for j in range(3))
                if _cdist(c, mix) < 28 ** 2:
                    return True
    return False


def _snap_to_palette(rgb: Image.Image, alpha: Image.Image, palette) -> Image.Image:
    if not palette:
        return rgb
    rb = bytearray(rgb.tobytes())
    ab = alpha.tobytes()
    for k, a in enumerate(ab):
        if not a:
            continue
        p = (rb[3 * k], rb[3 * k + 1], rb[3 * k + 2])
        best = min(palette, key=lambda c: _cdist(c, p))
        rb[3 * k:3 * k + 3] = bytes(best)
    return Image.frombytes("RGB", rgb.size, bytes(rb))


def process_logo(src: Image.Image, size: int = 16, max_level: float = MAX_LEVEL) -> Image.Image | None:
    """Raw logo -> crisp, power-capped RGBA image of size x size; None if empty
    or unsafe (oversized / animated; checked before any further decoding)."""
    try:
        _check_header(src)
    except _Rejected:
        return None
    img = src.convert("RGBA")
    if max(img.size) > 256:
        img.thumbnail((256, 256), Image.LANCZOS)
    img = _remove_border_background(img.copy())
    # drop near-transparent pixels
    a = img.getchannel("A").point(lambda v: 255 if v >= 64 else 0)
    img.putalpha(Image.composite(img.getchannel("A"), Image.new("L", img.size, 0), a))
    bbox = img.getchannel("A").getbbox()
    if not bbox:
        return None
    img = img.crop(bbox)
    side = max(img.size)
    sq = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    sq.paste(img, ((side - img.width) // 2, (side - img.height) // 2))
    small = sq.resize((size, size), Image.BOX)  # area average (RGBA premultiplied)

    # alpha threshold at 50 %: hard pixel edges on the LED panel
    alpha = small.getchannel("A").point(lambda v: 255 if v >= 128 else 0)
    if not alpha.getbbox():
        return None
    # pixel-art look: every pixel snaps to one of the logo's few real colours,
    # so edges stay crisp instead of fading through blended in-between shades
    rgb = _snap_to_palette(small.convert("RGB"), alpha, _logo_palette(sq))
    rgb = ImageEnhance.Color(rgb).enhance(1.25)

    # brightness / power cap
    cap = int(255 * max_level)
    white_cap = int(255 * WHITE_DIM_LEVEL)
    rgbb = rgb.tobytes()           # tobytes/frombytes: works on old and new Pillow
    ab = alpha.tobytes()
    n = size * size
    opaque = [k for k in range(n) if ab[k]]
    near_white = sum(1 for k in opaque if min(rgbb[3 * k:3 * k + 3]) >= 190)
    mostly_white = bool(opaque) and near_white / len(opaque) >= 0.35
    out = bytearray(4 * n)
    for k in opaque:
        r, g, b = rgbb[3 * k], rgbb[3 * k + 1], rgbb[3 * k + 2]
        limit = white_cap if (mostly_white and min(r, g, b) >= 190) else cap
        mx = max(r, g, b)
        if mx > limit:
            f = limit / mx
            r, g, b = int(r * f), int(g * f), int(b * f)
        out[4 * k:4 * k + 4] = bytes((r, g, b, 255))
    return Image.frombytes("RGBA", (size, size), bytes(out))


def placeholder_logo(code: str, size: int = 16) -> Image.Image:
    """Procedural stand-in for the emulator/fixtures: a coloured tail-fin shape
    with a stripe, colour derived from the code. Clearly not a real logo."""
    h = sum((i + 1) * ord(c) for i, c in enumerate(code or "??"))
    palette = [(200, 40, 40), (40, 90, 200), (30, 160, 80), (200, 120, 20), (140, 50, 180), (20, 150, 160)]
    col = palette[h % len(palette)]
    stripe = palette[(h // 7 + 1) % len(palette)]
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    px = img.load()
    for y in range(size):
        # tail fin: a parallelogram leaning right
        x0 = max(0, size - 1 - y - size // 4)
        for x in range(x0, min(size, x0 + size // 2 + y // 3)):
            on_stripe = (x + y) % 6 in (0, 1) and y > size // 4
            px[x, y] = (*(stripe if on_stripe else col), 255)
    return img


# ----------------------------------------------------------------------- cache

class LogoCache:
    """Disk + RAM cache of airline logos with one background worker.

    Worker jobs: "load" (decode + process a cached PNG for one size; no
    network) and "download" (one request, paced by min_gap_s). logo_for()
    only touches dictionaries under the lock.
    """

    def __init__(self, config: Config | None = None, logo_dir: Path | None = None,
                 session: requests.Session | None = None, min_gap_s: float = 4.0,
                 clock: Callable[[], float] = time.time, mono: Callable[[], float] = time.monotonic):
        self.config = config
        self.dir = logo_dir
        self.session = session or new_session()
        self.min_gap_s = min_gap_s
        self.clock = clock
        self.mono = mono
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._mem: OrderedDict[tuple[str, int], Image.Image | None] = OrderedDict()
        self._have: set[str] = set()          # raw PNG on disk
        self._raw: OrderedDict[str, bytes] = OrderedDict()  # raw PNG kept in RAM (disk full/unwritable)
        self._neg: dict[str, float] = {}      # code -> wall time of negative result (RAM, authoritative)
        self._neg_disk: set[str] = set()      # codes with a .none marker file
        self._pending: OrderedDict[str, None] = OrderedDict()            # downloads
        self._loads: OrderedDict[tuple[str, int], None] = OrderedDict()  # load/process jobs
        self._thread: threading.Thread | None = None
        self._stop = False
        self._backoff_until = 0.0
        self._errors_in_row = 0
        self._last_request = -1e18
        self._last_warn = -1e18
        self.calls = 0
        self.failures = 0
        self.last_success: float | None = None
        self.last_error: str | None = None
        self.last_error_at: float | None = None
        self._scan()

    def update_config(self, config: Config) -> None:
        self.config = config

    def enabled(self) -> bool:
        return self.config is None or bool(getattr(self.config.widgets, "airline_logos", True))

    # disk index ----------------------------------------------------------------
    def _png(self, code: str) -> Path:
        return self.dir / f"{code}.png"

    def _none(self, code: str) -> Path:
        return self.dir / f"{code}.none"

    def _scan(self) -> None:
        """Index the cache dir. File names are canonical "{IATA}.png"/"{IATA}.none"
        (upper case); anything else that looks like ours (temp files left by a
        power loss, other spellings, oversized files) is deleted."""
        if not self.dir:
            return
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            files = list(self.dir.iterdir())
        except OSError as e:
            log.warning("logo cache dir %s unusable: %s", self.dir, e)
            return
        for f in files:
            name = f.name
            try:
                if name.startswith(".") and name.endswith(".tmp"):
                    f.unlink()                      # interrupted _write_atomic
                    continue
                stem, suffix = f.stem, f.suffix
                if suffix.lower() not in (".png", ".none") or not _IATA.match(stem.upper()):
                    continue                        # not ours: leave alone
                if stem != stem.upper() or suffix != suffix.lower():
                    f.unlink()                      # non-canonical spelling: refetch if needed
                    continue
                code = stem
                if suffix == ".png":
                    if f.stat().st_size > MAX_RAW_BYTES:
                        f.unlink()
                        continue
                    self._have.add(code)
                else:
                    self._neg_disk.add(code)
                    try:
                        self._neg[code] = float(json.loads(f.read_text(encoding="utf-8"))["at"])
                    except Exception:
                        self._neg[code] = 0.0  # unreadable marker: retry
            except OSError as e:
                log.warning("logo cache: cannot handle %s: %s", name, e)
        for code in self._have & set(self._neg):   # both present: the logo wins
            self._neg.pop(code, None)

    def _write_atomic(self, path: Path, data: bytes) -> None:
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _file_count(self) -> int:
        return len(self._have) + len(self._neg_disk)

    def _warn(self, msg: str, *args) -> None:
        """Rate-limited warning (disk full / unwritable must not flood the log)."""
        now = self.mono()
        if now - self._last_warn >= WARN_EVERY_S:
            self._last_warn = now
            log.warning(msg, *args)
        else:
            log.debug(msg, *args)

    def _neg_fresh(self, code: str, now: float) -> bool:
        at = self._neg.get(code)
        return at is not None and 0 <= now - at < NEG_RETRY_S   # future stamp: retry

    # public ----------------------------------------------------------------------
    def want(self, codes) -> None:
        """Queue downloads for airline IATA codes not cached yet (cheap; call per poll)."""
        if not self.enabled():
            return
        now = self.clock()
        with self._cv:
            for c in codes:
                c = (c or "").strip().upper()
                c = ALIASES.get(c, c)
                if (not _IATA.match(c) or c in SPRITES or c in self._have or c in self._raw
                        or c in self._pending or self._neg_fresh(c, now)):
                    continue
                if len(self._pending) < MAX_PENDING:
                    self._pending[c] = None
                    self._cv.notify()

    def logo_for(self, iata: str | None, size: int = 16) -> Image.Image | None:
        """Processed RGBA logo (size x size) or None; never blocks, never decodes.

        A miss queues a background job (load from disk or download); the logo
        appears on a later call. The returned image is shared: do not modify it.
        """
        try:
            if not self.enabled():
                return None
            code = (iata or "").strip().upper()
            if not _IATA.match(code) or not (1 <= int(size) <= 256):
                return None
            code = ALIASES.get(code, code)
            hand_drawn = sprite(code, int(size))
            if hand_drawn is not None:
                return hand_drawn
            key = (code, int(size))
            with self._cv:
                if key in self._mem:
                    self._mem.move_to_end(key)
                    return self._mem[key]
                if code in self._have or code in self._raw:
                    if key not in self._loads and len(self._loads) < MAX_LOADS:
                        self._loads[key] = None
                        self._cv.notify()
                    return None
            self.want([code])
            return None
        except Exception:
            log.exception("logo_for failed")
            return None

    def status(self) -> dict:
        return {"last_success": self.last_success, "last_error": self.last_error,
                "last_error_at": self.last_error_at, "calls": self.calls, "failures": self.failures,
                "enabled": self.enabled(), "pending": len(self._pending), "cached": len(self._have),
                "ram_only": len(self._raw), "unknown": len(self._neg)}

    # worker ------------------------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop = False
        self._thread = threading.Thread(target=self._run, name="logos", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._cv:
            self._stop = True
            self._cv.notify_all()
        if self._thread:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while True:
            with self._cv:
                if self._stop:
                    return
                if not self._loads:
                    now = self.mono()
                    if not self._pending:
                        wait = 60.0
                    else:
                        wait = max(self._backoff_until - now, self.min_gap_s - (now - self._last_request))
                    if wait > 0:
                        self._cv.wait(timeout=min(max(wait, 0.05), 60.0))
                        continue
            try:
                self.process_one()
            except Exception:
                log.exception("logo worker error")

    def process_one(self) -> bool:
        """Run one job: a queued load first (cheap, local), else one download."""
        if self.process_load():
            return True
        return self.process_download()

    def _put_mem(self, key: tuple[str, int], img: Image.Image | None) -> None:
        """Caller holds the lock."""
        self._mem[key] = img
        self._mem.move_to_end(key)
        while len(self._mem) > MEM_ITEMS:
            self._mem.popitem(last=False)

    def process_load(self) -> bool:
        with self._cv:
            if not self._loads:
                return False
            key, _ = self._loads.popitem(last=False)
            code, size = key
            raw = self._raw.get(code)
            on_disk = code in self._have
        if raw is None and not on_disk:
            return True
        path = self._png(code) if self.dir else None
        try:
            if raw is None:
                if path.stat().st_size > MAX_RAW_BYTES:
                    raise _Rejected("file too large")
                img = process_logo(open_png_safe(path), size)
            else:
                img = process_logo(open_png_safe(raw), size)
        except _Rejected as e:
            log.warning("rejecting cached logo %s: %s", code, e)
            self._forget(code, negative=True)
            return True
        except Exception as e:
            # corrupt/missing file: forget it, it will be fetched again
            log.warning("ignoring unreadable logo %s: %s", code, e)
            self._forget(code, negative=False)
            self.want([code])
            return True
        with self._cv:
            if code in self._have or code in self._raw:   # not invalidated meanwhile
                self._put_mem(key, img)
        return True

    def _forget(self, code: str, negative: bool) -> None:
        with self._lock:
            self._have.discard(code)
            self._raw.pop(code, None)
            for k in [k for k in self._mem if k[0] == code]:
                del self._mem[k]
            if negative:
                self._neg[code] = self.clock()
        if self.dir:
            try:
                self._png(code).unlink(missing_ok=True)
            except OSError as e:
                self._warn("could not delete logo %s: %s", code, e)
        if negative:
            self._persist_negative(code)

    def process_download(self) -> bool:
        with self._cv:
            if not self._pending:
                return False
            code = next(iter(self._pending))
        self._last_request = self.mono()
        self.calls += 1
        try:
            data = self._download(code)
        except _Transient as e:
            with self._cv:
                if code in self._pending:
                    self._pending.move_to_end(code)
            self.failures += 1
            self._errors_in_row += 1
            self.last_error, self.last_error_at = f"logos: {e}", self.clock()
            delay = min(600.0, 30.0 * 2 ** (self._errors_in_row - 1))
            self._backoff_until = self.mono() + delay
            log.warning("logo %s download failed: %s (backing off %.0f s)", code, e, delay)
            return True
        self._errors_in_row = 0
        self.last_success = self.clock()
        self._store(code, data)
        with self._cv:
            self._pending.pop(code, None)
        return True

    def _store(self, code: str, data: bytes | None) -> None:
        """Validate and persist the raw PNG (or a negative marker). Whatever
        cannot be written stays in RAM, so it is never downloaded again while
        the process runs."""
        img = None
        if data is not None:
            try:
                img = process_logo(open_png_safe(data), 16)
            except Exception as e:     # _Rejected or corrupt: "no logo"
                log.info("logo %s rejected: %s", code, e)
            if img is None:
                data = None
        with self._lock:
            for k in [k for k in self._mem if k[0] == code]:
                del self._mem[k]
            self._raw.pop(code, None)
            if data is not None:
                self._neg.pop(code, None)
                self._put_mem((code, 16), img)   # processed already: serve it right away
            else:
                self._neg[code] = self.clock()
        if data is not None:
            self._persist_png(code, data)
        else:
            self._persist_negative(code)

    def _make_room(self, positive: bool) -> bool:
        """Free a slot under MAX_FILES by deleting .none markers: expired ones
        first (they are retried anyway), for a logo also the oldest ones (the
        negative stays known in RAM). False if the cache stays full."""
        now = self.clock()
        while True:
            with self._lock:
                if self._file_count() < MAX_FILES:
                    return True
                cands = sorted(self._neg_disk, key=lambda c: self._neg.get(c, 0.0))
                expired = [c for c in cands if not self._neg_fresh(c, now)]
                victims = expired or (cands if positive else [])
                if not victims:
                    return False
                victim = victims[0]
                self._neg_disk.discard(victim)
                if victim in expired:
                    self._neg.pop(victim, None)
            self._none(victim).unlink(missing_ok=True)

    def _persist_png(self, code: str, data: bytes) -> None:
        stored = False
        if self.dir:
            try:
                if code in self._neg_disk:
                    self._none(code).unlink(missing_ok=True)
                    with self._lock:
                        self._neg_disk.discard(code)
                if self._make_room(positive=True):
                    self._write_atomic(self._png(code), data)
                    with self._lock:
                        self._have.add(code)
                    stored = True
                else:
                    self._warn("logo cache full (%d files); keeping %s in RAM only", MAX_FILES, code)
            except OSError as e:
                self._warn("could not store logo %s: %s (kept in RAM)", code, e)
        if not stored:
            with self._lock:
                self._raw[code] = data
                self._raw.move_to_end(code)
                while len(self._raw) > RAM_RAW_ITEMS:
                    self._raw.popitem(last=False)

    def _persist_negative(self, code: str) -> None:
        if not self.dir:
            return
        try:
            if code not in self._neg_disk and not self._make_room(positive=False):
                self._warn("logo cache full (%d files); negative for %s kept in RAM only", MAX_FILES, code)
                return
            self._write_atomic(self._none(code), json.dumps({"at": self.clock()}).encode())
            with self._lock:
                self._neg_disk.add(code)
        except OSError as e:
            self._warn("could not store logo marker %s: %s", code, e)

    def _download(self, code: str) -> bytes | None:
        """Raw PNG bytes, None for "no logo" (4xx / not an image / too large),
        _Transient otherwise."""
        try:
            r = http_fetch(self.session, "GET", URL.format(iata=code), max_bytes=MAX_RAW_BYTES)
        except ResponseTooLarge:
            return None
        except requests.RequestException as e:
            raise _Transient(type(e).__name__) from None
        if r.status_code == 429 or r.status_code >= 500:
            raise _Transient(f"HTTP {r.status_code}")
        if r.status_code != 200:
            return None
        ctype = (r.headers.get("Content-Type") or "").lower()
        data = r.content
        if not data or len(data) > MAX_RAW_BYTES or ("image" not in ctype and not data.startswith(b"\x89PNG")):
            return None
        return data


class _Transient(Exception):
    pass
