import pytest
import requests

from flightwall.config import Config
from flightwall.data import providers as P
from flightwall.models import Aircraft

from _data_fakes import Clock, FakeResponse, FakeSession, load_fixture


# ------------------------------------------------------------------ parsing

@pytest.mark.parametrize("name", ["positions/adsblol_zrh_0.json", "positions/adsbfi_zrh_0.json"])
def test_parse_recorded_readsb(name):
    data = load_fixture(name)
    acs = P.parse_readsb(data, "x")
    assert len(acs) > 5
    for a in acs:
        assert a.hex == a.hex.lower() and a.hex
        assert -90 <= a.lat <= 90 and -180 <= a.lon <= 180
        assert a.callsign is None or (a.callsign == a.callsign.strip() and a.callsign)
        assert a.source == "x"
        assert a.on_ground or a.alt_ft is None or isinstance(a.alt_ft, int)


def test_parse_readsb_fields_and_normalisation():
    data = {"ac": [
        {"hex": "4B1814", "flight": "SWR318  ", "r": "HB-JDC", "t": "A20N", "alt_baro": 12000, "gs": 300.5,
         "track": 90.1, "baro_rate": -640, "squawk": "1000", "category": "A3", "lat": 47.5, "lon": 8.5,
         "seen_pos": 1.5, "dbFlags": 0},
        {"hex": "abcdef", "alt_baro": "ground", "lat": 47.45, "lon": 8.56, "flight": "   "},
        {"hex": "aabbcc", "category": "C2", "alt_baro": 1400, "lat": 47.45, "lon": 8.56},
        {"hex": "ae1234", "alt_baro": 20000, "lat": 47.0, "lon": 8.0, "dbFlags": 1, "geom_rate": 500},
        {"hex": "~2d0001", "lat": 47.1, "lon": 8.1},
        {"hex": "nopos"},
        {"hex": "badpos", "lat": "x", "lon": 8},
        {"hex": "lp", "lastPosition": {"lat": 46.0, "lon": 7.0, "seen_pos": 30.0}},
        "garbage",
    ]}
    acs = {a.hex: a for a in P.parse_readsb(data, "adsblol")}
    a = acs["4b1814"]
    assert (a.callsign, a.registration, a.type_code, a.alt_ft) == ("SWR318", "HB-JDC", "A20N", 12000)
    assert a.ground_speed_kt == 300.5 and a.track_deg == 90.1 and a.vertical_rate_fpm == -640
    assert a.squawk == "1000" and a.category == "A3" and not a.is_military and a.seen_s == 1.5
    g = acs["abcdef"]
    assert g.on_ground and g.alt_ft is None and g.callsign is None and g.ground_speed_kt is None
    assert acs["aabbcc"].on_ground  # service vehicle
    m = acs["ae1234"]
    assert m.is_military and m.vertical_rate_fpm == 500 and m.registration is None and m.squawk is None
    assert "~2d0001" in acs
    assert "nopos" not in acs and "badpos" not in acs
    assert acs["lp"].lat == 46.0 and acs["lp"].seen_s == 30.0


def test_parse_readsb_legacy_and_errors():
    assert len(P.parse_readsb({"aircraft": [{"hex": "a", "lat": 1, "lon": 2}]}, "x")) == 1
    assert P.parse_readsb({"ac": []}, "x") == []
    with pytest.raises(P.ProviderError):
        P.parse_readsb({"message": "Missing or invalid API key"}, "x")
    with pytest.raises(P.ProviderError):
        P.parse_readsb("nope", "x")


def test_parse_opensky_fixture_and_units():
    acs = P.parse_opensky(load_fixture("positions/opensky_zrh_0.json"))
    assert len(acs) > 5
    data = {"time": 1000, "states": [
        ["4b1814", "SWR318  ", "Switzerland", 995, 999, 8.5, 47.5, 3048.0, False, 100.0, 90.0, 5.08, None,
         3100.0, "7700", False, 0, 4],
        ["4b0001", "", "Switzerland", 990, 999, 8.55, 47.45, None, True, 5.0, 10.0, None, None, None, None,
         False, 0, 17],
        ["4b0002", None, "X", None, 999, None, None, None, False, None, None, None, None, None, None, False, 0],
    ]}
    a, g = P.parse_opensky(data)
    assert a.alt_ft == 10000 and round(a.ground_speed_kt) == 194 and a.vertical_rate_fpm == 1000
    assert a.squawk == "7700" and a.category == "A3" and a.seen_s == 5 and a.callsign == "SWR318"
    assert g.on_ground and g.alt_ft is None and g.callsign is None and g.category == "C2"


