import pytest

from flightwall.config import Config
from flightwall.data import geo, providers as P, tracker as T
from flightwall.data.adsbdb import AdsbdbClient
from flightwall.models import Aircraft, Airline, Airport, Route

from _data_fakes import Clock, FakeResponse, FakeSession

HOME = (47.45, 8.56)


def ac(hex_="abc123", dlat=0.05, dlon=0.0, **kw):
    kw.setdefault("alt_ft", 5000)
    return Aircraft(hex=hex_, lat=HOME[0] + dlat, lon=HOME[1] + dlon, **kw)


def cfg(**loc):
    c = Config()
    c.location.lat, c.location.lon = HOME
    for k, v in loc.items():
        setattr(c.location, k, v)
    return c


# ---------------------------------------------------------------- geo helpers

def test_geo():
    assert geo.haversine_km(47.458, 8.548, 51.47, -0.4619) == pytest.approx(788, abs=5)
    assert geo.bearing_deg(0, 0, 1, 0) == pytest.approx(0)
    assert geo.bearing_deg(0, 0, 0, 1) == pytest.approx(90)
    lat, lon = geo.destination(47.0, 8.0, 90, 10)
    assert geo.haversine_km(47, 8, lat, lon) == pytest.approx(10, rel=1e-6)


# ----------------------------------------------------------------- filtering

def test_filter_rules():
    loc = cfg(radius_km=10, alt_min_ft=1000, alt_max_ft=30000).location
    assert T.passes_filter(ac(alt_ft=5000), 5, loc)
    assert not T.passes_filter(ac(alt_ft=5000), 11, loc)            # outside radius
    assert not T.passes_filter(ac(alt_ft=500), 5, loc)              # too low
    assert not T.passes_filter(ac(alt_ft=35000), 5, loc)            # too high
    assert not T.passes_filter(ac(alt_ft=None), 5, loc)             # unknown alt, min > 0
    assert not T.passes_filter(ac(alt_ft=5000, seen_s=120), 5, loc)  # stale position
    assert not T.passes_filter(ac(alt_ft=None, on_ground=True), 5, loc)
    loc.hide_ground = False
    assert T.passes_filter(ac(alt_ft=None, on_ground=True), 5, loc)
    loc.alt_min_ft = 0
    assert T.passes_filter(ac(alt_ft=None), 5, loc)


# ------------------------------------------------------------------- tagging

def test_tags_emergency_military_heli():
    w = Config().widgets
    assert T.compute_tags(ac(squawk="7700"), None, None, w) == ["emergency"]
    assert T.compute_tags(ac(squawk="7000"), None, None, w) == []
    assert T.compute_tags(ac(is_military=True), None, None, w) == ["military", "rare"]
    assert T.compute_tags(ac(category="A7"), None, None, w) == ["helicopter", "rare"]
    assert T.compute_tags(ac(type_code="EC35"), None, None, w) == ["helicopter", "rare"]
    w.include_military = False
    w.include_helicopters = False
    assert T.compute_tags(ac(is_military=True), None, None, w) == ["military"]
    assert T.compute_tags(ac(category="A7"), None, None, w) == ["helicopter"]


def test_tags_watchlist():
    c = Config()
    c.widgets.watchlist.registrations = ["hb-jdc"]
    c.widgets.watchlist.airlines = ["swr"]
    c.widgets.watchlist.callsigns = ["rega"]
    w = c.widgets
    assert "rare" in T.compute_tags(ac(type_code="A388"), None, None, w)      # default types
    assert "rare" in T.compute_tags(ac(registration="HBJDC"), None, None, w)  # dash-insensitive
    assert "rare" in T.compute_tags(ac(callsign="SWR318"), None, None, w)     # airline prefix
    assert "rare" in T.compute_tags(ac(callsign="REGA1"), None, None, w)      # callsign prefix
    r = Route(callsign="X", airline=Airline(icao="SWR"))
    assert "rare" in T.compute_tags(ac(callsign="LX1"), r, None, w)           # airline via route
    assert "rare" not in T.compute_tags(ac(callsign="DLH1", type_code="A320"), None, None, w)


