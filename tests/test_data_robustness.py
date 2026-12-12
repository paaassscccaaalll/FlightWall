"""Robustness tests: queue fairness, clocks, quota persistence, SD wear, staleness, deadlines."""

import json
import threading
import time
from pathlib import Path

import pytest
import requests

from flightwall.config import Config
from flightwall.data import adsbdb as A, http as H, providers as P, stats as S, tracker as T, weather as W
from flightwall.data.adsbdb import AdsbdbClient
from flightwall.data.cache import PersistentCache
from flightwall.models import Aircraft, Flight

from _data_fakes import Clock, FakeResponse, FakeSession, load_fixture

REPO = Path(__file__).resolve().parent.parent
HOUR, DAY, YEAR = 3600.0, 86400.0, 365 * 86400.0


def clocks():
    """Independent wall and monotonic fake clocks."""
    return Clock(1_800_000_000.0), Clock(1000.0)


class Prov(P.PositionProvider):
    def __init__(self, name, result=None, budget=None, min_interval=0.0, last_resort=False):
        self.name = name
        self.result = result if result is not None else [Aircraft(hex="abc123", lat=47.45, lon=8.56)]
        self.daily_budget = budget
        self.min_interval_s = min_interval
        self.last_resort = last_resort
        self.calls = 0

    def fetch(self, lat, lon, radius_km):
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


# ------------------------------------------------- 1. adsbdb head-of-line blocking

def test_adsbdb_400_is_cached_negative(tmp_path):
    wall, mono = clocks()
    c = AdsbdbClient(tmp_path, session=FakeSession(
        lambda m, u, k: FakeResponse(400, {"response": "invalid callsign: ABCD"})), clock=wall, mono=mono)
    c.want(["ABCD"])
    c.process_one()
    assert "ABCD" in c.routes and c.route("ABCD") is None and not c._pending and c.failures == 0


def test_adsbdb_invalid_keys_never_queued(tmp_path):
    c = AdsbdbClient(tmp_path, session=FakeSession(lambda *a: AssertionError("no request")))
    c.want(["AB", "ABCDEFGHI", "SWR-1", "swr318", "", None], ["~abc123", "xyz", "4b18141", "4B1814"])
    assert list(c._pending) == [("aircraft", "4b1814")]


def test_adsbdb_failing_item_rotates_to_back(tmp_path):
    wall, mono = clocks()

    def h(m, url, k):
        if url.endswith("/BAD1"):
            return FakeResponse(503)
        return FakeResponse(404)

    c = AdsbdbClient(tmp_path, session=FakeSession(h), clock=wall, mono=mono)
    c.want(["BAD1", "GOOD1", "GOOD2"])
    c.process_one()                                   # BAD1 fails -> moved to the back
    assert list(c._pending)[0] == ("route", "GOOD1")
    c.process_one()
    c.process_one()
    assert "GOOD1" in c.routes and "GOOD2" in c.routes
    assert list(c._pending) == [("route", "BAD1")]


# ------------------------------------------------------- 2. monotonic vs wall clock

@pytest.mark.parametrize("jump", [-HOUR, YEAR])
def test_chain_pacing_and_backoff_ignore_wall_jumps(jump):
    wall, mono = clocks()
    a = Prov("a", P.ProviderError("down"))
    b = Prov("b")
    chain = P.ProviderChain([a, b], clock=wall, mono=mono)
    chain.fetch(1, 2, 3)                      # a fails -> 15 s backoff, b answers
    wall.advance(jump)
    mono.advance(5)
    chain.fetch(1, 2, 3)
    assert a.calls == 1                       # still backing off (monotonic)
    mono.advance(11)
    chain.fetch(1, 2, 3)
    assert a.calls == 2                       # backoff over, no matter what the wall clock did
    assert chain.status()["a"]["backoff_until"] is not None


def test_budget_after_wall_jumps():
    wall, mono = clocks()
    p = Prov("lol", budget=20)
    chain = P.ProviderChain([p], clock=wall, mono=mono)
    chain._pace_interval = lambda prov: 0
    for _ in range(19):
        chain.fetch(1, 2, 3)
        mono.advance(1)
        wall.advance(1)
    with pytest.raises(P.NothingDue):
        chain.fetch(1, 2, 3)
    wall.advance(-HOUR)                       # back 1 h: calls now "in the future" still count
    with pytest.raises(P.NothingDue):
        chain.fetch(1, 2, 3)
    wall.advance(HOUR + YEAR)                 # forward 1 year: old calls are gone
    assert chain.fetch(1, 2, 3)[0] == "lol"
    wall.advance(-YEAR)                       # back a year: entries > 1 day ahead are dropped
    assert chain.status()["lol"]["used_24h"] == 0


