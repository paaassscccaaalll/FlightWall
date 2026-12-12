import time

import pytest
import requests

from flightwall.config import Config
from flightwall.data import stats as S, weather as W
from flightwall.data.fixture import FixtureTracker
from flightwall.models import Aircraft, Airline, Airport, Flight, Route

from _data_fakes import Clock, FakeResponse, FakeSession, load_fixture


def fl(hex_, alt=10000, gs=300, dist=5.0, callsign=None, route=None, ground=False):
    return Flight(aircraft=Aircraft(hex=hex_, lat=47, lon=8, alt_ft=alt, ground_speed_kt=gs,
                                    callsign=callsign, on_ground=ground),
                  distance_km=dist, bearing_deg=0, route=route)


def _noon(clock):
    # align the fake clock to local noon so "+ hours" stays on the same day
    lt = time.localtime(clock.t)
    clock.t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 12, 0, 0, 0, 0, -1))


# --------------------------------------------------------------------- stats

def test_stats_records_and_airline(tmp_path):
    clock = Clock()
    _noon(clock)
    s = S.DailyStats(tmp_path / "s.json", clock=clock, mono=clock)
    lhr = Route(callsign="SWR318", airline=Airline(icao="SWR", callsign="SWISS"),
                origin=Airport(icao="LSZH", iata="ZRH", lat=47.46, lon=8.55),
                destination=Airport(icao="EGLL", iata="LHR", lat=51.47, lon=-0.46))
    s.update([fl("a", alt=37000, gs=450, dist=3, callsign="SWR318", route=lhr),
              fl("b", alt=12000, gs=500, dist=12, callsign="SWR1"),
              fl("c", alt=5000, gs=200, dist=1, callsign="EZY1"),
              fl("g", alt=None, gs=10, dist=0.5, ground=True)])
    s.update([fl("a", alt=38000, gs=450, dist=3, callsign="SWR318")])   # same hex again
    snap = s.snapshot()
    assert snap["flights_today"] == 3
    assert snap["highest"]["alt_ft"] == 38000 and snap["highest"]["callsign"] == "SWR318"
    assert snap["fastest"]["callsign"] == "SWR1" and snap["furthest"]["distance_km"] == 12
    assert snap["most_common_airline"]["icao"] == "SWR" and snap["most_common_airline"]["count"] == 2
    assert snap["most_common_airline"]["name"] == "Swiss International Air Lines"
    assert snap["longest_route"]["destination"] == "LHR"


def test_stats_persist_restore_and_rollover(tmp_path):
    clock = Clock()
    _noon(clock)
    path = tmp_path / "s.json"
    s = S.DailyStats(path, clock=clock, mono=clock)
    s.update([fl("a"), fl("b")])
    s.maybe_save()
    assert not path.exists()                      # not yet: at most every 10 min
    clock.advance(601)
    s.maybe_save()
    assert path.exists()
    clock.advance(3600)
    assert S.DailyStats(path, clock=clock, mono=clock).snapshot()["flights_today"] == 2   # same day: restored
    clock.advance(24 * 3600)
    assert S.DailyStats(path, clock=clock, mono=clock).snapshot()["flights_today"] == 0   # next day: fresh
    s.update([fl("z")])                           # running instance rolls over at midnight
    snap = s.snapshot()
    assert snap["flights_today"] == 1 and snap["highest"]["hex"] == "z"


# ------------------------------------------------------------------- weather

def test_parse_open_meteo_fixtures():
    w = W.parse_open_meteo(load_fixture("openmeteo_zrh.json")["body"], 1.0)
    assert w.utc_offset_seconds == 3600 and w.timezone == "Europe/Zurich" and w.fetched_at == 1.0
    assert isinstance(w.temp_c, float) and w.description != "?"
    ny = W.parse_open_meteo(load_fixture("openmeteo_jfk.json")["body"])
    assert ny.utc_offset_seconds in (-18000, -14400)
    assert W.parse_open_meteo({"nope": 1}) is None


