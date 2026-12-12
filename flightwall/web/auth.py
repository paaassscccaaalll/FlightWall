"""Optional PIN protection for changing settings.

* PIN stored as PBKDF2-HMAC-SHA256 in config.security.pin_hash:
  "pbkdf2$<iterations>$<salt_hex>$<hash_hex>"; compared in constant time.
* POST /api/login with the right PIN sets an HttpOnly, SameSite=Strict session
  cookie. Sessions live in memory (a web restart logs everyone out, which is fine).
* Failed logins are rate limited per client (5 per minute) and globally.
* CSRF: every mutating request must carry the header `X-FlightWall: 1`.
  Browsers cannot add custom headers to cross-site form posts, and a cross-site
  fetch with one triggers a CORS preflight we never approve.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from collections import deque

ITERATIONS = 100_000  # ~0.3 s on a Pi 3; plenty for a LAN device with rate limiting
COOKIE = "fw_session"
CSRF_HEADER = "x-flightwall"
SESSION_TTL_S = 30 * 24 * 3600
MAX_SESSIONS = 50
_PIN_RE = re.compile(r"^\d{4,12}$")

FAILS_PER_CLIENT = 5
FAILS_GLOBAL = 20
FAIL_WINDOW_S = 60.0


def valid_pin_format(pin: object) -> bool:
    return isinstance(pin, str) and bool(_PIN_RE.match(pin))


def hash_pin(pin: str, iterations: int = ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, iterations)
    return f"pbkdf2${iterations}${salt.hex()}${dk.hex()}"


def verify_pin(pin: object, stored: str) -> bool:
    if not isinstance(pin, str) or not stored:
        return False
    try:
        algo, iters, salt_hex, hash_hex = stored.split("$")
        if algo != "pbkdf2":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt_hex), int(iters))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk.hex(), hash_hex)


class Sessions:
    def __init__(self):
        self._lock = threading.Lock()
        self._s: dict[str, float] = {}  # token -> expiry

    def create(self) -> str:
        tok = secrets.token_urlsafe(32)
        now = time.time()
        with self._lock:
            self._s = {t: e for t, e in self._s.items() if e > now}
            while len(self._s) >= MAX_SESSIONS:
                self._s.pop(min(self._s, key=self._s.get))
            self._s[tok] = now + SESSION_TTL_S
        return tok

    def valid(self, tok: str | None) -> bool:
        if not tok:
            return False
        with self._lock:
            exp = self._s.get(tok)
            if exp is None:
                return False
            if exp < time.time():
                del self._s[tok]
                return False
            return True

    def revoke(self, tok: str | None) -> None:
        with self._lock:
            self._s.pop(tok or "", None)

    def clear(self) -> None:
        with self._lock:
            self._s.clear()


class LoginLimiter:
    """Sliding-window count of *failed* attempts."""

    def __init__(self, per_client: int = FAILS_PER_CLIENT, global_: int = FAILS_GLOBAL, window: float = FAIL_WINDOW_S):
        self.per_client, self.global_, self.window = per_client, global_, window
        self._lock = threading.Lock()
        self._fails: dict[str, deque[float]] = {}
        self._all: deque[float] = deque()

    def _prune(self, q: deque[float], now: float) -> None:
        while q and q[0] <= now - self.window:
            q.popleft()

    def retry_after(self, client: str) -> int:
        """Seconds until this client may try again (0 = allowed now)."""
        now = time.time()
        with self._lock:
            q = self._fails.get(client, deque())
            self._prune(q, now)
            self._prune(self._all, now)
            waits = []
            if len(q) >= self.per_client:
                waits.append(q[0] + self.window - now)
            if len(self._all) >= self.global_:
                waits.append(self._all[0] + self.window - now)
            return max(1, int(max(waits)) + 1) if waits else 0

    def fail(self, client: str) -> None:
        now = time.time()
        with self._lock:
            self._fails.setdefault(client, deque()).append(now)
            self._all.append(now)
            if len(self._fails) > 1000:  # bound memory
                self._fails = {k: v for k, v in self._fails.items() if v and v[-1] > now - self.window}

    def reset(self, client: str) -> None:
        with self._lock:
            self._fails.pop(client, None)