def test_cache_entries_with_wall_jumps():
    wall, mono = clocks()
    c = PersistentCache(None, clock=wall, mono=mono)
    c.set("k", 1, ttl=DAY)
    wall.advance(-HOUR)
    assert "k" in c                           # stored "in the future": kept, clamped to now
    wall.advance(DAY - 60)
    assert "k" in c                           # TTL now counts from the clamp
    wall.advance(120)
    assert "k" not in c                       # ... and expires: never frozen
    c.set("k2", 2, ttl=DAY)
    wall.advance(-YEAR)                       # clock a year behind: still only one TTL
    assert "k2" in c
    wall.advance(DAY + 1)
    assert "k2" not in c
    wall.advance(YEAR)
    c.set("k3", 3, ttl=DAY)
    wall.advance(YEAR)
    assert "k3" not in c


def test_cache_future_entries_kept_on_load(tmp_path):
    wall, mono = clocks()
    path = tmp_path / "c.json"
    c = PersistentCache(path, clock=wall, mono=mono)
    c.set("k", 1, ttl=DAY)
    c.flush()
    wall.advance(-3 * DAY)                    # reboot with the clock behind (no RTC yet)
    c2 = PersistentCache(path, clock=wall, mono=mono)
    assert c2.get("k") == 1


@pytest.mark.parametrize("jump", [-HOUR, YEAR])
def test_tracker_and_weather_ignore_wall_jumps(tmp_path, jump):
    wall, mono = clocks()
    p = Prov("fake", [Aircraft(hex="abc123", lat=47.47, lon=8.56, alt_ft=5000)])
    c = Config()
    c.location.lat, c.location.lon = 47.45, 8.56
    db = AdsbdbClient(tmp_path, session=FakeSession(lambda *a: FakeResponse(404)), clock=wall, mono=mono)
    t = T.Tracker(c, cache_dir=tmp_path, providers=[p], adsbdb=db, clock=wall, mono=mono)
    t.poll_once()
    wall.advance(jump)
    mono.advance(2)
    assert t.online and len(t.flights()) == 1

    svc = W.WeatherService(FakeSession(lambda *a: FakeResponse(200, load_fixture("openmeteo_zrh.json")["body"])),
                           clock=wall, mono=mono)
    w = svc.get(1, 2, block=True)
    wall.advance(jump)
    assert svc.get(1, 2, block=True) is w and len(svc.session.calls) == 1   # still fresh
    mono.advance(W.TTL_S + 1)
    svc.get(1, 2, block=True)
    assert len(svc.session.calls) == 2


def test_opensky_token_expiry_is_monotonic():
    wall, mono = clocks()
    n = {"tok": 0}

    def h(m, url, k):
        if m == "POST":
            n["tok"] += 1
            return FakeResponse(200, {"access_token": "t", "expires_in": 1800})
        return FakeResponse(200, {"time": 1, "states": []})

    p = P.OpenSkyProvider(FakeSession(h), "id", "secret", mono=mono)
    p.fetch(47, 8, 10)
    mono.advance(1000)
    p.fetch(47, 8, 10)
    assert n["tok"] == 1
    mono.advance(1000)
    p.fetch(47, 8, 10)
    assert n["tok"] == 2


# ------------------------------------------------------ 3. persisted daily quota

def test_quota_persisted_and_startup_wait(tmp_path):
    wall, mono = clocks()
    path = tmp_path / "q.json"
    lol = Prov("lol", budget=500)
    chain = P.ProviderChain([lol], clock=wall, mono=mono, state_path=path)
    pace = chain._pace_interval(lol)
    with pytest.raises(P.NothingDue):
        chain.fetch(1, 2, 3)                  # fresh start: wait one pacing interval
    mono.advance(pace)
    wall.advance(pace)
    chain.fetch(1, 2, 3)
    assert lol.calls == 1
    chain.maybe_save_state()
    assert not path.exists()                  # written rarely
    chain.save_state()
    saved = json.loads(path.read_text())
    assert len(saved["lol"]["recent"]) == 1 and saved["lol"]["last_call"] == wall.t

    lol2 = Prov("lol", budget=500)
    chain2 = P.ProviderChain([lol2], clock=wall, mono=Clock(5.0), state_path=path)
    assert chain2.status()["lol"]["used_24h"] == 1