def test_describe():
    assert W.describe(0, True) == "Sunny" and W.describe(0, False) == "Clear"
    assert W.describe(63) == "Rain" and W.describe(1234) == "?" and W.describe(None) == "?"
    assert max(len(t) for pair in W._WMO.values() for t in pair) <= 14   # fits the panel


def test_weather_service_cache_and_never_raises():
    clock = Clock()
    body = load_fixture("openmeteo_zrh.json")["body"]
    answers = []

    def h(method, url, kw):
        assert kw["params"]["timezone"] == "auto"
        return answers.pop(0) if answers else FakeResponse(200, body)

    sess = FakeSession(h)
    svc = W.WeatherService(sess, clock=clock, mono=clock)
    w = svc.get(47.4512, 8.5598, block=True)
    assert w is not None and len(sess.calls) == 1
    assert svc.get(47.452, 8.56, block=True) is w and len(sess.calls) == 1   # same ~1 km cell, cached
    clock.advance(W.TTL_S + 1)
    answers.append(requests.ConnectionError("offline"))
    assert svc.get(47.45, 8.56, block=True) is w        # refresh failed -> stale value still served
    assert len(sess.calls) == 2
    assert svc.get(47.45, 8.56, block=True) is w and len(sess.calls) == 2    # no hammering after failure
    clock.advance(W.STALE_OK_S)
    answers.extend([FakeResponse(500)])
    assert svc.get(47.45, 8.56, block=True) is None     # too old now and refresh failed
    assert svc.get("bad", None) is None                 # garbage input: None, no exception


def test_weather_non_blocking_background_fetch():
    body = load_fixture("openmeteo_zrh.json")["body"]
    svc = W.WeatherService(FakeSession(lambda *a: FakeResponse(200, body)))
    first = svc.get(10, 10)
    deadline = time.time() + 5
    w = first
    while w is None and time.time() < deadline:
        time.sleep(0.01)
        w = svc.get(10, 10)
    assert w is not None


# ------------------------------------------------------------------- fixture

def test_fixture_tracker_offline(monkeypatch):
    def no_network(*a, **k):
        raise AssertionError("FixtureTracker must not use the network")
    monkeypatch.setattr(requests.Session, "request", no_network)

    clock = Clock()
    c = Config()
    c.location.lat, c.location.lon, c.location.radius_km = 47.45, 8.56, 20
    t = FixtureTracker(c, clock=clock, mono=clock)
    t.start()
    fl1 = t.flights()
    assert len(fl1) >= 5 and t.online
    assert fl1 == sorted(fl1, key=lambda f: f.distance_km)
    assert any(f.route and f.route.origin and f.route.destination for f in fl1)
    assert any(f.info and f.info.registration for f in fl1)
    tags = {tag for f in fl1 for tag in f.tags}
    assert {"emergency", "military", "helicopter", "rare"} <= tags
    # positions move between calls (dead reckoning) ...
    clock.advance(3)
    moved = {f.aircraft.hex: f.aircraft.lat for f in t.flights()}
    assert any(abs(moved[f.aircraft.hex] - f.aircraft.lat) > 1e-5 for f in fl1 if f.aircraft.hex in moved)
    # ... and snapshots cycle
    for _ in range(20):
        clock.advance(12)
        assert t.flights()
    assert t.stats()["flights_today"] >= len(fl1)
    assert t.provider_status()["fixture"]["calls"] > 5 and t.errors() == []


def test_fixture_tracker_follows_home():
    c = Config()
    c.location.lat, c.location.lon = 40.64, -73.78     # New York
    t = FixtureTracker(c, clock=Clock(), mono=Clock())
    fl = t.flights()
    assert fl and all(f.distance_km <= c.location.radius_km for f in fl)
    assert any(f.route and f.route.destination for f in fl)   # routes kept despite shift
    c2 = Config()
    t.update_config(c2)
    assert t.flights()
