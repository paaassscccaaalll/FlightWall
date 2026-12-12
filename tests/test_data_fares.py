import json
import logging

import pytest
import requests

from flightwall.config import Config
from flightwall.data import fares as F
from flightwall.data import tracker as T
from flightwall.data.adsbdb import AdsbdbClient
from flightwall.data.fixture import FixtureTracker
from flightwall.data.providers import PositionProvider
from flightwall.models import Aircraft, Airport, Flight, Route

from _data_fakes import Clock, FakeResponse, FakeSession, load_fixture

TOKEN = "test-token-not-real-123"
BODY = load_fixture("travelpayouts_prices_zrh_lhr.json")


def cfg(token=TOKEN, enabled=True, currency="CHF"):
    c = Config()
    if token:
        c.data.api_keys = {"travelpayouts": token}
    c.widgets.fare_finder = enabled
    c.widgets.fare_currency = currency
    return c


def finder(tmp_path, handler, c=None, clock=None):
    clock = clock or Clock()
    return F.FareFinder(c or cfg(), tmp_path, session=FakeSession(handler), min_gap_s=0, clock=clock, mono=clock)


def test_config_fields():
    c = Config()
    assert "fares" in __import__("flightwall.config", fromlist=["ALL_MODES"]).ALL_MODES
    assert "fares" not in c.display.modes
    assert c.widgets.fare_finder is True and c.widgets.fare_currency == "CHF"
    c.display.modes = ["overhead", "fares"]
    with pytest.raises(ValueError):
        c.widgets.fare_currency = "JPY"


def test_parse_prices_fixture():
    f = F.parse_prices(BODY, "ZRH", "LHR", "CHF", 5.0)
    assert (f.origin, f.destination, f.price, f.currency) == ("ZRH", "LHR", 73.0, "CHF")
    assert f.airline == "BA" and f.flight_number == "717" and f.transfers == 0
    assert f.departure_date == "2027-01-14" and f.found_at == 5.0
    assert F.parse_prices({"success": True, "data": []}, "A", "B", "CHF", 0) is None
    assert F.parse_prices({"success": False, "data": None, "error": "x"}, "A", "B", "CHF", 0) is None
    assert F.parse_prices({"success": True, "data": [{"price": "x"}, "junk"]}, "A", "B", "CHF", 0) is None
    assert F.parse_prices(None, "A", "B", "CHF", 0) is None


def test_search_url_short_and_plain():
    u = F.search_url("zrh", "LHR")
    assert u == "https://www.google.com/travel/flights?q=ZRH+to+LHR"
    assert len(u) <= 53          # QR version 3 (29x29) at error correction L
    assert "marker" not in u and "aviasales" not in u


def test_no_token_never_calls(tmp_path):
    ff = finder(tmp_path, lambda *a: AssertionError("no request"), cfg(token=""))
    assert ff.fare_for("ZRH", "LHR") is None and not ff._pending and not ff.enabled()
    ff2 = finder(tmp_path, lambda *a: AssertionError("no request"), cfg(enabled=False))
    assert ff2.fare_for("ZRH", "LHR") is None and not ff2._pending


def test_lookup_cache_and_request_shape(tmp_path):
    ff = finder(tmp_path, lambda m, u, kw: FakeResponse(200, BODY))
    assert ff.fare_for("ZRH", "LHR") is None                   # non-blocking, queued
    assert ff.fare_for("zrh", "lhr") is None and len(ff._pending) == 1   # deduplicated
    ff.process_one()
    method, url, kw = ff.session.calls[0]
    assert url == F.API_URL and kw["headers"] == {"X-Access-Token": TOKEN}
    assert TOKEN not in url and TOKEN not in json.dumps(kw["params"])
    assert kw["params"]["currency"] == "chf" and kw["params"]["one_way"] == "true"
    f = ff.fare_for("ZRH", "LHR")
    assert f.price == 73.0 and f.airline == "BA"
    ff.fare_for("ZRH", "LHR")
    assert len(ff.session.calls) == 1                          # cached


def test_invalid_codes_not_queued(tmp_path):
    ff = finder(tmp_path, lambda *a: AssertionError("no request"))
    for o, d in (("ZRH", "ZRH"), ("ZR", "LHR"), ("LSZH", "LHR"), (None, "LHR"), ("ZRH", "")):
        assert ff.fare_for(o, d) is None
    assert not ff._pending


def test_negative_results_cached_24h(tmp_path):
    clock = Clock()
    answers = {"LHR": FakeResponse(200, {"success": True, "data": [], "currency": "chf"}),
               "XXX": FakeResponse(400, {"error": "bad request: unknown location code `XXX`", "success": False}),
               "JFK": FakeResponse(404)}
    ff = finder(tmp_path, lambda m, u, kw: answers[kw["params"]["destination"]], clock=clock)
    for d in answers:
        ff.fare_for("ZRH", d)
    while ff.process_one():
        pass
    n = len(ff.session.calls)
    clock.advance(23 * 3600)
    for d in answers:
        assert ff.fare_for("ZRH", d) is None
    assert not ff._pending and len(ff.session.calls) == n
    clock.advance(2 * 3600)
    ff.fare_for("ZRH", "LHR")
    assert ff._pending


def test_currency_is_part_of_key(tmp_path):
    ff = finder(tmp_path, lambda m, u, kw: FakeResponse(200, {**BODY, "currency": kw["params"]["currency"]}))
    ff.fare_for("ZRH", "LHR")
    ff.process_one()
    ff.update_config(cfg(currency="EUR"))
    assert ff.fare_for("ZRH", "LHR") is None                   # EUR not cached yet
    ff.process_one()
    assert ff.fare_for("ZRH", "LHR").currency == "EUR"


