"""Live position providers and the failover chain.

Every provider turns its source format into models.Aircraft. Three sources
speak the readsb/ADSBexchange "v2" JSON format ({"ac": [...]}) and share
parse_readsb(); OpenSky has its own array format.

Quotas (verified 2026-12, see docs/DATA_SOURCES.md):
  adsbfi        keyless, 1 request/s, personal non-commercial use, attribution
  adsblol       keyless 500 requests/day per IP (free keys: 1,000 or 7,200/day)
  airplaneslive paid API key required since 2025/26 (403 without one)
  opensky       OAuth2 client 4,000 credits/day (regular provider); without
                credentials anonymous 400/day, used only as a last resort when
                the keyless readsb-style providers are all failing. 1 credit per
                small bbox query.

ProviderChain tries the providers in the configured order, skips ones that are
backing off after errors or that would exceed their daily budget, and paces
budget-limited providers so a day's quota lasts the whole day. Quota usage of
budgeted providers is persisted (rarely, atomically) so restarts or a crash
loop cannot exceed it, and after a (re)start a budgeted provider is not called
before one pacing interval has passed.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Iterable

import requests

from ..config import atomic_write_text
from ..models import Aircraft
from . import geo
from .http import fetch as http_fetch
from .http import new_session

log = logging.getLogger(__name__)

FT_PER_M = 3.28084
KT_PER_MS = 1.943844
FPM_PER_MS = 196.850394


class ProviderError(Exception):
    """A provider failed; message is short and user-presentable."""


class RateLimited(ProviderError):
    def __init__(self, msg: str, retry_after: float | None = None):
        super().__init__(msg)
        self.retry_after = retry_after


class NotConfigured(ProviderError):
    """Provider cannot be used (missing key/credentials). No request was made."""


# --------------------------------------------------------------------- parsing

def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if math.isfinite(v) else None
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _int(v: Any) -> int | None:
    f = _num(v)
    return int(round(f)) if f is not None else None


def _str(v: Any) -> str | None:
    if not isinstance(v, str):
        return None
    v = v.strip().upper()
    return v or None


def parse_readsb_aircraft(a: dict, source: str) -> Aircraft | None:
    """One readsb 'ac' entry -> Aircraft, or None if it has no usable position."""
    hex_ = a.get("hex")
    lat, lon = _num(a.get("lat")), _num(a.get("lon"))
    seen = _num(a.get("seen_pos"))
    if lat is None or lon is None:
        # Some entries only carry the last known position ("lastPosition").
        lp = a.get("lastPosition")
        if isinstance(lp, dict):
            lat, lon = _num(lp.get("lat")), _num(lp.get("lon"))
            seen = _num(lp.get("seen_pos"))
    if not isinstance(hex_, str) or not hex_.strip() or lat is None or lon is None:
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None

    alt = a.get("alt_baro")
    on_ground = isinstance(alt, str) and alt.strip().lower() == "ground"
    alt_ft = None if on_ground else _int(alt)
    alt_geometric = False
    if alt_ft is None and not on_ground:
        alt_ft = _int(a.get("alt_geom"))
        alt_geometric = alt_ft is not None
    category = _str(a.get("category"))
    if category and category.startswith("C"):
        # C1/C2 are surface emergency / service vehicles, C3+ obstacles.
        on_ground = True
    db_flags = _int(a.get("dbFlags")) or 0
    vr = _int(a.get("baro_rate"))
    if vr is None:
        vr = _int(a.get("geom_rate"))
    squawk = a.get("squawk")
    return Aircraft(
        # "~" marks a non-ICAO (TIS-B) address; kept so it stays unique, never enriched.
        hex=hex_.strip().lower(),
        lat=lat,
        lon=lon,
        callsign=_str(a.get("flight")),
        registration=_str(a.get("r")),
        type_code=_str(a.get("t")),
        alt_ft=alt_ft,
        alt_geometric=alt_geometric,
        on_ground=on_ground,
        ground_speed_kt=_num(a.get("gs")),
        track_deg=_num(a.get("track")) if _num(a.get("track")) is not None else _num(a.get("true_heading")),
        vertical_rate_fpm=vr,
        squawk=squawk.strip() if isinstance(squawk, str) and squawk.strip() else None,
        category=category,
        is_military=bool(db_flags & 1),
        seen_s=seen if seen is not None else (_num(a.get("seen")) or 0.0),
        source=source,
    )


def parse_readsb(data: Any, source: str) -> list[Aircraft]:
    """Parse a readsb-style response ({"ac": [...]} or legacy {"aircraft": [...]})."""
    if not isinstance(data, dict):
        raise ProviderError(f"{source}: unexpected response")
    items = data.get("ac")
    if items is None:
        items = data.get("aircraft")
    if items is None:
        msg = data.get("msg") or data.get("message") or "no 'ac' in response"
        raise ProviderError(f"{source}: {msg}")
    out = []
    for a in items:
        if isinstance(a, dict):
            try:
                ac = parse_readsb_aircraft(a, source)
            except Exception:  # one odd entry must not lose the whole snapshot
                log.debug("skipping unparsable entry from %s: %r", source, a, exc_info=True)
                continue
            if ac:
                out.append(ac)
    return out


# OpenSky extended category (index 17) -> ADS-B emitter category.
_OPENSKY_CAT = {2: "A1", 3: "A2", 4: "A3", 5: "A4", 6: "A5", 7: "A6", 8: "A7",
                9: "B1", 10: "B2", 11: "B3", 12: "B4", 14: "B6", 15: "B7",
                16: "C1", 17: "C2", 18: "C3", 19: "C4", 20: "C5"}


def parse_opensky(data: Any, source: str = "opensky") -> list[Aircraft]:
    """OpenSky /states/all -> Aircraft (SI units converted to ft / kt / fpm)."""
    if not isinstance(data, dict):
        raise ProviderError("opensky: unexpected response")
    now = _num(data.get("time")) or time.time()
    out = []
    for s in data.get("states") or []:
        if not isinstance(s, list) or len(s) < 17:
            continue
        lat, lon = _num(s[6]), _num(s[5])
        if not isinstance(s[0], str) or lat is None or lon is None:
            continue
        on_ground = bool(s[8])
        alt_m = _num(s[7])
        geometric = False
        if alt_m is None:
            alt_m = _num(s[13])
            geometric = alt_m is not None
        cat = _OPENSKY_CAT.get(_int(s[17])) if len(s) > 17 else None
        if cat and cat.startswith("C"):
            on_ground = True
        vel, vr = _num(s[9]), _num(s[11])
        tpos = _num(s[3])
        out.append(Aircraft(
            hex=s[0].strip().lower(),
            lat=lat,
            lon=lon,
            callsign=_str(s[1]),
            alt_ft=None if on_ground or alt_m is None else int(round(alt_m * FT_PER_M)),
            alt_geometric=geometric,
            on_ground=on_ground,
            ground_speed_kt=vel * KT_PER_MS if vel is not None else None,
            track_deg=_num(s[10]),
            vertical_rate_fpm=int(round(vr * FPM_PER_MS)) if vr is not None else None,
            squawk=_str(s[14]),
            category=cat,
            seen_s=max(0.0, now - tpos) if tpos else 0.0,
            source=source,
        ))
    return out


# ------------------------------------------------------------------- providers

def _retry_after(r: requests.Response) -> float | None:
    for h in ("Retry-After", "X-Rate-Limit-Retry-After-Seconds"):
        v = _num(r.headers.get(h))
        if v is not None:
            return v
    return None


class PositionProvider:
    """Base class. Subclasses implement fetch(); everything else is shared."""

    name = "base"
    #: Daily request quota (None = only short-term rate limits). The chain
    #: paces requests so the quota spreads over 24 h, and persists its usage.
    daily_budget: int | None = None
    #: Minimum seconds between two requests regardless of budget.
    min_interval_s: float = 1.0
    #: Only used when every regular provider is failing (not merely pacing).
    last_resort: bool = False

    def __init__(self, session: requests.Session | None = None, api_key: str = ""):
        self.session = session or new_session()
        self.api_key = api_key or ""

    def fetch(self, lat: float, lon: float, radius_km: float) -> list[Aircraft]:
        raise NotImplementedError

    def available(self) -> str | None:
        """None if usable, else a short reason (e.g. missing API key)."""
        return None

    # shared GET with uniform error mapping
    def _get_json(self, url: str, **kw) -> Any:
        try:
            r = http_fetch(self.session, "GET", url, **kw)
        except requests.RequestException as e:
            raise ProviderError(f"{self.name}: network error ({type(e).__name__})") from e
        if r.status_code == 429:
            raise RateLimited(f"{self.name}: rate limited (429)", _retry_after(r))
        if r.status_code in (401, 403):
            raise ProviderError(f"{self.name}: access denied ({r.status_code}): {r.text[:80].strip()}")
        if r.status_code != 200:
            raise ProviderError(f"{self.name}: HTTP {r.status_code}")
        try:
            return r.json()
        except ValueError as e:
            raise ProviderError(f"{self.name}: invalid JSON") from e

    @staticmethod
    def _radius_nm(radius_km: float) -> int:
        return max(1, min(250, math.ceil(radius_km / geo.KM_PER_NM)))


class AdsbFiProvider(PositionProvider):
    """https://opendata.adsb.fi (keyless, 1 req/s, personal non-commercial, cite adsb.fi)."""

    name = "adsbfi"
    min_interval_s = 2.0
    base_url = "https://opendata.adsb.fi/api"

    def fetch(self, lat, lon, radius_km):
        url = f"{self.base_url}/v3/lat/{lat:.4f}/lon/{lon:.4f}/dist/{self._radius_nm(radius_km)}"
        return parse_readsb(self._get_json(url), self.name)