def test_crash_loop_cannot_exceed_quota(tmp_path):
    wall = Clock()
    path = tmp_path / "q.json"
    total = 0
    for _ in range(300):                      # restart every 60 s for 5 hours
        mono = Clock(0.0)
        lol = Prov("lol", budget=500)
        chain = P.ProviderChain([lol, Prov("fi")], clock=wall, mono=mono, state_path=path)
        for _ in range(5):                    # 5 polls, 12 s apart
            chain.fetch(1, 2, 3)
            mono.advance(12)
            wall.advance(12)
        chain.save_state()                    # even with a save at every exit
        total += lol.calls
    assert total == 0


def test_quota_file_corrupt_is_ignored(tmp_path):
    path = tmp_path / "q.json"
    path.write_text("[1,2")
    chain = P.ProviderChain([Prov("lol", budget=500)], state_path=path)
    assert chain.status()["lol"]["used_24h"] == 0


# ------------------------------------------------------------------ 4. SD wear

def test_adsbdb_flush_hourly_and_expiry_not_dirty(tmp_path):
    wall, mono = clocks()
    c = AdsbdbClient(tmp_path, session=FakeSession(lambda *a: FakeResponse(404)), clock=wall, mono=mono)
    c.routes.set("ABCD1", None, ttl=10)
    mono.advance(30 * 60)
    assert not c.routes.maybe_flush()
    mono.advance(31 * 60)
    assert c.routes.maybe_flush()
    wall.advance(100)                         # entry expires
    c.route("ABCD1")
    assert "ABCD1" not in c.routes
    mono.advance(2 * HOUR)
    assert not c.routes.maybe_flush()         # expiry alone does not cause a write


def test_adsbdb_flush_not_under_condition_lock(tmp_path):
    c = AdsbdbClient(tmp_path, session=FakeSession(lambda *a: FakeResponse(404)), min_gap_s=0)
    held = []

    def spy():
        held.append(c._cv._is_owned())
        c._stop = True

    c._maybe_flush = spy
    c.want(["ABCD1"])
    th = threading.Thread(target=c._run)
    th.start()
    th.join(timeout=5)
    assert held and held[0] is False and not th.is_alive()


# -------------------------------------------------------- 5./6. online + staleness

def _tracker(tmp_path, providers, wall, mono, **loc):
    c = Config()
    c.location.lat, c.location.lon = 47.45, 8.56
    for k, v in loc.items():
        setattr(c.location, k, v)
    db = AdsbdbClient(tmp_path, session=FakeSession(lambda *a: FakeResponse(404)), clock=wall, mono=mono)
    return T.Tracker(c, cache_dir=tmp_path, providers=providers, adsbdb=db, clock=wall, mono=mono)


def test_online_window_covers_slowest_pacing(tmp_path):
    wall, mono = clocks()
    lol = Prov("lol", budget=500)
    t = _tracker(tmp_path, [lol], wall, mono)
    assert not t.online
    pace = t.chain._pace_interval(lol)
    mono.advance(pace)
    assert t.poll_once() and t.online
    assert t.online_window_s() >= pace + T.STALE_MARGIN_S
    mono.advance(pace)                         # next poll not due yet -> still online
    assert t.online
    mono.advance(t.online_window_s())
    assert not t.online


def test_stale_aircraft_and_horizon(tmp_path):
    wall, mono = clocks()
    lol = Prov("lol", [Aircraft(hex="abc123", lat=47.46, lon=8.56, alt_ft=5000, seen_s=50,
                                ground_speed_kt=20, track_deg=0)], budget=500)
    t = _tracker(tmp_path, [lol], wall, mono)
    pace = t.chain._pace_interval(lol)
    assert t.horizon_s() >= pace + T.STALE_MARGIN_S
    mono.advance(pace)
    t.poll_once()
    assert len(t.flights()) == 1
    mono.advance(t.horizon_s() - 50 - 1)       # seen_s + time since poll just inside
    assert len(t.flights()) == 1
    mono.advance(2)                            # ... and just outside
    assert t.flights() == []


def test_extrapolation_cap_matches_horizon(tmp_path):
    wall, mono = clocks()
    ac = Aircraft(hex="abc123", lat=47.0, lon=8.0, alt_ft=5000, ground_speed_kt=360, track_deg=0)
    far = T.extrapolate(ac, 10_000)
    assert T.geo.haversine_km(47, 8, far.lat, far.lon) == pytest.approx(666.72 * T.MAX_EXTRAPOLATE_S / 3600, rel=1e-3)
    assert T.MAX_EXTRAPOLATE_S >= T.KEEP_OFFLINE_S


