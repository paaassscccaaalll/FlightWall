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
T0 = 1_790_000_000.0   # 2026-09: before the fixture's departure dates


def clk():
    return Clock(T0)
BODY = load_fixture("travelpayouts_prices_zrh_lhr.json")


def cfg(token=TOKEN, enabled=True, currency="CHF"):
    c = Config()
    if token:
        c.data.api_keys = {"travelpayouts": token}
    c.widgets.fare_finder = enabled
    c.widgets.fare_currency = currency
    return c


def finder(tmp_path, handler, c=None, clock=None):
    clock = clock or clk()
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
    assert F.parse_prices({"success": True, "data": [{"price": "x"}, "junk"]}, "A", "B", "CHF", 0) is None
    for bad in ({"success": False, "data": None, "error": "x"}, None, {"success": True, "data": {}}):
        with pytest.raises(ValueError):
            F.parse_prices(bad, "A", "B", "CHF", 0)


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
    assert kw["allow_redirects"] is False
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
    clock = clk()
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
    assert "v2:ZRH-CDG-CHF" in ff.cache and [k[1] for k in ff._pending] == ["LHR"]


def test_auth_error_long_backoff_not_cached(tmp_path):
    ff = finder(tmp_path, lambda *a: FakeResponse(401, text="Unauthorized"))
    ff.fare_for("ZRH", "LHR")
    ff.process_one()
    assert "v2:ZRH-LHR-CHF" not in ff.cache and ff._pending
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
    clock = clk()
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
    clock = clk()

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
    rec = t.fare_for(_flight("ZRH", "LHR"))                        # recorded fixture
    assert rec.price == 73.0 and not rec.departed(t.clock())       # re-dated into the future
    demo = t.fare_for(_flight("ZRH", "JFK"))
    assert demo and demo.price > 100 and demo.currency == "CHF"     # synthetic demo fare
    assert any(t.fare_for(f) for f in t.flights())
    c.widgets.fare_finder = False
    assert t.fare_for(_flight("ZRH", "LHR")) is None
    assert FixtureTracker(Config(), clock=Clock(), mono=Clock(), demo_extras=False).fare_for(_flight("ZRH", "JFK")) is None


# ------------------------------------------------------------- review fixes

@pytest.mark.parametrize("body", [
    {"success": True, "currency": 5, "data": [{"price": 50, "origin_airport": 7, "destination_airport": None,
                                               "transfers": float("inf"), "departure_at": 12, "airline": ["x"],
                                               "flight_number": float("nan")}]},
    {"success": True, "data": [{"price": float("inf")}, {"price": -3}, {"price": True}]},
])
def test_malformed_values_are_coerced(body):
    f = F.parse_prices(body, "ZRH", "LHR", "CHF", T0)
    if f is not None:
        assert f.origin == "ZRH" and f.destination == "LHR" and f.currency == "CHF"
        assert f.transfers is None and f.airline is None and f.flight_number is None


def test_malformed_body_short_negative_no_hot_loop(tmp_path, caplog):
    clock = clk()
    ff = finder(tmp_path, lambda *a: FakeResponse(200, {"success": True, "data": "oops"}), clock=clock)
    ff.fare_for("ZRH", "LHR")
    ff.process_one()
    assert not ff._pending and ff.fare_for("ZRH", "LHR") is None and not ff._pending
    assert "unexpected answer" in ff.status()["last_error"] and "Traceback" not in caplog.text
    clock.advance(F.PARSE_NEG_TTL + 1)
    ff.fare_for("ZRH", "LHR")
    assert ff._pending                           # retried only after the short negative TTL


def test_bad_cache_entries_do_not_crash_or_flood(tmp_path, caplog):
    ff = finder(tmp_path, lambda *a: AssertionError("no request"))
    ff.cache.set(ff._key("ZRH", "LHR", "CHF"), {"origin": "ZRH", "bogus": 1}, 3600)
    ff.cache.set(ff._key("ZRH", "CDG", "CHF"), {"origin": "ZRH", "destination": "CDG", "price": "x",
                                                  "currency": "CHF"}, 3600)
    ff.cache.set(ff._key("ZRH", "FRA", "CHF"), "garbage", 3600)
    ff.cache.set("ZRH-LHR-CHF", {"old": "format"}, 3600)    # pre-versioning key is ignored
    caplog.set_level(logging.DEBUG)
    for d in ("LHR", "CDG", "FRA"):
        for _ in range(10):
            assert ff.fare_for("ZRH", d) is None
    assert "Traceback" not in caplog.text and "fare_for failed" not in caplog.text
    assert F.fare_from_dict({"origin": "A", "destination": "B", "price": 5, "currency": "CHF",
                             "extra": 1}).price == 5


@pytest.mark.parametrize("err,kind", [("Unauthorized: invalid token", "auth"), ("internal hiccup", "transient")])
def test_success_false_not_cached(tmp_path, err, kind):
    ff = finder(tmp_path, lambda *a: FakeResponse(200, {"success": False, "data": None, "error": err}))
    ff.fare_for("ZRH", "LHR")
    ff.process_one()
    assert "v2:ZRH-LHR-CHF" not in ff.cache and ff._pending and ff.last_success is None
    assert ff.failures == 1 and ff.status()["last_error"]
    backoff = ff._backoff_until - ff.mono()
    assert (backoff >= F.AUTH_BACKOFF_S) if kind == "auth" else (0 < backoff < F.AUTH_BACKOFF_S)


def test_token_scrubbed_from_api_error(tmp_path):
    ff = finder(tmp_path, lambda *a: FakeResponse(200, {"success": False, "error": f"bad token {TOKEN}"}))
    ff.fare_for("ZRH", "LHR")
    ff.process_one()
    assert TOKEN not in json.dumps(ff.status())


def test_past_departures_dropped_and_hidden(tmp_path):
    late = 1_799_000_000.0          # 2027-01-03: the 14 Jan offer (73) is still ahead
    f = F.parse_prices(BODY, "ZRH", "LHR", "CHF", late)
    assert f.price == 73.0 and not f.departed(late) and f.departure_ts > late
    after = F.parse_prices(BODY, "ZRH", "LHR", "CHF", f.departure_ts + 1)
    assert after.price == 74.0                   # departed row skipped
    all_past = F.parse_prices(BODY, "ZRH", "LHR", "CHF", 2_000_000_000.0)
    assert all_past is None
    clock = Clock(late)
    ff = finder(tmp_path, lambda *a: FakeResponse(200, BODY), clock=clock)
    ff.fare_for("ZRH", "LHR")
    ff.process_one()
    assert ff.fare_for("ZRH", "LHR").price == 73.0
    clock.t = f.departure_ts + 60                # cached offer departs while cached
    assert ff.fare_for("ZRH", "LHR") is None


def test_redirect_is_transient_and_not_followed(tmp_path):
    ff = finder(tmp_path, lambda *a: FakeResponse(302, headers={"Location": "https://elsewhere.example/"}))
    ff.fare_for("ZRH", "LHR")
    ff.process_one()
    assert ff.session.calls[0][2]["allow_redirects"] is False
    assert "redirect" in ff.status()["last_error"] and ff._pending and len(ff.session.calls) == 1


def test_widget_off_drops_queue_and_sends_nothing(tmp_path):
    ff = finder(tmp_path, lambda *a: AssertionError("no request"))
    ff.fare_for("ZRH", "LHR")
    assert ff._pending
    ff.update_config(cfg(enabled=False))
    assert ff.process_one() is False and not ff._pending and not ff.session.calls