class AdsbLolProvider(PositionProvider):
    """https://api.adsb.lol (ODbL). Keyless: 500 requests/day per IP."""

    name = "adsblol"
    base_url = "https://api.adsb.lol"

    def __init__(self, session=None, api_key: str = ""):
        super().__init__(session, api_key)
        # Keyless tier is 500/day; with a key the tier is unknown here, assume
        # the free "adhoc" key (1,000/day) to stay on the safe side.
        self.daily_budget = 1000 if self.api_key else 500

    def fetch(self, lat, lon, radius_km):
        url = f"{self.base_url}/v2/point/{lat:.4f}/{lon:.4f}/{self._radius_nm(radius_km)}"
        headers = {"x-api-key": self.api_key} if self.api_key else None
        return parse_readsb(self._get_json(url, headers=headers), self.name)


class AirplanesLiveProvider(PositionProvider):
    """https://api.airplanes.live: now requires a paid API key (X-API-Key)."""

    name = "airplaneslive"
    base_url = "https://api.airplanes.live"

    def available(self):
        return None if self.api_key else "needs a (paid) API key"

    def fetch(self, lat, lon, radius_km):
        if not self.api_key:
            raise NotConfigured("airplaneslive: needs a (paid) API key")
        url = f"{self.base_url}/v2/point/{lat:.4f}/{lon:.4f}/{self._radius_nm(radius_km)}"
        return parse_readsb(self._get_json(url, headers={"X-API-Key": self.api_key}), self.name)