# ----------------------------------------------------------------- providers

def _readsb_ok(method, url, kw):
    return FakeResponse(200, {"ac": [{"hex": "abc123", "lat": 47.4, "lon": 8.5, "alt_baro": 5000}]})


def test_adsbfi_and_adsblol_urls():
    s = FakeSession(_readsb_ok)
    assert P.AdsbFiProvider(s).fetch(47.45, 8.56, 25)[0].hex == "abc123"
    assert s.calls[-1][1] == "https://opendata.adsb.fi/api/v3/lat/47.4500/lon/8.5600/dist/14"
    P.AdsbLolProvider(s, api_key="k").fetch(47.45, 8.56, 1)
    assert s.calls[-1][1].endswith("/v2/point/47.4500/8.5600/1")
    assert s.calls[-1][2]["headers"] == {"x-api-key": "k"}
    assert P.AdsbLolProvider(s).daily_budget == 500


def test_airplaneslive_needs_key():
    s = FakeSession(_readsb_ok)
    p = P.AirplanesLiveProvider(s)
    assert p.available()
    with pytest.raises(P.NotConfigured):
        p.fetch(1, 2, 3)
    assert not s.calls
    P.AirplanesLiveProvider(s, api_key="k").fetch(1, 2, 3)
    assert s.calls[-1][2]["headers"] == {"X-API-Key": "k"}


def test_http_errors_mapped():
    def h(method, url, kw):
        return {"a": FakeResponse(403, text="Missing or invalid API key"),
                "b": FakeResponse(429, headers={"Retry-After": "120"}),
                "c": FakeResponse(500),
                "d": requests.ConnectionError("boom"),
                "e": FakeResponse(200, None, text="<html>")}[url.split("/")[2][0]]
    for host, exc in (("a", P.ProviderError), ("b", P.RateLimited), ("c", P.ProviderError),
                      ("d", P.ProviderError), ("e", P.ProviderError)):
        p = P.AdsbFiProvider(FakeSession(h))
        p.base_url = f"https://{host}.test"
        with pytest.raises(exc) as ei:
            p.fetch(1, 2, 3)
        if host == "b":
            assert ei.value.retry_after == 120


def test_opensky_oauth_flow_and_refresh_on_401():
    state = {"tokens": 0, "states": 0}

    def h(method, url, kw):
        if method == "POST":
            state["tokens"] += 1
            assert kw["data"]["grant_type"] == "client_credentials"
            return FakeResponse(200, {"access_token": f"t{state['tokens']}", "expires_in": 1800})
        state["states"] += 1
        assert kw["params"]["extended"] == 1
        if kw["headers"]["Authorization"] == "Bearer t1":
            return FakeResponse(401)
        return FakeResponse(200, {"time": 1, "states": []})

    anon = P.OpenSkyProvider(FakeSession(h))       # no creds -> anonymous last resort
    assert anon.available() is None and anon.last_resort and anon.daily_budget == 400
    assert P.OpenSkyProvider(FakeSession(h), allow_anonymous=False).available()
    p = P.OpenSkyProvider(FakeSession(h), "id", "secret")
    assert p.fetch(47.45, 8.56, 20) == []
    assert state == {"tokens": 2, "states": 2}


def test_build_providers_order_and_unknown():
    cfg = Config()
    cfg.data.position_providers = ["adsblol", "bogus", "opensky", "adsbfi"]
    names = [p.name for p in P.build_providers(cfg, FakeSession(_readsb_ok))]
    assert names == ["adsblol", "opensky", "adsbfi"]


# --------------------------------------------------------------------- chain