# -------------------------------------------------------------- routes / misc

def test_route_plausibility_and_airline_fallback():
    zrh_lhr = Route(callsign="SWR318", airline=Airline(icao="SWR"),
                    origin=Airport(icao="LSZH"), destination=Airport(icao="EGLL"))
    near_zrh = ac(callsign="SWR318")
    assert T.resolve_route(near_zrh, zrh_lhr).destination.iata == "LHR"
    over_ny = Aircraft(hex="x", lat=40.6, lon=-73.8, callsign="SWR318", alt_ft=30000)
    r = T.resolve_route(over_ny, zrh_lhr)
    assert r.origin is None and r.destination is None and r.airline.name.startswith("Swiss")
    assert T.resolve_route(over_ny, zrh_lhr, check_plausible=False).origin.iata == "ZRH"
    fb = T.resolve_route(ac(callsign="EZY12AB"), None)
    assert fb.airline.name == "easyJet" and fb.origin is None
    assert T.resolve_route(ac(callsign="HBVIA"), None) is None


def test_extrapolate():
    a = ac(ground_speed_kt=360, track_deg=90)            # 360 kt = 666.72 km/h
    moved = T.extrapolate(a, 60)
    assert geo.haversine_km(a.lat, a.lon, moved.lat, moved.lon) == pytest.approx(11.112, rel=1e-3)
    capped = T.extrapolate(a, 1000)
    assert geo.haversine_km(a.lat, a.lon, capped.lat, capped.lon) == pytest.approx(11.112 * 5, rel=1e-3)
    g = ac(on_ground=True, ground_speed_kt=20, track_deg=0)
    assert T.extrapolate(g, 60) is g


# ------------------------------------------------------------------- tracker

class ListProvider(P.PositionProvider):
    name = "fake"
    min_interval_s = 0.0

    def __init__(self):
        self.result = []
        self.calls = 0

    def fetch(self, lat, lon, radius_km):
        self.calls += 1
        self.radius = radius_km
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def make_tracker(tmp_path, clock, provider, c=None):
    db = AdsbdbClient(tmp_path, session=FakeSession(lambda *a: FakeResponse(404)), clock=clock, mono=clock)
    return T.Tracker(c or cfg(radius_km=15), cache_dir=tmp_path, providers=[provider], adsbdb=db,
                     clock=clock, mono=clock)


def test_tracker_poll_filter_sort_and_status(tmp_path):
    clock = Clock()
    p = ListProvider()
    p.result = [ac("far", dlat=0.12), ac("near", dlat=0.02), ac("out", dlat=0.5),
                ac("gnd", dlat=0.01, alt_ft=None, on_ground=True), ac("mid", dlat=0.0, dlon=0.1, squawk="7700")]
    t = make_tracker(tmp_path, clock, p)
    assert t.flights() == [] and not t.online
    assert t.poll_once() and t.online
    assert p.radius == 15 + T.QUERY_MARGIN_KM
    fl = t.flights()
    assert [f.aircraft.hex for f in fl] == ["near", "mid", "far"]
    assert fl[0].bearing_deg == pytest.approx(0, abs=0.5) and fl[1].bearing_deg == pytest.approx(90, abs=0.5)
    assert fl[1].tags == ["emergency"] and fl[1].first_seen == clock.t
    assert fl[2].distance_km == pytest.approx(13.3, abs=0.1)
    assert t.provider_status()["fake"]["calls"] == 1 and "adsbdb" in t.provider_status()
    assert t.stats()["flights_today"] == 3
    assert not t.adsbdb._pending   # "near"/"far" are not valid ICAO hexes: never queued