class OpenSkyProvider(PositionProvider):
    """OpenSky Network /states/all.

    With OAuth2 client credentials: a regular provider (4,000 credits/day).
    Without: anonymous access (400 credits/day, 10 s resolution) as a
    *last resort* only, i.e. when the keyless readsb-style providers are all
    failing. Our bounding box is far below 25 sq deg, so each call costs 1 credit.
    """

    name = "opensky"
    base_url = "https://opensky-network.org/api"
    token_url = "https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token"
    AUTH_DAILY = 4000
    ANON_DAILY = 400

    def __init__(self, session=None, client_id: str = "", client_secret: str = "",
                 allow_anonymous: bool = True, mono: Callable[[], float] = time.monotonic):
        super().__init__(session)
        self.client_id = (client_id or "").strip()
        self.client_secret = (client_secret or "").strip()
        self.allow_anonymous = allow_anonymous
        self.mono = mono
        self._token: str | None = None
        self._token_exp = 0.0  # monotonic
        self.anonymous = not (self.client_id and self.client_secret)
        self.daily_budget = self.ANON_DAILY if self.anonymous else self.AUTH_DAILY
        self.last_resort = self.anonymous

    def available(self):
        if not self.anonymous or self.allow_anonymous:
            return None
        return "no OpenSky client id/secret configured"

    def _get_token(self, force: bool = False) -> str | None:
        if self.anonymous:
            return None
        if not force and self._token and self.mono() < self._token_exp:
            return self._token
        try:
            r = http_fetch(self.session, "POST", self.token_url, data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            })
        except requests.RequestException as e:
            raise ProviderError(f"opensky: token request failed ({type(e).__name__})") from e
        if r.status_code != 200:
            raise ProviderError(f"opensky: login failed (HTTP {r.status_code}), check client id/secret")
        try:
            j = r.json()
            self._token = j["access_token"]
            # tokens live 30 min; refresh a minute early
            self._token_exp = self.mono() + max(60.0, float(j.get("expires_in", 1800)) - 60)
        except (ValueError, KeyError, TypeError) as e:
            raise ProviderError("opensky: malformed token response") from e
        return self._token

    def fetch(self, lat, lon, radius_km):
        reason = self.available()
        if reason:
            raise NotConfigured(f"opensky: {reason}")
        lamin, lomin, lamax, lomax = geo.bbox(lat, lon, radius_km)
        params = {"lamin": f"{lamin:.4f}", "lomin": f"{lomin:.4f}", "lamax": f"{lamax:.4f}",
                  "lomax": f"{lomax:.4f}", "extended": 1}
        url = f"{self.base_url}/states/all"
        for attempt in (0, 1):
            tok = self._get_token(force=attempt == 1)
            headers = {"Authorization": f"Bearer {tok}"} if tok else None
            try:
                return parse_opensky(self._get_json(url, params=params, headers=headers))
            except ProviderError as e:
                # 401 = expired token: refresh once and retry.
                if attempt == 0 and tok and "(401)" in str(e):
                    continue
                raise
        return []  # pragma: no cover


