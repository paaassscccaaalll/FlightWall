"""Small TTL cache persisted as JSON, written rarely to spare the SD card.

Entries are stored as  key -> [expires_at, stored_at, value]  (wall-clock unix
times, so they survive restarts) where value is any JSON-serialisable object,
or None for a cached negative result ("unknown").

Wall-clock steps: an entry whose stored_at lies in the future (the clock is
behind, e.g. before NTP sync on a Pi without RTC) is kept, with stored_at
clamped to "now" and the same TTL from there; so it can never stay fresh for
longer than its TTL counted from the moment we noticed. A forward jump simply
expires entries.

Writes happen only via maybe_flush() (at most every flush_interval seconds of
monotonic time and only if something was added) and flush() at shutdown.
Expiry alone never marks the cache dirty.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..config import atomic_write_text

log = logging.getLogger(__name__)

_MISSING = object()


class PersistentCache:
    def __init__(self, path: Path | None, max_entries: int = 5000, flush_interval: float = 3600.0,
                 clock: Callable[[], float] = time.time, mono: Callable[[], float] = time.monotonic):
        self.path = path
        self.max_entries = max_entries
        self.flush_interval = flush_interval
        self.clock = clock
        self.mono = mono
        self._data: dict[str, list] = {}
        self._lock = threading.Lock()
        self._dirty = False
        self._last_flush = mono()
        self._load()

    @staticmethod
    def _valid(e: list, now: float) -> bool:
        if e[1] > now:
            # stored "in the future": clamp to now, keep the original TTL (in place,
            # not a reason to rewrite the file)
            ttl = e[0] - e[1]
            e[1] = now
            e[0] = now + ttl
        return now < e[0]

    def _load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            now = self.clock()
            self._data = {k: v for k, v in raw.items()
                          if isinstance(k, str) and isinstance(v, list) and len(v) == 3
                          and isinstance(v[0], (int, float)) and isinstance(v[1], (int, float))
                          and self._valid(v, now)}
            log.info("loaded %d cache entries from %s", len(self._data), self.path)
        except Exception as e:  # corrupt cache is never fatal
            log.warning("ignoring unreadable cache %s: %s", self.path, e)
            self._data = {}

    def get(self, key: str, default: Any = _MISSING) -> Any:
        """Return the cached value (may be None = negative), or `default` if absent/expired.

        Without a default, absent entries raise KeyError so callers can tell
        "cached as unknown" (None) from "not cached".
        """
        with self._lock:
            e = self._data.get(key)
            if e is not None and self._valid(e, self.clock()):
                return e[2]
            # Expired entries are just left in place: they are skipped when
            # read, overwritten on set, and dropped at the next flush/evict.
        if default is _MISSING:
            raise KeyError(key)
        return default

    def __contains__(self, key: str) -> bool:
        try:
            self.get(key)
            return True
        except KeyError:
            return False

    def set(self, key: str, value: Any, ttl: float) -> None:
        now = self.clock()
        with self._lock:
            self._data[key] = [now + ttl, now, value]
            self._dirty = True
            if len(self._data) > self.max_entries:
                self._evict(now)

    def _evict(self, now: float) -> None:
        # Drop invalid first, then the oldest-stored entries down to 90 % of the cap.
        self._data = {k: v for k, v in self._data.items() if self._valid(v, now)}
        excess = len(self._data) - int(self.max_entries * 0.9)
        if excess > 0:
            for k, _ in sorted(self._data.items(), key=lambda kv: kv[1][1])[:excess]:
                del self._data[k]

    def __len__(self) -> int:
        now = self.clock()
        with self._lock:
            return sum(1 for e in self._data.values() if self._valid(e, now))

    def maybe_flush(self) -> bool:
        if self._dirty and self.mono() - self._last_flush >= self.flush_interval:
            return self.flush()
        return False

    def flush(self) -> bool:
        if not self.path or not self._dirty:
            return False
        with self._lock:  # only the snapshot is taken under the lock, not the write
            now = self.clock()
            snapshot = {k: v for k, v in self._data.items() if self._valid(v, now)}
            self._dirty = False
            self._last_flush = self.mono()
        try:
            atomic_write_text(self.path, json.dumps(snapshot, separators=(",", ":"), ensure_ascii=False))
            return True
        except OSError as e:
            log.warning("could not write cache %s: %s", self.path, e)
            self._dirty = True
            return False