def test_tracker_offline_keeps_last_flights_then_drops(tmp_path):
    clock = Clock()
    p = ListProvider()
    p.result = [ac("a1", dlat=0.02)]
    t = make_tracker(tmp_path, clock, p)
    t.poll_once()
    p.result = P.ProviderError("fake: down")
    clock.advance(20)
    assert not t.poll_once()
    # one failed poll does not flip `online`; it is based on the age of the last success
    assert t.online and len(t.flights()) == 1
    assert t.errors()[-1]["msg"] == "fake: down" and t.errors()[-1]["ts"] == clock.t
    clock.advance(t.online_window_s())
    assert not t.online
    clock.advance(t.horizon_s())
    assert t.flights() == []


def test_tracker_errors_bounded(tmp_path):
    clock = Clock()
    p = ListProvider()
    p.result = P.ProviderError("down")
    t = make_tracker(tmp_path, clock, p)
    for _ in range(30):
        clock.advance(1000)
        t.poll_once()
    assert len(t.errors()) == 20


def test_tracker_update_config_refilters(tmp_path):
    clock = Clock()
    p = ListProvider()
    p.result = [ac("a", dlat=0.02, alt_ft=3000), ac("b", dlat=0.1, alt_ft=20000)]
    t = make_tracker(tmp_path, clock, p)
    t.poll_once()
    assert len(t.flights()) == 2
    c = cfg(radius_km=5)
    t.update_config(c)
    assert [f.aircraft.hex for f in t.flights()] == ["a"]
    c2 = cfg(radius_km=15, alt_min_ft=10000)
    t.update_config(c2)
    assert [f.aircraft.hex for f in t.flights()] == ["b"]


def test_tracker_run_loop_survives_exceptions(tmp_path, monkeypatch):
    clock = Clock()
    p = ListProvider()
    t = make_tracker(tmp_path, clock, p)
    calls = []

    def boom():
        calls.append(1)
        if len(calls) >= 3:
            t._stop_evt.set()
        raise RuntimeError("bug")

    monkeypatch.setattr(t, "poll_once", boom)
    t._wake.wait = lambda timeout=None: True  # don't actually sleep
    t._run()
    assert len(calls) == 3 and "RuntimeError" in t.errors()[-1]["msg"]


def test_tracker_start_stop_persists(tmp_path):
    clock = Clock()
    p = ListProvider()
    p.result = [ac("a", dlat=0.02)]
    t = make_tracker(tmp_path, clock, p)
    t.start()
    t.stop()
    assert (tmp_path / "stats_today.json").exists()


def test_tracker_enrichment_used(tmp_path):
    clock = Clock()
    p = ListProvider()
    p.result = [ac("4b1814", dlat=0.02, callsign="SWR318")]
    t = make_tracker(tmp_path, clock, p)
    t.adsbdb.routes.set("SWR318", {"callsign": "SWR318", "flight_iata": "LX318",
                                   "airline": {"icao": "SWR", "iata": "LX", "name": "Swiss", "callsign": "SWISS"},
                                   "origin": {"icao": "LSZH", "iata": "ZRH", "name": None, "city": None,
                                              "country": None, "lat": 47.458, "lon": 8.548},
                                   "destination": {"icao": "EGLL", "iata": "LHR", "name": None, "city": "London",
                                                   "country": "GB", "lat": 51.47, "lon": -0.46}}, 3600)
    t.adsbdb.aircraft_cache.set("4b1814", {"hex": "4b1814", "registration": "HB-JDC", "type_code": "A20N",
                                           "type_name": None, "manufacturer": None, "operator": None}, 3600)
    t.poll_once()
    f = t.flights()[0]
    assert f.route.flight_iata == "LX318" and f.route.origin.city == "Zurich"   # filled from bundled CSV
    assert f.type_code == "A20N" and f.registration == "HB-JDC"
    assert f.to_dict()["route"]["destination"]["iata"] == "LHR"