PROVIDER_CLASSES: dict[str, type[PositionProvider]] = {
    AdsbFiProvider.name: AdsbFiProvider,
    AdsbLolProvider.name: AdsbLolProvider,
    AirplanesLiveProvider.name: AirplanesLiveProvider,
    OpenSkyProvider.name: OpenSkyProvider,
}


def build_providers(config, session: requests.Session | None = None) -> list[PositionProvider]:
    """Instantiate providers in config.data.position_providers order (unknown names skipped).

    Optional API keys are read from config.data.api_keys ({provider: key}) if
    that field exists; it is not part of the schema yet (see DATA_SOURCES.md).
    """
    session = session or new_session()
    keys = getattr(config.data, "api_keys", None) or {}
    out: list[PositionProvider] = []
    for name in config.data.position_providers:
        if name in (p.name for p in out):
            continue
        if name == OpenSkyProvider.name:
            os_cfg = config.data.opensky
            out.append(OpenSkyProvider(session, os_cfg.client_id, os_cfg.client_secret, allow_anonymous=True))
        elif name in PROVIDER_CLASSES:
            out.append(PROVIDER_CLASSES[name](session, api_key=keys.get(name, "")))
        else:
            log.warning("unknown position provider %r in config; ignored", name)
    return out


# ----------------------------------------------------------------------- chain

class _State:
    """Per-provider bookkeeping.

    Intervals (pacing, backoff) use the monotonic clock. The daily quota uses
    wall-clock timestamps because it must survive restarts (persisted).
    """
    __slots__ = ("last_success", "last_error", "last_error_at", "calls", "failures",
                 "consecutive_failures", "backoff_until", "recent", "last_call", "last_call_wall",
                 "failing")

    def __init__(self):
        self.last_success: float | None = None      # wall, for display
        self.last_error: str | None = None
        self.last_error_at: float | None = None     # wall, for display
        self.calls = 0
        self.failures = 0
        self.consecutive_failures = 0
        self.backoff_until = 0.0                    # monotonic
        self.recent: deque[float] = deque()         # wall times of budgeted calls (24 h)
        self.last_call: float | None = None         # monotonic
        self.last_call_wall: float | None = None    # wall, persisted
        self.failing = False                        # last attempt failed / quota exhausted


