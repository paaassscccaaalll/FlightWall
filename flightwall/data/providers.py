"""Live position providers and the failover chain.

Every provider turns its source format into models.Aircraft. Three sources
speak the readsb/ADSBexchange "v2" JSON format ({"ac": [...]}) and share
parse_readsb(); OpenSky has its own array format.

Quotas (verified 2026-12, see docs/DATA_SOURCES.md):
  adsbfi        keyless, 1 request/s, personal non-commercial use, attribution
  adsblol       keyless 500 requests/day per IP (free keys: 1,000 or 7,200/day)
  airplaneslive paid API key required since 2025/26 (403 without one)
  opensky       anonymous 400 credits/day, OAuth2 client 4,000/day; 1 credit per
                small bbox query. Only used here when credentials are configured.

ProviderChain tries the providers in the configured order, skips ones that are
backing off after errors or that would exceed their daily budget, and paces
budget-limited providers so a day's quota lasts the whole day.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from typing import Any, Callable, Iterable

import requests

from ..models import Aircraft
from . import geo
from .http import TIMEOUT, new_session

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
    if alt_ft is None and not on_ground:
        alt_ft = _int(a.get("alt_geom"))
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
        if alt_m is None:
            alt_m = _num(s[13])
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
    #: paces requests so the quota spreads over 24 h.
    daily_budget: int | None = None
    #: Minimum seconds between two requests regardless of budget.
    min_interval_s: float = 1.0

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
            r = self.session.get(url, timeout=TIMEOUT, **kw)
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
    """OpenSky Network /states/all with OAuth2 client credentials.

    Never required: without credentials the provider reports itself as not
    configured (anonymous access exists, 400 credits/day, but is not used).
    """

    name = "opensky"
    base_url = "https://opensky-network.org/api"
    token_url = "https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token"
    daily_budget = 4000  # standard user, 1 credit per bbox <= 25 sq deg

    def __init__(self, session=None, client_id: str = "", client_secret: str = "", allow_anonymous: bool = False):
        super().__init__(session)
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.allow_anonymous = allow_anonymous
        self._token: str | None = None
        self._token_exp = 0.0
        if not self.client_id and allow_anonymous:
            self.daily_budget = 400

    def available(self):
        if self.client_id and self.client_secret:
            return None
        return None if self.allow_anonymous else "no OpenSky client id/secret configured"

    def _get_token(self, force: bool = False) -> str | None:
        if not (self.client_id and self.client_secret):
            return None
        if not force and self._token and time.time() < self._token_exp:
            return self._token
        try:
            r = self.session.post(self.token_url, data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            }, timeout=TIMEOUT)
        except requests.RequestException as e:
            raise ProviderError(f"opensky: token request failed ({type(e).__name__})") from e
        if r.status_code != 200:
            raise ProviderError(f"opensky: login failed (HTTP {r.status_code}), check client id/secret")
        try:
            j = r.json()
            self._token = j["access_token"]
            # tokens live 30 min; refresh a minute early
            self._token_exp = time.time() + max(60.0, float(j.get("expires_in", 1800)) - 60)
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
            out.append(OpenSkyProvider(session, os_cfg.client_id, os_cfg.client_secret))
        elif name in PROVIDER_CLASSES:
            out.append(PROVIDER_CLASSES[name](session, api_key=keys.get(name, "")))
        else:
            log.warning("unknown position provider %r in config; ignored", name)
    return out


# ----------------------------------------------------------------------- chain

class _State:
    __slots__ = ("last_success", "last_error", "last_error_at", "calls", "failures",
                 "consecutive_failures", "backoff_until", "recent", "last_call")

    def __init__(self):
        self.last_success: float | None = None
        self.last_error: str | None = None
        self.last_error_at: float | None = None
        self.calls = 0
        self.failures = 0
        self.consecutive_failures = 0
        self.backoff_until = 0.0
        self.recent: deque[float] = deque()  # request times within the last 24 h
        self.last_call = 0.0


class AllProvidersFailed(ProviderError):
    pass


class NothingDue(ProviderError):
    """Every provider is pacing/backing off right now; not an error, try later."""


class ProviderChain:
    """Failover across providers with exponential backoff and quota pacing."""

    BACKOFF_BASE_S = 15.0
    BACKOFF_MAX_S = 600.0
    DAY = 86400.0

    def __init__(self, providers: Iterable[PositionProvider], clock: Callable[[], float] = time.time):
        self.providers = list(providers)
        self.clock = clock
        self._lock = threading.Lock()
        self._state: dict[str, _State] = {p.name: _State() for p in self.providers}

    def adopt_state(self, other: "ProviderChain") -> None:
        """Keep counters/backoff of providers that survive a config change."""
        for name, st in other._state.items():
            if name in self._state:
                self._state[name] = st

    # pacing ---------------------------------------------------------------
    def _pace_interval(self, p: PositionProvider) -> float:
        if p.daily_budget:
            # Spread the daily quota evenly, keeping 10 % in reserve.
            return max(p.min_interval_s, self.DAY / (p.daily_budget * 0.9))
        return p.min_interval_s

    def _due(self, p: PositionProvider, st: _State, now: float) -> bool:
        if now < st.backoff_until:
            return False
        if now - st.last_call < self._pace_interval(p):
            return False
        if p.daily_budget:
            while st.recent and now - st.recent[0] > self.DAY:
                st.recent.popleft()
            if len(st.recent) >= p.daily_budget * 0.95:
                return False
        return True

    # main ------------------------------------------------------------------
    def fetch(self, lat: float, lon: float, radius_km: float) -> tuple[str, list[Aircraft]]:
        """Return (provider_name, aircraft) from the first provider that works.

        Raises NothingDue if no provider may be called right now, or
        AllProvidersFailed with the collected error messages.
        """
        errors: list[str] = []
        tried = False
        for p in self.providers:
            st = self._state[p.name]
            now = self.clock()
            if p.available() is not None:
                continue
            with self._lock:
                if not self._due(p, st, now):
                    continue
                st.calls += 1
                st.last_call = now
                if p.daily_budget:
                    st.recent.append(now)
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
            return p.name, result
        if not tried:
            raise NothingDue("no provider due")
        raise AllProvidersFailed("; ".join(errors) or "no usable position provider")

    def _failed(self, p: PositionProvider, st: _State, msg: str, exc: Exception) -> None:
        now = self.clock()
        with self._lock:
            st.failures += 1
            st.consecutive_failures += 1
            st.last_error = msg
            st.last_error_at = now
            delay = min(self.BACKOFF_MAX_S, self.BACKOFF_BASE_S * 2 ** (st.consecutive_failures - 1))
            if isinstance(exc, RateLimited) and exc.retry_after:
                # Honour Retry-After (may be hours for a daily quota), capped at a day.
                delay = max(delay, min(self.DAY, exc.retry_after))
            st.backoff_until = now + delay
        log.warning("%s (backing off %.0f s)", msg, delay)

    def status(self) -> dict[str, dict]:
        now = self.clock()
        out = {}
        with self._lock:
            for p in self.providers:
                st = self._state[p.name]
                while st.recent and now - st.recent[0] > self.DAY:
                    st.recent.popleft()
                reason = p.available()
                out[p.name] = {
                    "last_success": st.last_success,
                    "last_error": st.last_error if reason is None else reason,
                    "last_error_at": st.last_error_at,
                    "calls": st.calls,
                    "failures": st.failures,
                    "enabled": reason is None,
                    "backoff_until": st.backoff_until if st.backoff_until > now else None,
                    "daily_budget": p.daily_budget,
                    "used_24h": len(st.recent) if p.daily_budget else None,
                }
        return out