class FakeProvider(P.PositionProvider):
    def __init__(self, name, results, budget=None):
        self.name = name
        self.results = list(results)
        self.daily_budget = budget
        self.min_interval_s = 0.0
        self.calls = 0

    def fetch(self, lat, lon, radius_km):
        self.calls += 1
        r = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(r, Exception):
            raise r
        return r


AC = [Aircraft(hex="abc", lat=1, lon=2)]


def test_failover_backoff_and_recovery():
    clock = Clock()
    a = FakeProvider("a", [P.ProviderError("a down"), P.ProviderError("a down"), AC])
    b = FakeProvider("b", [AC])
    chain = P.ProviderChain([a, b], clock=clock, mono=clock)
    assert chain.fetch(1, 2, 3) == ("b", AC)          # a fails -> b
    clock.advance(5)
    assert chain.fetch(1, 2, 3) == ("b", AC)          # a backing off (15 s), not called
    assert a.calls == 1
    clock.advance(11)
    assert chain.fetch(1, 2, 3) == ("b", AC)          # a fails again -> 30 s backoff
    assert a.calls == 2
    clock.advance(31)
    assert chain.fetch(1, 2, 3) == ("a", AC)          # recovered
    st = chain.status()
    assert st["a"]["failures"] == 2 and st["a"]["calls"] == 3 and st["a"]["last_success"] == clock.t
    assert st["a"]["last_error"] == "a down" and st["b"]["failures"] == 0


def test_all_failed_and_nothing_due():
    clock = Clock()
    a = FakeProvider("a", [P.ProviderError("x")])
    chain = P.ProviderChain([a], clock=clock, mono=clock)
    with pytest.raises(P.AllProvidersFailed):
        chain.fetch(1, 2, 3)
    with pytest.raises(P.NothingDue):
        chain.fetch(1, 2, 3)


def test_unexpected_exception_is_contained():
    chain = P.ProviderChain([FakeProvider("a", [KeyError("bug")]), FakeProvider("b", [AC])], clock=Clock(), mono=Clock())
    assert chain.fetch(1, 2, 3)[0] == "b"
    assert "KeyError" in chain.status()["a"]["last_error"]


def test_retry_after_honoured():
    clock = Clock()
    a = FakeProvider("a", [P.RateLimited("429", retry_after=3600), AC])
    chain = P.ProviderChain([a], clock=clock, mono=clock)
    with pytest.raises(P.AllProvidersFailed):
        chain.fetch(1, 2, 3)
    clock.advance(3000)
    with pytest.raises(P.NothingDue):
        chain.fetch(1, 2, 3)
    clock.advance(601)
    assert chain.fetch(1, 2, 3)[0] == "a"


def test_budget_pacing_spreads_quota():
    clock = Clock()
    limited = FakeProvider("lol", [AC], budget=500)
    free = FakeProvider("fi", [AC])
    chain = P.ProviderChain([limited, free], clock=clock, mono=clock)
    used = []
    for _ in range(100):          # 100 polls at 12 s = 20 min
        used.append(chain.fetch(1, 2, 3)[0])
        clock.advance(12)
    # 500/day*0.9 -> one call per ~192 s -> about 7 calls in 20 min
    assert 5 <= used.count("lol") <= 8
    assert used.count("fi") == 100 - used.count("lol")


def test_budget_daily_cap():
    clock = Clock()
    p = FakeProvider("lol", [AC], budget=20)
    p.min_interval_s = 0
    chain = P.ProviderChain([p], clock=clock, mono=clock)
    chain._pace_interval = lambda prov: 0  # disable pacing, test the hard cap only
    n = 0
    for _ in range(50):
        try:
            chain.fetch(1, 2, 3)
            n += 1
        except P.NothingDue:
            pass
        clock.advance(1)
    assert n == 19  # 95 % of 20
    clock.advance(86400)
    chain.fetch(1, 2, 3)


def test_disabled_provider_skipped():
    s = FakeSession(_readsb_ok)
    chain = P.ProviderChain([P.AirplanesLiveProvider(s), P.AdsbFiProvider(s)], clock=Clock(), mono=Clock())
    assert chain.fetch(1, 2, 3)[0] == "adsbfi"
    st = chain.status()["airplaneslive"]
    assert st["enabled"] is False and st["calls"] == 0 and "key" in st["last_error"]