def test_transient_rotates_and_backs_off(tmp_path):
    def h(m, u, kw):
        if kw["params"]["destination"] == "LHR":
            return requests.ConnectionError("down")
        return FakeResponse(200, {"success": True, "data": []})
    ff = finder(tmp_path, h)
    ff.fare_for("ZRH", "LHR")
    ff.fare_for("ZRH", "CDG")
    ff.process_one()
    assert list(ff._pending)[0][1] == "CDG" and ff._backoff_until > ff.mono()
    ff.process_one()
    assert "ZRH-CDG-CHF" in ff.cache and [k[1] for k in ff._pending] == ["LHR"]


def test_auth_error_long_backoff_not_cached(tmp_path):
    ff = finder(tmp_path, lambda *a: FakeResponse(401, text="Unauthorized"))
    ff.fare_for("ZRH", "LHR")
    ff.process_one()
    assert "ZRH-LHR-CHF" not in ff.cache and ff._pending
    assert ff._backoff_until - ff.mono() >= F.AUTH_BACKOFF_S and "token rejected" in ff.status()["last_error"]


def test_token_never_logged(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    answers = [requests.ConnectionError(f"boom with {TOKEN}"), FakeResponse(401), FakeResponse(500)]
    ff = finder(tmp_path, lambda *a: answers.pop(0) if answers else FakeResponse(200, BODY))
    ff.fare_for("ZRH", "LHR")
    for _ in range(4):
        ff.process_one()
    ff.stop()
    assert TOKEN not in caplog.text and TOKEN not in json.dumps(ff.status())
    assert TOKEN not in (tmp_path / "fares.json").read_text()


def test_persisted_hourly_and_at_stop(tmp_path):
    clock = Clock()
    ff = finder(tmp_path, lambda *a: FakeResponse(200, BODY), clock=clock)
    ff.fare_for("ZRH", "LHR")
    ff.process_one()
    assert not ff.cache.maybe_flush()
    clock.advance(3601)
    assert ff.cache.maybe_flush()
    ff2 = finder(tmp_path, lambda *a: AssertionError("no request"), clock=clock)
    assert ff2.fare_for("ZRH", "LHR").price == 73.0


def test_pending_bounded(tmp_path):
    ff = finder(tmp_path, lambda *a: FakeResponse(404))
    import itertools, string
    codes = ("".join(p) for p in itertools.product(string.ascii_uppercase, repeat=3))
    for c in itertools.islice(codes, 200):
        ff.fare_for("ZRH", c)
    assert len(ff._pending) == F.MAX_PENDING


# ------------------------------------------------------------------ tracker glue

def _flight(o, d):
    return Flight(aircraft=Aircraft(hex="4b1814", lat=47.46, lon=8.56, alt_ft=5000, callsign="SWR318"),
                  distance_km=1, bearing_deg=0,
                  route=Route(callsign="SWR318", origin=Airport(icao="LSZH", iata=o),
                              destination=Airport(icao="EGLL", iata=d)))


def test_tracker_fare_for_and_prefetch(tmp_path):
    clock = Clock()

    class P1(PositionProvider):
        name = "p"
        min_interval_s = 0

        def __init__(self):
            pass

        def fetch(self, *a):
            return [Aircraft(hex="4b1814", lat=47.46, lon=8.56, alt_ft=5000, callsign="SWR318")]

    db = AdsbdbClient(tmp_path, session=FakeSession(lambda *a: FakeResponse(404)), clock=clock, mono=clock)
    db.routes.set("SWR318", {"callsign": "SWR318", "flight_iata": None, "airline": None,
                             "origin": {"icao": "LSZH", "iata": "ZRH", "name": None, "city": None, "country": None,
                                        "lat": 47.458, "lon": 8.548},
                             "destination": {"icao": "EGLL", "iata": "LHR", "name": None, "city": None,
                                             "country": None, "lat": 51.47, "lon": -0.46}}, 3600)
    c = cfg()
    c.location.lat, c.location.lon = 47.45, 8.56
    t = T.Tracker(c, cache_dir=tmp_path, providers=[P1()], adsbdb=db, clock=clock, mono=clock)
    t.fares.session = FakeSession(lambda *a: FakeResponse(200, BODY))
    t.poll_once()
    assert list(t.fares._pending) == [("ZRH", "LHR", "CHF")]   # prefetched for flight in range
    t.fares.process_one()
    f = t.flights()[0]
    assert t.fare_for(f).price == 73.0
    assert t.fare_search_url(f).endswith("q=ZRH+to+LHR")
    assert "fares" in t.provider_status()
    assert t.fare_for(Flight(aircraft=f.aircraft, distance_km=1, bearing_deg=0)) is None
    assert t.fare_search_url(Flight(aircraft=f.aircraft, distance_km=1, bearing_deg=0)) is None


def test_fixture_tracker_fares_offline(monkeypatch):
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: (_ for _ in ()).throw(AssertionError("net")))
    c = Config()
    t = FixtureTracker(c, clock=Clock(), mono=Clock())
    assert t.fare_for(_flight("ZRH", "LHR")).price == 73.0          # recorded fixture
    demo = t.fare_for(_flight("ZRH", "JFK"))
    assert demo and demo.price > 100 and demo.currency == "CHF"     # synthetic demo fare
    assert any(t.fare_for(f) for f in t.flights())
    c.widgets.fare_finder = False
    assert t.fare_for(_flight("ZRH", "LHR")) is None
    assert FixtureTracker(Config(), clock=Clock(), mono=Clock(), demo_extras=False).fare_for(_flight("ZRH", "JFK")) is None
