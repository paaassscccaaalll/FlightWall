"""Airline logos for the LED panel, fetched at runtime and cached on the device.

Source: the Aviasales/Travelpayouts image CDN, square variant
    https://pics.avs.io/al_square/64/64/{IATA}.png
(public, no token; see docs/DATA_SOURCES.md). Logos are airline trademarks:
they are NEVER bundled or committed, only downloaded on the device and kept in
cache_dir()/logos/ (raw PNG per airline, written once; "{IATA}.none" marks a
negative result, retried after 30 days).

logo_for() never blocks: it returns the processed image from memory/disk or
None, and queues a background download (at most one request every few
seconds, only for airlines the tracker actually sees in range).

Processing for a 128x64 LED panel (process_logo):
  1. remove the flat light background connected to the image border
     (flood fill, so white details inside the logo survive), drop
     near-transparent pixels
  2. crop to content, pad to a square
  3. downscale with LANCZOS, then threshold alpha at 50 % (no muddy edges)
  4. slight saturation boost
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
from .http import fetch as http_fetch
from .http import new_session

log = logging.getLogger(__name__)

URL = "https://pics.avs.io/al_square/64/64/{iata}.png"
NEG_RETRY_S = 30 * 86400
MAX_FILES = 600              # ~1-3 kB each
MAX_PENDING = 50
MEM_ITEMS = 96               # processed images kept in RAM
MAX_LEVEL = 0.80             # brightest allowed channel value (fraction of 255)
WHITE_DIM_LEVEL = 0.55       # level for near-white pixels when they dominate the logo
MAX_RAW_BYTES = 256 * 1024

_IATA = re.compile(r"^[A-Z0-9]{2}$")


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


def process_logo(src: Image.Image, size: int = 16, max_level: float = MAX_LEVEL) -> Image.Image | None:
    """Raw logo -> crisp, power-capped RGBA image of size x size; None if empty."""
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
    small = sq.resize((size, size), Image.LANCZOS)  # Pillow resamples RGBA premultiplied

    # alpha threshold at 50 %: hard pixel edges on the LED panel
    alpha = small.getchannel("A").point(lambda v: 255 if v >= 128 else 0)
    if not alpha.getbbox():
        return None
    rgb = ImageEnhance.Color(small.convert("RGB")).enhance(1.25)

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
        self._neg: dict[str, float] = {}      # code -> wall time of negative result
        self._pending: OrderedDict[str, None] = OrderedDict()
        self._thread: threading.Thread | None = None
        self._stop = False
        self._backoff_until = 0.0
        self._errors_in_row = 0
        self._last_request = -1e18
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
    def _scan(self) -> None:
        if not self.dir:
            return
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            for f in self.dir.iterdir():
                code = f.stem.upper()
                if not _IATA.match(code):
                    continue
                if f.suffix == ".png":
                    self._have.add(code)
                elif f.suffix == ".none":
                    try:
                        self._neg[code] = float(json.loads(f.read_text(encoding="utf-8"))["at"])
                    except Exception:
                        self._neg[code] = 0.0  # unreadable marker: retry
        except OSError as e:
            log.warning("logo cache dir %s unusable: %s", self.dir, e)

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
        return len(self._have) + len(self._neg)

    # public ----------------------------------------------------------------------
    def want(self, codes) -> None:
        """Queue downloads for airline IATA codes not cached yet (cheap; call per poll)."""
        if not self.enabled():
            return
        now = self.clock()
        with self._cv:
            for c in codes:
                c = (c or "").strip().upper()
                if not _IATA.match(c) or c in self._have or c in self._pending:
                    continue
                neg = self._neg.get(c)
                if neg is not None and 0 <= now - neg < NEG_RETRY_S:
                    continue  # (a negative stamped in the future also retries)
                if len(self._pending) < MAX_PENDING:
                    self._pending[c] = None
                    self._cv.notify()

    def logo_for(self, iata: str | None, size: int = 16) -> Image.Image | None:
        """Processed RGBA logo (size x size) or None; never blocks on the network.

        The returned image is shared: callers must not modify it (copy first).
        """
        try:
            if not self.enabled():
                return None
            code = (iata or "").strip().upper()
            if not _IATA.match(code):
                return None
            key = (code, size)
            with self._lock:
                if key in self._mem:
                    self._mem.move_to_end(key)
                    return self._mem[key]
                have = code in self._have
            if not have:
                self.want([code])
                return None
            img = self._load(code, size)
            if img is None and code not in self._have:   # file was corrupt: fetch again
                self.want([code])
                return None
            with self._lock:
                self._mem[key] = img
                while len(self._mem) > MEM_ITEMS:
                    self._mem.popitem(last=False)
            return img
        except Exception:
            log.exception("logo_for failed")
            return None

    def _load(self, code: str, size: int) -> Image.Image | None:
        path = self.dir / f"{code}.png"
        try:
            with Image.open(path) as im:
                im.load()
                return process_logo(im, size)
        except Exception as e:
            # corrupt/missing file: forget it, it will be fetched again once
            log.warning("ignoring unreadable logo %s: %s", path.name, e)
            with self._lock:
                self._have.discard(code)
            try:
                path.unlink()
            except OSError:
                pass
            return None

    def status(self) -> dict:
        return {"last_success": self.last_success, "last_error": self.last_error,
                "last_error_at": self.last_error_at, "calls": self.calls, "failures": self.failures,
                "enabled": self.enabled(), "pending": len(self._pending), "cached": len(self._have),
                "unknown": len(self._neg)}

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
                if not self._pending or self.mono() < self._backoff_until:
                    wait = 60.0 if not self._pending else max(0.1, self._backoff_until - self.mono())
                    self._cv.wait(timeout=min(wait, 60.0))
                    continue
            gap = self.min_gap_s - (self.mono() - self._last_request)
            if gap > 0:
                time.sleep(gap)
            try:
                self.process_one()
            except Exception:
                log.exception("logo worker error")

    def process_one(self) -> bool:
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
        """Persist the raw PNG (or a negative marker) once; in RAM only if over the cap."""
        if data is not None:
            try:
                with Image.open(io.BytesIO(data)) as im:
                    im.load()
                    ok = process_logo(im) is not None
            except Exception:
                ok = False
            if not ok:
                data = None
        with self._lock:
            for k in [k for k in self._mem if k[0] == code]:
                del self._mem[k]
            if data is not None:
                self._neg.pop(code, None)
            else:
                self._neg[code] = self.clock()
        if not self.dir:
            return
        try:
            if self._file_count() >= MAX_FILES:
                # Size cap reached: nothing more is written. Negatives stay in RAM;
                # a positive is not served (logo_for reads from disk) until space frees.
                log.info("logo cache full (%d files); %s not stored", self._file_count(), code)
                return
            if data is not None:
                self._write_atomic(self.dir / f"{code}.png", data)
                (self.dir / f"{code}.none").unlink(missing_ok=True)
                with self._lock:
                    self._have.add(code)
            else:
                self._write_atomic(self.dir / f"{code}.none",
                                   json.dumps({"at": self.clock()}).encode())
        except OSError as e:
            log.warning("could not store logo %s: %s", code, e)

    def _download(self, code: str) -> bytes | None:
        """Raw PNG bytes, None for "no logo" (4xx / not an image), _Transient otherwise."""
        try:
            r = http_fetch(self.session, "GET", URL.format(iata=code), max_bytes=MAX_RAW_BYTES)
        except requests.RequestException as e:
            raise _Transient(type(e).__name__) from None
        if r.status_code == 429 or r.status_code >= 500:
            raise _Transient(f"HTTP {r.status_code}")
        if r.status_code != 200:
            return None
        ctype = (r.headers.get("Content-Type") or "").lower()
        data = r.content
        if not data or ("image" not in ctype and not data.startswith(b"\x89PNG")):
            return None
        return data


class _Transient(Exception):
    pass