def test_position_already_stale_at_fetch_dropped(tmp_path):
    wall, mono = clocks()
    p = Prov("fi", [Aircraft(hex="abc123", lat=47.46, lon=8.56, alt_ft=5000, seen_s=61)])
    t = _tracker(tmp_path, [p], wall, mono)
    t.poll_once()
    assert t.flights() == []


# -------------------------------------------------------------------- 7. stats

def _noon(wall):
    lt = time.localtime(wall.t)
    wall.t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 12, 0, 0, 0, 0, -1))


def _fl(hex_):
    return Flight(aircraft=Aircraft(hex=hex_, lat=47, lon=8, alt_ft=1000), distance_km=1, bearing_deg=0)


def test_stats_snapshot_rolls_over_without_polls(tmp_path):
    wall, mono = clocks()
    _noon(wall)
    s = S.DailyStats(None, clock=wall, mono=mono)
    s.update([_fl("a")])
    assert s.snapshot()["flights_today"] == 1
    wall.advance(DAY)
    snap = s.snapshot()
    assert snap["flights_today"] == 0 and snap["date"] == S._local_day(wall.t)


def test_stats_small_backward_step_keeps_day(tmp_path):
    wall, mono = clocks()
    lt = time.localtime(wall.t)
    wall.t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 20, 0, 0, 0, -1))
    s = S.DailyStats(None, clock=wall, mono=mono)
    s.update([_fl("a")])
    wall.advance(-HOUR)                        # back across midnight
    s.update([_fl("b")])
    assert s.snapshot()["flights_today"] == 2
    wall.advance(HOUR + YEAR)                  # big forward jump: new day
    assert s.snapshot()["flights_today"] == 0


def test_stats_future_file_kept_until_clock_catches_up(tmp_path):
    wall, mono = clocks()
    _noon(wall)
    path = tmp_path / "s.json"
    s = S.DailyStats(path, clock=wall, mono=mono)
    s.update([_fl("a"), _fl("b"), _fl("c")])
    s.save()
    future = path.read_text()
    # reboot with a clock 3 days behind (no RTC, NTP not synced yet)
    wall.advance(-3 * DAY)
    s2 = S.DailyStats(path, clock=wall, mono=mono)
    assert s2.snapshot()["flights_today"] == 0
    s2.update([_fl("x")])
    s2.save()
    assert path.read_text() == future          # not overwritten
    wall.advance(3 * DAY)                      # NTP sync
    snap = s2.snapshot()
    assert snap["flights_today"] == 3          # loaded on reaching that day
    s2.update([_fl("d")])
    s2.save()
    assert json.loads(path.read_text())["day"] == S._local_day(wall.t)


@pytest.mark.parametrize("content", [
    '{"day": 5}', '{"day": "x"}', '[]', '{"day": "%s", "seen": [1, 2]}',
    '{"day": "%s", "airlines": {"SWR": "oops"}}', '{"day": "%s", "highest": {"alt_ft": "high"}}',
])
def test_stats_bad_shape_falls_back(tmp_path, content):
    wall, mono = clocks()
    path = tmp_path / "s.json"
    path.write_text(content.replace("%s", S._local_day(wall.t)))
    s = S.DailyStats(path, clock=wall, mono=mono)
    assert s.snapshot()["flights_today"] == 0
    s.update([_fl("a")])
    assert s.snapshot()["flights_today"] == 1


# ------------------------------------------------------------- 8. HTTP deadline

class TrickleResponse:
    status_code = 200
    headers: dict = {}

    def __init__(self, chunks, tick):
        self.chunks, self.tick, self.closed = chunks, tick, False

    def iter_content(self, chunk_size=1):
        for c in self.chunks:
            self.tick()
            yield c

    def close(self):
        self.closed = True

    def json(self):
        return json.loads(self._content)


def test_http_deadline_aborts_slow_trickle(monkeypatch):
    now = {"t": 0.0}
    monkeypatch.setattr(H.time, "monotonic", lambda: now["t"])

    def tick():
        now["t"] += 3.0                         # one byte every 3 s

    r = TrickleResponse([b"x"] * 100, tick)
    with pytest.raises(requests.Timeout):
        H.fetch(FakeSession(lambda *a: r), "GET", "http://x", deadline_s=20)
    assert r.closed

    ok = TrickleResponse([b'{"a":', b"1}"], tick)
    assert H.fetch(FakeSession(lambda *a: ok), "GET", "http://x", deadline_s=20).json() == {"a": 1}


