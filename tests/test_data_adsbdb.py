import json

import requests

from flightwall.data import adsbdb as A
from flightwall.data.cache import PersistentCache

from _data_fakes import Clock, FakeResponse, FakeSession, load_fixture


def test_parse_route_fixture():
    r = A.parse_route(load_fixture("adsbdb_callsign_SWR318.json")["body"])
    assert r.callsign == "SWR318" and r.flight_iata == "LX318"
    assert r.airline.icao == "SWR" and r.airline.callsign == "SWISS"
    assert (r.origin.iata, r.origin.icao, r.origin.city, r.origin.country) == ("ZRH", "LSZH", "Zurich", "CH")
    assert r.destination.iata == "LHR" and abs(r.destination.lat - 51.47) < 0.01


def test_parse_route_without_airline():
    r = A.parse_route(load_fixture("adsbdb_routes.json")["VPCYP"]["body"])
    assert r.airline is None and r.flight_iata is None and r.destination.iata == "SHJ"


def test_parse_unknown_and_junk():
    assert A.parse_route(load_fixture("adsbdb_callsign_unknown.json")["body"]) is None
    assert A.parse_aircraft(load_fixture("adsbdb_aircraft_unknown.json")["body"]) is None
    for junk in (None, "x", {}, {"response": None}, {"response": {"flightroute": {}}}):
        assert A.parse_route(junk) is None
        assert A.parse_aircraft(junk) is None


def test_parse_aircraft_fixture():
    a = A.parse_aircraft(load_fixture("adsbdb_aircraft_4B1814.json")["body"])
    assert (a.hex, a.registration, a.type_code, a.manufacturer) == ("4b1814", "HB-JDC", "A20N", "Airbus")
    assert a.operator == "Swiss International Air Lines"


def test_cache_ttl_negative_and_persistence(tmp_path):
    clock = Clock()
    path = tmp_path / "c.json"
    c = PersistentCache(path, flush_interval=600, clock=clock, mono=clock)
    c.set("a", {"x": 1}, ttl=100)
    c.set("neg", None, ttl=50)
    assert c.get("a") == {"x": 1} and c.get("neg") is None and "neg" in c and "zzz" not in c
    assert not c.maybe_flush()                      # too early: no SD write
    clock.advance(60)
    assert "neg" not in c                           # negative entry expired
    clock.advance(600)
    assert c.maybe_flush() and path.exists()        # interval passed -> written
    assert not c.maybe_flush()                      # nothing dirty
    c.set("b", 2, ttl=10_000)
    c.flush()
    c2 = PersistentCache(path, clock=clock, mono=clock)
    assert "a" not in c2 and c2.get("b") == 2       # expired entries not restored


def test_cache_size_cap(tmp_path):
    clock = Clock()
    c = PersistentCache(None, max_entries=10, clock=clock, mono=clock)
    for i in range(25):
        c.set(str(i), i, ttl=1000)
        clock.advance(1)
    assert len(c) <= 10 and "24" in c and "0" not in c


def test_cache_corrupt_file(tmp_path):
    p = tmp_path / "c.json"
    p.write_text("{not json")
    assert len(PersistentCache(p)) == 0


def _client(tmp_path, handler, clock=None):
    clock = clock or Clock()
    return A.AdsbdbClient(tmp_path, session=FakeSession(handler), clock=clock, mono=clock)


def test_client_lookup_cache_and_negative(tmp_path):
    routes = load_fixture("adsbdb_routes.json")

    def h(method, url, kw):
        key = url.rsplit("/", 1)[1]
        if "/callsign/" in url:
            rec = routes.get(key)
            return FakeResponse(rec["status"], rec["body"]) if rec else FakeResponse(404, {"response": "unknown callsign"})
        return FakeResponse(404, {"response": "unknown aircraft"})

    c = _client(tmp_path, h)
    assert c.route("SWR19C") is None                  # not cached yet, non-blocking
    c.want(["SWR19C", "ZZZ1"], ["4b1814", "~abc"])    # TIS-B address is skipped
    assert len(c._pending) == 3
    while c.process_one():
        pass
    assert c.route("SWR19C").destination.iata == "ZRH"
    assert c.route("ZZZ1") is None and "ZZZ1" in c.routes    # negative cached
    assert c.aircraft("4B1814") is None and "4b1814" in c.aircraft_cache
    n = len(c.session.calls)
    c.want(["SWR19C", "ZZZ1"], ["4b1814"])
    assert not c._pending and len(c.session.calls) == n      # nothing re-requested
    c.flush()
    saved = json.loads((tmp_path / "adsbdb_routes.json").read_text(encoding="utf-8"))
    assert saved["ZZZ1"][2] is None and saved["SWR19C"][2]["callsign"] == "SWR19C"
    # restored from disk by a new client
    c2 = _client(tmp_path, lambda *a: AssertionError("no network expected"))
    assert c2.route("SWR19C").origin.iata == "EWR"


def test_negative_route_expires_after_6h(tmp_path):
    clock = Clock()
    c = _client(tmp_path, lambda m, u, k: FakeResponse(404, {"response": "unknown callsign"}), clock)
    c.want(["ABC123"])
    c.process_one()
    clock.advance(5 * 3600)
    c.want(["ABC123"])
    assert not c._pending
    clock.advance(2 * 3600)
    c.want(["ABC123"])
    assert c._pending


def test_transient_errors_not_cached_and_backoff(tmp_path):
    clock = Clock()
    answers = [requests.Timeout("t"), FakeResponse(500), FakeResponse(429)]
    c = _client(tmp_path, lambda m, u, k: answers.pop(0) if answers else FakeResponse(404), clock)
    c.want(["ABC123"])
    for _ in range(3):
        c.process_one()
    assert "ABC123" not in c.routes and c._pending and c.failures == 3
    assert c._backoff_until > clock.t and "429" in c.status()["last_error"]
    c.process_one()
    assert "ABC123" in c.routes and not c._pending


def test_pending_queue_is_bounded(tmp_path):
    c = _client(tmp_path, lambda *a: FakeResponse(404))
    c.want([f"CS{i}" for i in range(1000)])
    assert len(c._pending) == A.MAX_PENDING
