"""The "cheapest seat on this route" feature: cached fares from the Travelpayouts / Aviasales Data API.

Source: GET https://api.travelpayouts.com/aviasales/v3/prices_for_dates
        ?origin=ZRH&destination=LHR&currency=chf&sorting=price&limit=1&one_way=true
        header X-Access-Token: <token>
Prices are the cheapest tickets *found by Aviasales users* in the last ~48 h
(cache kept up to 7 days), not a live quote. Travelpayouts recommends caching
results for 24 h, which is what we do. Rate limit 600 requests/min per token;
we send at most one request every few seconds, and only for routes of flights
in range.

The token comes from config.data.api_keys["travelpayouts"] (gitignored
secrets.json). It is sent only as a header, never in a URL, and never logged.
Without a token nothing is requested and fare_for() returns None; the renderer
can still show a QR code with search_url().

fare_for() never blocks: it answers from the cache and queues a lookup.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote_plus

import requests

from ..config import Config
from .cache import PersistentCache
from .http import fetch as http_fetch
from .http import new_session

log = logging.getLogger(__name__)

API_URL = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"
TOKEN_KEY = "travelpayouts"
FARE_TTL = 24 * 3600
NEG_TTL = 24 * 3600
MAX_PENDING = 50
AUTH_BACKOFF_S = 3600.0

_IATA = re.compile(r"^[A-Z]{3}$")


@dataclass(slots=True)
class Fare:
    """Cheapest one-way fare seen recently for origin -> destination (airport IATA codes)."""
    origin: str                      # e.g. ZRH
    destination: str                 # e.g. LHR
    price: float                     # in `currency`
    currency: str                    # upper case, e.g. CHF
    airline: str | None = None       # IATA airline code of that offer, e.g. BA
    flight_number: str | None = None  # e.g. "717" (combine with airline -> BA717)
    departure_at: str | None = None  # ISO 8601 with offset, e.g. 2027-01-14T16:30:00+01:00
    transfers: int | None = None     # 0 = non-stop
    found_at: float = 0.0            # unix time when FlightWall fetched it

    @property
    def age_s(self) -> float:
        """Seconds since we fetched it (the price itself may be up to ~48 h older)."""
        return max(0.0, time.time() - self.found_at)

    @property
    def departure_date(self) -> str | None:
        return self.departure_at[:10] if self.departure_at else None


def search_url(origin_iata: str, dest_iata: str) -> str:
    """Plain public flight search link for a QR code (no affiliate marker).

    50 characters for IATA codes -> fits a version-3 QR code (29x29 modules) at
    error correction L, or version 4 (33x33) at M.
    """
    return (f"https://www.google.com/travel/flights?q="
            f"{quote_plus((origin_iata or '').strip().upper())}+to+{quote_plus((dest_iata or '').strip().upper())}")


def parse_prices(body: Any, origin: str, destination: str, currency: str, found_at: float) -> Fare | None:
    """prices_for_dates response -> cheapest Fare, or None if no offer."""
    if not isinstance(body, dict) or not body.get("success"):
        return None
    best = None
    for row in body.get("data") or []:
        if not isinstance(row, dict):
            continue
        p = row.get("price")
        if not isinstance(p, (int, float)) or isinstance(p, bool) or p <= 0:
            continue
        if best is None or p < best["price"]:
            best = row
    if best is None:
        return None
    tr = best.get("transfers")
    return Fare(
        origin=(best.get("origin_airport") or origin).upper(),
        destination=(best.get("destination_airport") or destination).upper(),
        price=float(best["price"]),
        currency=(body.get("currency") or currency).upper(),
        airline=(best.get("airline") or None),
        flight_number=str(best["flight_number"]) if best.get("flight_number") not in (None, "") else None,
        departure_at=best.get("departure_at") or None,
        transfers=int(tr) if isinstance(tr, (int, float)) and not isinstance(tr, bool) else None,
        found_at=found_at,
    )


class _Transient(Exception):
    pass


class _AuthError(Exception):
    pass


class FareFinder:
    def __init__(self, config: Config, cache_dir: Path | None = None, session: requests.Session | None = None,
                 min_gap_s: float = 3.0, clock: Callable[[], float] = time.time,
                 mono: Callable[[], float] = time.monotonic):
        self.config = config
        self.session = session or new_session()
        self.min_gap_s = min_gap_s
        self.clock = clock
        self.mono = mono
        self.cache = PersistentCache(cache_dir / "fares.json" if cache_dir else None, max_entries=2000,
                                     flush_interval=3600.0, clock=clock, mono=mono)
        self._pending: OrderedDict[tuple[str, str, str], None] = OrderedDict()
        self._cv = threading.Condition()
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

    # -- config ------------------------------------------------------------------
    def update_config(self, config: Config) -> None:
        self.config = config

    def _token(self) -> str:
        return (self.config.data.api_keys or {}).get(TOKEN_KEY, "") or ""

    def enabled(self) -> bool:
        return bool(self._token()) and bool(self.config.widgets.fare_finder)

    def _currency(self) -> str:
        return self.config.widgets.fare_currency

    @staticmethod
    def _key(o: str, d: str, cur: str) -> str:
        return f"{o}-{d}-{cur}"

    # -- public, non-blocking -----------------------------------------------------
    def fare_for(self, origin_iata: str | None, dest_iata: str | None) -> Fare | None:
        """Cached fare or None (unknown yet, none found, disabled). Queues a lookup if needed."""
        try:
            if not self.enabled():
                return None
            o = (origin_iata or "").strip().upper()
            d = (dest_iata or "").strip().upper()
            if not (_IATA.match(o) and _IATA.match(d)) or o == d:
                return None
            cur = self._currency()
            key = self._key(o, d, cur)
            try:
                v = self.cache.get(key)
                return Fare(**v) if v else None
            except KeyError:
                pass
            with self._cv:
                k = (o, d, cur)
                if k not in self._pending and len(self._pending) < MAX_PENDING:
                    self._pending[k] = None
                    self._cv.notify()
            return None
        except Exception:
            log.exception("fare_for failed")
            return None

    def status(self) -> dict:
        return {"last_success": self.last_success, "last_error": self.last_error,
                "last_error_at": self.last_error_at, "calls": self.calls, "failures": self.failures,
                "enabled": self.enabled(), "pending": len(self._pending), "cached": len(self.cache)}

    # -- worker -------------------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop = False
        self._thread = threading.Thread(target=self._run, name="fares", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._cv:
            self._stop = True
            self._cv.notify_all()
        if self._thread:
            self._thread.join(timeout=5)
        self.cache.flush()

    def _run(self) -> None:
        while True:
            with self._cv:
                if self._stop:
                    return
                idle = not self._pending or self.mono() < self._backoff_until
                if idle:
                    wait = 60.0 if not self._pending else max(0.1, self._backoff_until - self.mono())
                    self._cv.wait(timeout=min(wait, 60.0))
            try:
                self.cache.maybe_flush()  # outside the lock
            except Exception:
                log.exception("fare cache flush failed")
            if idle:
                continue
            gap = self.min_gap_s - (self.mono() - self._last_request)
            if gap > 0:
                time.sleep(gap)
            try:
                self.process_one()
            except Exception:
                log.exception("fare worker error")

    def process_one(self) -> bool:
        """One queued lookup, synchronously. False if nothing to do."""
        with self._cv:
            if not self._pending:
                return False
            k = next(iter(self._pending))
        token = self._token()
        if not token:
            with self._cv:
                self._pending.clear()
            return False
        o, d, cur = k
        self._last_request = self.mono()
        self.calls += 1
        try:
            body = self._request(o, d, cur, token)
        except (_Transient, _AuthError) as e:
            with self._cv:
                if k in self._pending:
                    self._pending.move_to_end(k)   # never block the queue on one route
            self.failures += 1
            self._errors_in_row += 1
            self.last_error, self.last_error_at = f"fares: {e}", self.clock()
            delay = AUTH_BACKOFF_S if isinstance(e, _AuthError) else min(600.0, 30.0 * 2 ** (self._errors_in_row - 1))
            self._backoff_until = self.mono() + delay
            log.warning("fare lookup %s-%s failed: %s (backing off %.0f s)", o, d, e, delay)
            return True
        fare = parse_prices(body, o, d, cur, self.clock()) if body is not None else None
        self.cache.set(self._key(o, d, cur), asdict(fare) if fare else None, FARE_TTL if fare else NEG_TTL)
        with self._cv:
            self._pending.pop(k, None)
        self._errors_in_row = 0
        self.last_success = self.clock()
        return True

    def _request(self, o: str, d: str, cur: str, token: str) -> Any:
        """Response JSON, or None for "no fares" answers (4xx such as unknown code)."""
        try:
            r = http_fetch(self.session, "GET", API_URL, params={
                "origin": o, "destination": d, "currency": cur.lower(), "sorting": "price",
                "limit": 1, "one_way": "true",
            }, headers={"X-Access-Token": token})
        except requests.RequestException as e:
            raise _Transient(type(e).__name__) from None   # no URL/headers in the message
        if r.status_code in (401, 403):
            raise _AuthError(f"token rejected (HTTP {r.status_code})")
        if r.status_code == 429 or r.status_code >= 500:
            raise _Transient(f"HTTP {r.status_code}")
        if 400 <= r.status_code < 500:
            return None          # e.g. 400 unknown location code: cache as "no fare"
        if r.status_code != 200:
            raise _Transient(f"HTTP {r.status_code}")
        try:
            return r.json()
        except ValueError:
            return None