def test_http_body_size_cap():
    r = TrickleResponse([b"x" * 1000] * 10, lambda: None)
    with pytest.raises(H.ResponseTooLarge):          # a RequestException subclass
        H.fetch(FakeSession(lambda *a: r), "GET", "http://x", max_bytes=5000)
    assert issubclass(H.ResponseTooLarge, requests.RequestException)


def test_http_passes_stream_and_timeout():
    s = FakeSession(lambda *a: FakeResponse(200, {}))
    H.fetch(s, "GET", "http://x")
    assert s.calls[0][2]["stream"] is True and s.calls[0][2]["timeout"] == H.TIMEOUT


def test_provider_deadline_maps_to_provider_error(monkeypatch):
    now = {"t": 0.0}
    monkeypatch.setattr(H.time, "monotonic", lambda: now["t"])
    r = TrickleResponse([b"x"] * 100, lambda: now.__setitem__("t", now["t"] + 5))
    with pytest.raises(P.ProviderError, match="Timeout"):
        P.AdsbFiProvider(FakeSession(lambda *a: r)).fetch(1, 2, 3)


# ---------------------------------------------------------------- 9. User-Agent

def test_tools_use_shared_user_agent():
    for f in ("tools/record_fixtures.py", "tools/build_airports.py"):
        src = (REPO / f).read_text(encoding="utf-8")
        assert "from flightwall.data.http import USER_AGENT" in src
    assert "github.com/flightwall" not in (REPO / "tools/record_fixtures.py").read_text(encoding="utf-8")
    assert "@" not in H.USER_AGENT


# ------------------------------------------------- 10. anonymous OpenSky last resort

def test_build_providers_opensky_anonymous_by_default():
    cfg = Config()
    os_ = [p for p in P.build_providers(cfg, FakeSession(lambda *a: None)) if p.name == "opensky"][0]
    assert os_.available() is None and os_.last_resort and os_.daily_budget == P.OpenSkyProvider.ANON_DAILY
    cfg.data.opensky.client_id, cfg.data.opensky.client_secret = "id", "secret"
    os_ = [p for p in P.build_providers(cfg, FakeSession(lambda *a: None)) if p.name == "opensky"][0]
    assert not os_.last_resort and os_.daily_budget == P.OpenSkyProvider.AUTH_DAILY


def test_anonymous_opensky_only_when_keyless_providers_fail():
    wall, mono = clocks()
    fi = Prov("fi", min_interval=2.0)
    lol = Prov("lol", budget=500)
    sky = Prov("sky", budget=400, last_resort=True)
    chain = P.ProviderChain([sky, fi, lol], clock=wall, mono=mono)   # even if listed first
    for _ in range(50):
        chain.fetch(1, 2, 3)
        mono.advance(12)
        wall.advance(12)
    assert sky.calls == 0                     # regular providers fine

    fi.result = P.ProviderError("down")      # adsb.fi down, adsb.lol only pacing: still no OpenSky
    for _ in range(5):
        try:
            chain.fetch(1, 2, 3)
        except P.ProviderError:
            pass
        mono.advance(12)
        wall.advance(12)
    assert sky.calls == 0

    lol.result = P.RateLimited("429", retry_after=DAY)   # adsb.lol fails too -> last resort
    used = []
    for _ in range(int(DAY / 12)):
        try:
            used.append(chain.fetch(1, 2, 3)[0])
        except P.ProviderError:
            pass
        mono.advance(12)
        wall.advance(12)
    assert 0 < sky.calls <= 400 * 0.95
    assert sky.calls >= 300                   # paced over the day (~1 per 240 s)


def test_http_no_redirects_with_credentials():
    s = FakeSession(lambda *a: FakeResponse(200, {}))
    H.fetch(s, "GET", "http://x", headers={"X-Access-Token": "t"})
    H.fetch(s, "GET", "http://x", headers={"x-api-key": "k"})
    H.fetch(s, "GET", "http://x", headers={"Authorization": "Bearer t"})
    H.fetch(s, "GET", "http://x", headers={"Accept": "a"})
    assert [c[2].get("allow_redirects") for c in s.calls] == [False, False, False, None]


def test_provider_redirect_with_key_is_error():
    s = FakeSession(lambda *a: FakeResponse(301, headers={"Location": "https://evil.example/"}))
    with pytest.raises(P.ProviderError, match="301"):
        P.AdsbLolProvider(s, api_key="k").fetch(1, 2, 3)
    assert s.calls[0][2]["allow_redirects"] is False