class AllProvidersFailed(ProviderError):
    pass


class NothingDue(ProviderError):
    """Every provider is pacing/backing off right now; not an error, try later."""


class ProviderChain:
    """Failover across providers with exponential backoff and quota pacing."""

    BACKOFF_BASE_S = 15.0
    BACKOFF_MAX_S = 600.0
    DAY = 86400.0
    CLOCK_SLACK_S = 300.0       # tolerated wall-clock drift for persisted timestamps
    SAVE_INTERVAL_S = 600.0

    def __init__(self, providers: Iterable[PositionProvider], clock: Callable[[], float] = time.time,
                 mono: Callable[[], float] = time.monotonic, state_path: Path | None = None):
        self.providers = list(providers)
        self.clock = clock          # wall
        self.mono = mono
        self.state_path = state_path
        self._lock = threading.Lock()
        self._state: dict[str, _State] = {p.name: _State() for p in self.providers}
        self._dirty = False
        self._last_save = mono()
        now_m = mono()
        for p in self.providers:
            if p.daily_budget:
                # Fresh start (maybe a crash loop): wait one pacing interval before
                # using a budgeted provider, unless persisted state says otherwise.
                self._state[p.name].last_call = now_m
        self._load_state()

    def adopt_state(self, other: "ProviderChain") -> None:
        """Keep counters/backoff/quota of providers that survive a config change."""
        for name, st in other._state.items():
            if name in self._state:
                self._state[name] = st

    # quota persistence -----------------------------------------------------
    def _load_state(self) -> None:
        if not self.state_path or not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("not an object")
        except Exception as e:
            log.warning("ignoring unreadable provider quota file %s: %s", self.state_path, e)
            return
        now_w = self.clock()
        for p in self.providers:
            rec = raw.get(p.name)
            if not p.daily_budget or not isinstance(rec, dict):
                continue
            st = self._state[p.name]
            recent = [float(t) for t in rec.get("recent", []) if isinstance(t, (int, float))]
            st.recent = deque(sorted(recent))
            self._prune(st, now_w)
            lc = rec.get("last_call")
            if isinstance(lc, (int, float)):
                # Kept for status/saving only: pacing after a start always waits a
                # full interval (set in __init__), which is later than any
                # persisted call, and is immune to wall-clock steps.
                st.last_call_wall = float(lc)

    def save_state(self) -> None:
        if not self.state_path or not self._dirty:
            return
        with self._lock:
            data = {p.name: {"last_call": self._state[p.name].last_call_wall,
                             "recent": list(self._state[p.name].recent)}
                    for p in self.providers if p.daily_budget}
            self._dirty = False
            self._last_save = self.mono()
        try:
            atomic_write_text(self.state_path, json.dumps(data, separators=(",", ":")))
        except OSError as e:
            log.warning("could not save provider quota state: %s", e)
            self._dirty = True

    def maybe_save_state(self) -> None:
        if self._dirty and self.mono() - self._last_save >= self.SAVE_INTERVAL_S:
            self.save_state()

    # pacing ---------------------------------------------------------------
    def _pace_interval(self, p: PositionProvider) -> float:
        if p.daily_budget:
            # Spread the daily quota evenly, keeping 10 % in reserve.
            return max(p.min_interval_s, self.DAY / (p.daily_budget * 0.9))
        return p.min_interval_s

    def slowest_interval(self) -> float:
        """Longest pacing interval among usable providers (for staleness/online)."""
        return max([self._pace_interval(p) for p in self.providers if p.available() is None] or [0.0])

    def _prune(self, st: _State, now_w: float) -> None:
        # Drop calls older than a day, and calls stamped more than a day in the
        # future (the wall clock jumped back a lot): those would otherwise block
        # the quota for that long. Smaller future offsets still count (safe side).
        st.recent = deque(t for t in st.recent if now_w - self.DAY < t <= now_w + self.DAY)

    def _exhausted(self, p: PositionProvider, st: _State, now_w: float) -> bool:
        if not p.daily_budget:
            return False
        self._prune(st, now_w)
        return len(st.recent) >= p.daily_budget * 0.95

    def _due(self, p: PositionProvider, st: _State, now_m: float, now_w: float) -> bool:
        if now_m < st.backoff_until:
            return False
        if st.last_call is not None and now_m - st.last_call < self._pace_interval(p):
            return False
        return not self._exhausted(p, st, now_w)

    # main ------------------------------------------------------------------
    def fetch(self, lat: float, lon: float, radius_km: float) -> tuple[str, list[Aircraft]]:
        """Return (provider_name, aircraft) from the first provider that works.

        Raises NothingDue if no provider may be called right now, or
        AllProvidersFailed with the collected error messages.
        """
        errors: list[str] = []
        tried = False
        regular_ok = False   # some regular provider is fine (succeeded lately or just pacing)
        # Regular providers in configured order first, last-resort ones after them.
        for p in sorted(self.providers, key=lambda q: q.last_resort):
            st = self._state[p.name]
            if p.available() is not None:
                continue
            now_m, now_w = self.mono(), self.clock()
            with self._lock:
                if p.last_resort and regular_ok:
                    continue
                if not self._due(p, st, now_m, now_w):
                    if not p.last_resort and not st.failing and now_m >= st.backoff_until \
                            and not self._exhausted(p, st, now_w):
                        regular_ok = True   # only pacing: it will deliver soon
                    if self._exhausted(p, st, now_w):
                        st.failing = True
                    continue
                st.calls += 1
                st.last_call = now_m
                if p.daily_budget:
                    st.recent.append(now_w)
                    st.last_call_wall = now_w
                    self._dirty = True
            tried = True
            try:
                result = p.fetch(lat, lon, radius_km)
            except Exception as e:  # noqa: BLE001 - provider bugs must not kill the tracker
                msg = str(e) if isinstance(e, ProviderError) else f"{p.name}: {type(e).__name__}: {e}"
                errors.append(msg)
                self._failed(p, st, msg, e)
                continue
            with self._lock:
                st.last_success = self.clock()
                st.consecutive_failures = 0
                st.backoff_until = 0.0
                st.failing = False
            return p.name, result
        if not tried:
            raise NothingDue("no provider due")
        if regular_ok and not errors:
            raise NothingDue("no provider due")
        raise AllProvidersFailed("; ".join(errors) or "no usable position provider")

    def _failed(self, p: PositionProvider, st: _State, msg: str, exc: Exception) -> None:
        now_m = self.mono()
        with self._lock:
            st.failures += 1
            st.consecutive_failures += 1
            st.failing = True
            st.last_error = msg
            st.last_error_at = self.clock()
            delay = min(self.BACKOFF_MAX_S, self.BACKOFF_BASE_S * 2 ** (st.consecutive_failures - 1))
            if isinstance(exc, RateLimited) and exc.retry_after:
                # Honour Retry-After (may be hours for a daily quota), capped at a day.
                delay = max(delay, min(self.DAY, exc.retry_after))
            st.backoff_until = now_m + delay
        log.warning("%s (backing off %.0f s)", msg, delay)

    def status(self) -> dict[str, dict]:
        now_m, now_w = self.mono(), self.clock()
        out = {}
        with self._lock:
            for p in self.providers:
                st = self._state[p.name]
                self._prune(st, now_w)
                reason = p.available()
                out[p.name] = {
                    "last_success": st.last_success,
                    "last_error": st.last_error if reason is None else reason,
                    "last_error_at": st.last_error_at,
                    "calls": st.calls,
                    "failures": st.failures,
                    "enabled": reason is None,
                    # reported as wall time for the UI
                    "backoff_until": now_w + (st.backoff_until - now_m) if st.backoff_until > now_m else None,
                    "daily_budget": p.daily_budget,
                    "used_24h": len(st.recent) if p.daily_budget else None,
                    "last_resort": p.last_resort,
                }
        return out
