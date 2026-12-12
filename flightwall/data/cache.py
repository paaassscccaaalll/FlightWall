"""Small TTL cache persisted as JSON, written rarely to spare the SD card.

Entries are stored as  key -> [expires_at, stored_at, value]  where value is any
JSON-serialisable object, or None for a cached negative result ("unknown").
Writes happen only via maybe_flush() (at most every flush_interval seconds and
only if something changed) and flush() at shutdown.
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
    def __init__(self, path: Path | None, max_entries: int = 5000, flush_interval: float = 600.0,
                 clock: Callable[[], float] = time.time):
        self.path = path
        self.max_entries = max_entries
        self.flush_interval = flush_interval
        self.clock = clock
        self._data: dict[str, list] = {}
        self._lock = threading.Lock()
        self._dirty = False
        self._last_flush = clock()
        self._load()

    def _load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            now = self.clock()
            self._data = {k: v for k, v in raw.items()
                          if isinstance(v, list) and len(v) == 3 and v[0] > now}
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
            if e is not None and e[0] > self.clock():
                return e[2]
            if e is not None:
                del self._data[key]
                self._dirty = True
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
        # Drop expired first, then the oldest-stored entries down to 90 % of the cap.
        self._data = {k: v for k, v in self._data.items() if v[0] > now}
        excess = len(self._data) - int(self.max_entries * 0.9)
        if excess > 0:
            for k, _ in sorted(self._data.items(), key=lambda kv: kv[1][1])[:excess]:
                del self._data[k]

    def __len__(self) -> int:
        return len(self._data)

    def maybe_flush(self) -> bool:
        if self._dirty and self.clock() - self._last_flush >= self.flush_interval:
            return self.flush()
        return False

    def flush(self) -> bool:
        if not self.path or not self._dirty:
            return False
        with self._lock:
            now = self.clock()
            snapshot = {k: v for k, v in self._data.items() if v[0] > now}
            self._dirty = False
            self._last_flush = now
        try:
            atomic_write_text(self.path, json.dumps(snapshot, separators=(",", ":"), ensure_ascii=False))
            return True
        except OSError as e:
            log.warning("could not write cache %s: %s", self.path, e)
            self._dirty = True
            return False
