"""Web API tests: FastAPI TestClient, temp dirs, no network."""

from __future__ import annotations

import json
import os
import stat
import threading
import time

import pytest
from fastapi.testclient import TestClient

from flightwall import config as cfgmod, ipc
from flightwall.system import health, network, services
from flightwall.web import app as webapp, guard
from flightwall.web.geocode import Geocoder, GeocodeBusy, parse_coords

H = {"X-FlightWall": "1"}
BASE = "http://127.0.0.1"  # an allowed host (TestClient's default "testserver" is not)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTWALL_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("FLIGHTWALL_RUN_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("FLIGHTWALL_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("FLIGHTWALL_NETWORK_MOCK", "1")
    monkeypatch.setattr(network, "_mock", network._Mock())
    monkeypatch.setattr(network, "_static", {"state": "idle"})
    monkeypatch.setattr(network, "STATIC_APPLY_DELAY_S", 0.0)
    monkeypatch.setattr(health, "_cache", None)
    monkeypatch.setattr(services, "SIMULATED_INSTALL_S", 0.2)
    with TestClient(webapp.create_app(), base_url=BASE) as c:
        yield c


def wait_for(fn, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.02)
    return False


# ----------------------------------------------------------------- pages

def test_index_and_dev_pages(client):
    r = client.get("/")
    assert r.status_code == 200 and "FlightWall" in r.text
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    assert client.get("/dev").status_code == 200
    assert client.get("/static/vendor/leaflet/leaflet.js").status_code == 200
    assert client.get("/static/vendor/leaflet/LICENSE").status_code == 200
    assert "pin" not in client.get("/static/index.html").text.lower()


# ----------------------------------------------------------------- guard: hosts, CSRF, origin, size

@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.1:8080", "localhost", "[::1]:80", "10.42.0.1"])
def test_allowed_hosts(client, host):
    assert client.get("/api/status", headers={"Host": host}).status_code == 200


def test_own_hostname_allowed_exactly(client):
    me = health.hostname().lower()
    assert client.get("/api/status", headers={"Host": me}).status_code == 200
    assert client.get("/api/status", headers={"Host": f"{me}.local:80"}).status_code == 200
    assert client.get("/api/status", headers={"Host": f"{me}.local.evil.com"}).status_code == 421


@pytest.mark.parametrize("host", ["flightwall.evil.com", "evil.com", "flightwall.fritz.box",
                                  "flightwall.local.attacker.example", "", "user@127.0.0.1", "8.8.8.8"])
def test_foreign_hosts_refused_in_client_mode(client, host):
    r = client.get("/api/config", headers={"Host": host})
    assert r.status_code == 421
    assert client.put("/api/config", json={"display": {"brightness": 20}}, headers={**H, "Host": host}).status_code == 421
    assert cfgmod.load_config().display.brightness == 50


def test_host_parsing():
    assert guard.parse_host("FlightWall.Local.:8080") == "flightwall.local"
    assert guard.parse_host("[::1]:80") == "::1"
    assert guard.parse_host("::1") == "::1"
    assert guard.parse_host("a@b") == ""


def test_csrf_header_required(client):
    assert client.put("/api/config", json={"display": {"brightness": 40}}).status_code == 403
    assert client.post("/api/commands", json={"cmd": "show_ip"}).status_code == 403
    assert client.post("/api/system/reboot").status_code == 403
    assert cfgmod.load_config().display.brightness == 50


def test_origin_checked_on_mutations(client):
    body = {"display": {"brightness": 40}}
    for bad in ("http://evil.com", "http://flightwall.evil.com", "null", "file://"):
        assert client.put("/api/config", json=body, headers={**H, "Origin": bad}).status_code == 403, bad
    assert client.put("/api/config", json=body, headers={**H, "Origin": "http://127.0.0.1:8080"}).status_code == 200
    # reads don't need it
    assert client.get("/api/config", headers={"Origin": "http://evil.com"}).status_code == 200


def test_oversized_body_rejected_before_parsing(client):
    big = {"display": {"theme": {"primary": "#FFFFFF"}}, "pad": "x" * (70 * 1024)}
    r = client.put("/api/config", content=json.dumps(big), headers={**H, "Content-Type": "application/json"})
    assert r.status_code == 413
    # import allows more, but not unlimited
    exp = client.get("/api/config/export").json()
    exp["_pad"] = "x" * (100 * 1024)
    assert client.post("/api/config/import", json=exp, headers=H).status_code == 200
    exp["_pad"] = "x" * (300 * 1024)
    assert client.post("/api/config/import", json=exp, headers=H).status_code == 413


def test_chunked_body_without_length_rejected(client):
    def gen():
        yield b'{"display": {"brightness": 40}}'

    r = client.put("/api/config", content=gen(), headers={**H, "Content-Type": "application/json"})
    assert r.status_code == 411


# ----------------------------------------------------------------- config

def test_get_config_defaults(client):
    r = client.get("/api/config")
    assert r.status_code == 200
    assert r.json()["display"]["brightness"] == 50
    assert r.headers["cache-control"].startswith("no-store")


def test_put_partial_update_and_persist(client):
    r = client.put("/api/config", json={"display": {"brightness": 60, "night": {"start": "22:30"}}}, headers=H)
    assert r.status_code == 200, r.text
    saved = cfgmod.load_config()
    assert saved.display.brightness == 60 and saved.display.night.start == "22:30"
    assert saved.display.night.end == "07:00"
    assert saved.location.lat == pytest.approx(47.3769)


def test_partial_updates_from_two_phones_do_not_clobber(client):
    client.put("/api/config", json={"display": {"brightness": 33}}, headers=H)
    client.put("/api/config", json={"display": {"rotation_seconds": 20}}, headers=H)
    cfg = cfgmod.load_config()
    assert cfg.display.brightness == 33 and cfg.display.rotation_seconds == 20


@pytest.mark.parametrize("patch,field", [
    ({"display": {"brightness": 90}}, "display.brightness"),
    ({"location": {"radius_km": 80}}, "location.radius_km"),
    ({"display": {"night": {"start": "25:00"}}}, "display.night.start"),
    ({"display": {"modes": ["overhead", "bogus"]}}, "display.modes"),
    ({"display": {"theme": {"primary": "red"}}}, "display.theme.primary"),
])
def test_put_validation_errors(client, patch, field):
    before = client.get("/api/config").json()
    r = client.put("/api/config", json=patch, headers=H)
    assert r.status_code == 422
    assert any(e["field"] == field for e in r.json()["errors"]), r.json()
    assert client.get("/api/config").json() == before


def test_put_rejects_unknown_and_protected_sections(client):
    for body in ({"security": {"pin_hash": "x"}}, {"nope": {}}, {"network": {"static_ip": "1.2.3.4/24"}}, {}):
        assert client.put("/api/config", json=body, headers=H).status_code == 422


def test_alt_min_above_max_rejected(client):
    r = client.put("/api/config", json={"location": {"alt_min_ft": 30000, "alt_max_ft": 1000}}, headers=H)
    assert r.status_code == 422


def _set_secrets(client_id="id", secret="realsecret", keys=None):
    cfg = cfgmod.load_config()
    cfg.data.api_keys = keys if keys is not None else {"airplaneslive": "realkey123"}
    cfg.data.opensky.client_id = client_id
    cfg.data.opensky.client_secret = secret
    cfgmod.save_config(cfg)


def test_secrets_never_returned(client):
    _set_secrets()
    for path in ("/api/config", "/api/config/export"):
        t = client.get(path).text
        assert "realsecret" not in t and "realkey123" not in t and "pin_hash" not in t
    assert client.get("/api/config").json()["data"]["opensky"]["client_secret"] == "********"


def test_masked_secrets_roundtrip(client):
    _set_secrets()
    pub = client.get("/api/config").json()
    assert pub["data"]["api_keys"] == {"airplaneslive": "********"}
    r = client.put("/api/config", json={"data": pub["data"]}, headers=H)
    assert r.status_code == 200 and "realkey123" not in r.text
    cfg = cfgmod.load_config()
    assert cfg.data.api_keys == {"airplaneslive": "realkey123"} and cfg.data.opensky.client_secret == "realsecret"
    client.put("/api/config", json={"data": {"api_keys": {"airplaneslive": "newkey"}}}, headers=H)
    assert cfgmod.load_config().data.api_keys["airplaneslive"] == "newkey"
    exp = client.get("/api/config/export").json()
    assert "newkey" not in json.dumps(exp)
    assert client.post("/api/config/import", json=exp, headers=H).status_code == 200
    assert cfgmod.load_config().data.api_keys["airplaneslive"] == "newkey"


def test_mask_is_never_stored_even_with_new_client_id(client):
    _set_secrets()
    body = {"data": {"opensky": {"client_id": "other-client", "client_secret": "********"},
                     "api_keys": {"airplaneslive": "********", "newprovider": "********"}}}
    assert client.post("/api/config/import", json=body, headers=H).status_code == 200
    cfg = cfgmod.load_config()
    assert cfg.data.opensky.client_id == "other-client"
    assert cfg.data.opensky.client_secret == "realsecret"  # mask = keep, unconditionally
    assert cfg.data.api_keys == {"airplaneslive": "realkey123"}  # mask without a value is dropped
    raw = cfgmod.paths.config_file().read_text()
    assert "********" not in raw
    # same via PUT
    r = client.put("/api/config", json={"data": {"opensky": {"client_id": "third", "client_secret": "********"}}},
                   headers=H)
    assert r.status_code == 200
    assert cfgmod.load_config().data.opensky.client_secret == "realsecret"
    assert "********" not in cfgmod.paths.config_file().read_text()


def test_import_blank_secret_with_new_client_id_is_not_kept(client):
    _set_secrets()
    body = {"data": {"opensky": {"client_id": "other-client", "client_secret": ""}}}
    assert client.post("/api/config/import", json=body, headers=H).status_code == 200
    assert cfgmod.load_config().data.opensky.client_secret == ""


# ----------------------------------------------------------------- import / export / reset

def test_export_import_roundtrip(client):
    client.put("/api/config", json={"location": {"lat": 46.5, "lon": 7.1, "radius_km": 22},
                                    "widgets": {"watchlist": {"registrations": ["hb-jna"]}}}, headers=H)
    r = client.get("/api/config/export")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    exported = r.json()
    assert "security" not in exported
    client.put("/api/config", json={"location": {"lat": 10.0}}, headers=H)
    r = client.post("/api/config/import", json=exported, headers=H)
    assert r.status_code == 200, r.text
    cfg = cfgmod.load_config()
    assert cfg.location.lat == 46.5 and cfg.location.radius_km == 22
    assert cfg.widgets.watchlist.registrations == ["HB-JNA"]


def test_import_invalid_changes_nothing(client):
    before = client.get("/api/config").json()
    assert client.post("/api/config/import", json={"display": {"brightness": 99}}, headers=H).status_code == 422
    assert client.post("/api/config/import", json={"hello": 1}, headers=H).status_code == 422
    assert client.get("/api/config").json() == before


def test_import_keeps_network(client):
    cfg = cfgmod.load_config()
    cfg.network.static_ip_enabled = True
    cfg.network.static_ip = "192.168.1.50/24"
    cfgmod.save_config(cfg)
    r = client.post("/api/config/import", json={"display": {"brightness": 30},
                                                 "network": {"static_ip_enabled": False}}, headers=H)
    assert r.status_code == 200
    cfg = cfgmod.load_config()
    assert cfg.display.brightness == 30 and cfg.network.static_ip == "192.168.1.50/24"


def test_factory_reset(client):
    cfg = cfgmod.load_config()
    cfg.network.hotspot_ssid = "KeepMe"
    cfgmod.save_config(cfg)
    client.put("/api/config", json={"display": {"brightness": 20}}, headers=H)
    assert client.post("/api/config/factory-reset", json={"keep_network": True}, headers=H).status_code == 200
    cfg = cfgmod.load_config()
    assert cfg.display.brightness == 50 and cfg.network.hotspot_ssid == "KeepMe"
    client.post("/api/config/factory-reset", json={"keep_network": False}, headers=H)
    assert cfgmod.load_config().network.hotspot_ssid == "FlightWall-Setup"


# ----------------------------------------------------------------- frame / status / health / commands

def test_frame_with_and_without(client):
    r = client.get("/api/frame.png")
    assert r.status_code == 404
    assert r.headers["content-type"] == "image/png" and r.content.startswith(b"\x89PNG")
    ipc.write_frame_png(b"\x89PNG-fake-frame")
    r = client.get("/api/frame.png")
    assert r.status_code == 200 and r.content == b"\x89PNG-fake-frame"
    assert "no-store" in r.headers["cache-control"]
    assert client.get("/frame.png").status_code == 200


def test_placeholder_is_valid_png():
    import io

    from PIL import Image

    assert Image.open(io.BytesIO(webapp._placeholder_png())).size == (128, 64)


def test_status_staleness(client):
    assert client.get("/api/status").json()["stale"] is True
    ipc.write_status({"mode": "overhead", "aircraft_in_range": 3})
    d = client.get("/api/status").json()
    assert d["stale"] is False and d["mode"] == "overhead" and d["age_s"] < 5
    (ipc.paths.run_dir() / ipc.STATUS_FILE).write_text(json.dumps({"ts": time.time() - 60, "mode": "idle"}))
    assert client.get("/api/status").json()["stale"] is True


def test_health_does_not_crash(client):
    ipc.write_status({"mode": "idle", "providers": {"adsblol": {"last_success": time.time(), "calls": 3, "failures": 0}}})
    r = client.get("/api/health")
    assert r.status_code == 200
    h = r.json()
    for key in ("hostname", "ips", "cpu_temp_c", "throttled", "uptime_s", "memory", "disk", "version", "renderer",
                "network"):
        assert key in h
    assert h["renderer"]["running"] is True and "adsblol" in h["renderer"]["providers"]


def test_decode_throttled():
    d = health.decode_throttled(0x50005)
    assert d["flags"]["undervoltage_now"] and d["flags"]["throttled_now"]
    assert d["flags"]["undervoltage_since_boot"] and d["flags"]["throttled_since_boot"]
    assert not d["flags"]["soft_temp_limit_now"] and not d["ok"] and d["problem_now"]
    assert health.decode_throttled(0)["ok"]
    d = health.decode_throttled(0x50000)
    assert not d["problem_now"] and d["active"] == ["undervoltage_since_boot", "throttled_since_boot"]


def test_commands(client):
    assert client.post("/api/commands", json={"cmd": "show_ip"}, headers=H).status_code == 200
    assert client.post("/api/commands", json={"cmd": "test_pattern", "args": {"seconds": 9999}}, headers=H).status_code == 200
    assert client.post("/api/commands", json={"cmd": "restart"}, headers=H).json()["via"] == "ipc"
    assert client.post("/api/commands", json={"cmd": "rm -rf"}, headers=H).status_code == 400
    cmds = ipc.take_commands()
    assert sorted(c["cmd"] for c in cmds) == ["restart", "show_ip", "test_pattern"]
    assert next(c for c in cmds if c["cmd"] == "test_pattern")["args"]["seconds"] == 300


def test_reboot_simulated_on_dev(client, monkeypatch):
    monkeypatch.setattr(services, "_on_pi", lambda: False)
    assert client.post("/api/system/reboot", headers=H).json() == {"ok": True, "simulated": True}


# ----------------------------------------------------------------- updates

def test_update_simulated_on_dev(client, monkeypatch):
    monkeypatch.setattr(services, "_on_pi", lambda: False)
    r = client.get("/api/update/check", headers=H).json()
    assert r["available"] is False and r["simulated"] is True
    assert client.post("/api/update/install").status_code == 403  # CSRF header missing
    assert client.post("/api/update/install", headers=H).json()["ok"] is True
    # while it runs: a second install is refused, the check says busy
    assert client.post("/api/update/install", headers=H).status_code == 409
    assert wait_for(lambda: client.get("/api/update/status").json().get("phase") == "done")


def test_update_check_single_flight_and_cache(client, monkeypatch):
    calls, gate = [], threading.Event()

    def slow_check():
        calls.append(1)
        gate.wait(2)
        return {"current": "a", "latest": "b", "available": True}

    monkeypatch.setattr(services, "update_check", slow_check)
    app = webapp.create_app()
    with TestClient(app, base_url=BASE) as c:
        results = []
        t = threading.Thread(target=lambda: results.append(c.get("/api/update/check", headers=H)))
        t.start()
        assert wait_for(lambda: calls)
        r2 = c.get("/api/update/check", headers=H)  # concurrent -> busy, no second git fetch
        assert r2.status_code == 503 and r2.json()["detail"] == "busy"
        gate.set()
        t.join()
        assert results[0].status_code == 200 and results[0].json()["available"] is True
        assert c.get("/api/update/check", headers=H).json()["latest"] == "b"  # cached
        assert len(calls) == 1


def test_update_check_busy_from_script(client, monkeypatch):
    monkeypatch.setattr(services, "update_check", lambda: {"error": "busy"})
    with TestClient(webapp.create_app(), base_url=BASE) as c:
        assert c.get("/api/update/check", headers=H).status_code == 503


def test_update_install_does_not_clobber_running_state(client, monkeypatch):
    services._write_state("installing", "Installing abc")
    monkeypatch.setattr(services, "_updates_real", lambda: True)
    monkeypatch.setattr(services, "_sudo", lambda *a, **k: pytest.fail("must not start a second update"))
    r = client.post("/api/update/install", headers=H)
    assert r.status_code == 409 and r.json()["busy"] is True
    assert services.update_state()["phase"] == "installing"
    assert client.get("/api/update/check", headers=H).status_code == 503


def test_update_install_unit_exists(client, monkeypatch):
    import subprocess

    services._write_state("done", "old")
    monkeypatch.setattr(services, "_updates_real", lambda: True)
    monkeypatch.setattr(services, "_sudo", lambda *a, **k: subprocess.CompletedProcess(
        a, 1, "", "Failed to start transient service unit: Unit flightwall-update.service already exists."))
    r = client.post("/api/update/install", headers=H)
    assert r.status_code == 409 and r.json()["busy"] is True
    assert services.update_state()["phase"] == "done"  # not overwritten with "failed"


# ----------------------------------------------------------------- geocode

def test_parse_coords():
    assert parse_coords("47.37, 8.54") == (47.37, 8.54)
    assert parse_coords("47.37 8.54") == (47.37, 8.54)
    assert parse_coords("-33.9;151.2") == (-33.9, 151.2)
    assert parse_coords("Zurich") is None
    assert parse_coords("95, 8") is None


def test_geocode_coords_and_cache(client, monkeypatch):
    calls = []

    def fake_fetch(self, url):
        calls.append(url)
        return [{"display_name": "Zürich, Switzerland", "lat": "47.37", "lon": "8.54"}]

    monkeypatch.setattr(Geocoder, "fetch", fake_fetch)
    r = client.get("/api/geocode", params={"q": "47.1, 8.2"}, headers=H)
    assert r.json()["results"][0]["lat"] == 47.1 and not calls
    r = client.get("/api/geocode", params={"q": "Zurich"}, headers=H)
    assert r.json()["results"][0]["label"].startswith("Zürich")
    client.get("/api/geocode", params={"q": "zurich"}, headers=H)
    assert len(calls) == 1
    assert client.get("/api/geocode", params={"q": "ab"}, headers=H).status_code == 400


def test_geocode_busy_does_not_queue(monkeypatch):
    gate, started = threading.Event(), threading.Event()

    def slow_fetch(self, url):
        started.set()
        gate.wait(2)
        return []

    monkeypatch.setattr(Geocoder, "fetch", slow_fetch)
    g = Geocoder()
    t = threading.Thread(target=lambda: g.search("Bern"))
    t.start()
    assert started.wait(2)
    t0 = time.time()
    with pytest.raises(GeocodeBusy):
        g.search("Basel")
    assert time.time() - t0 < 0.5  # answered at once, not after the slow fetch
    gate.set()
    t.join()


def test_geocode_offline_and_disabled(client, monkeypatch):
    def boom(self, url):
        raise OSError("no network")

    monkeypatch.setattr(Geocoder, "fetch", boom)
    r = client.get("/api/geocode", params={"q": "Bern"}, headers=H)
    assert r.status_code == 400 and "coordinates" in r.json()["detail"]
    monkeypatch.setenv("FLIGHTWALL_GEOCODER_URL", "off")
    assert client.get("/api/geocode", params={"q": "Basel"}, headers=H).status_code == 400


# ----------------------------------------------------------------- wifi (mock)

def test_wifi_mock_flow(client):
    w = client.get("/api/wifi").json()
    assert w["mock"] is True and w["current"]["ssid"] == "MockHome"
    nets = client.get("/api/wifi/scan", headers=H).json()["networks"]
    assert nets[0]["in_use"]
    assert client.post("/api/wifi/connect", json={"ssid": "Neighbour 5G", "password": "short"}, headers=H).status_code == 400
    r = client.post("/api/wifi/connect", json={"ssid": "Neighbour 5G", "password": "longenough"}, headers=H)
    assert r.status_code == 200 and r.json()["queued"] is True
    assert client.get("/api/wifi").json()["current"]["ssid"] == "Neighbour 5G"
    saved = client.get("/api/wifi").json()["saved"]
    active = next(s for s in saved if s["active"])
    assert client.post("/api/wifi/forget", json={"uuid": active["uuid"]}, headers=H).status_code == 400
    old = next(s for s in saved if s["name"] == "Old Office")
    assert client.post("/api/wifi/forget", json={"uuid": old["uuid"]}, headers=H).status_code == 200


def test_network_validation_and_terse_parsing():
    assert network.split_terse(r"yes:My\:Net:70") == ["yes", "My:Net", "70"]
    assert network.split_terse(r"*:back\\slash:5:WPA2") == ["*", "back\\slash", "5", "WPA2"]
    with pytest.raises(network.NetworkError):
        network.validate_ssid("x" * 33)
    with pytest.raises(network.NetworkError):
        network.validate_ssid("bad\nname")
    with pytest.raises(network.NetworkError):
        network.validate_password("äöüäöüäöü")
    assert network.validate_password("a" * 64) == "a" * 64
    assert network.validate_password("") == ""
    assert network.validate_static("192.168.1.50", "192.168.1.1", "1.1.1.1, 8.8.8.8") == \
        ("192.168.1.50/24", "192.168.1.1", ["1.1.1.1", "8.8.8.8"])
    with pytest.raises(network.NetworkError):
        network.validate_static("192.168.1.255/24", "192.168.1.1", "")
    with pytest.raises(network.NetworkError):
        network.validate_static("192.168.1.50/24", "192.168.1.1", "not-an-ip")
    for open_ in ("open", "", "--", None, "OPEN"):
        assert network.normalize_security(open_) == ""
    assert network.normalize_security("WPA2") == "WPA2"


# ----------------------------------------------------------------- static IP with rollback

def _static_state(client):
    return client.get("/api/network/static-ip").json()


def test_static_ip_confirm_persists(client):
    r = client.post("/api/network/static-ip", json={"enabled": True, "address": "192.168.1.50/24",
                                                     "gateway": "192.168.1.1", "dns": ""}, headers=H)
    assert r.status_code == 200 and r.json()["new_url"] == "http://192.168.1.50/"
    assert r.json()["confirm_within_s"] == 120
    assert not cfgmod.load_config().network.static_ip_enabled  # not persisted before confirmation
    assert wait_for(lambda: _static_state(client)["state"] == "waiting_confirm")
    assert network._mock.static["address"] == "192.168.1.50/24"
    assert 0 < _static_state(client)["seconds_left"] <= 120
    r = client.post("/api/network/static-ip/confirm", headers=H)
    assert r.status_code == 200
    cfg = cfgmod.load_config()
    assert cfg.network.static_ip_enabled and cfg.network.static_ip == "192.168.1.50/24"
    assert client.post("/api/network/static-ip/confirm", headers=H).status_code == 400  # nothing pending


def test_static_ip_rolls_back_without_confirmation(client, monkeypatch):
    monkeypatch.setattr(network, "STATIC_CONFIRM_S", 0.3)
    client.post("/api/network/static-ip", json={"enabled": True, "address": "192.168.1.50/24",
                                                 "gateway": "192.168.1.1"}, headers=H)
    assert wait_for(lambda: _static_state(client)["state"] == "reverted")
    assert network._mock.static is None  # back to automatic, as before
    assert not cfgmod.load_config().network.static_ip_enabled
    assert client.post("/api/network/static-ip/confirm", headers=H).status_code == 400


def test_static_ip_apply_error_is_reported(client):
    network._mock.fail_apply = True
    client.post("/api/network/static-ip", json={"enabled": True, "address": "192.168.1.50/24",
                                                 "gateway": "192.168.1.1"}, headers=H)
    assert wait_for(lambda: _static_state(client)["state"] == "failed")
    assert "Simulated failure" in _static_state(client)["error"]


def test_static_ip_validation_and_disable(client):
    r = client.post("/api/network/static-ip", json={"enabled": True, "address": "192.168.1.50/24",
                                                     "gateway": "10.0.0.1"}, headers=H)
    assert r.status_code == 400
    cfg = cfgmod.load_config()
    cfg.network.static_ip_enabled = True
    cfgmod.save_config(cfg)
    assert client.post("/api/network/static-ip", json={"enabled": False}, headers=H).status_code == 200
    assert not cfgmod.load_config().network.static_ip_enabled
    assert wait_for(lambda: _static_state(client)["state"] == "confirmed")


# ----------------------------------------------------------------- netwatch contract / captive portal

def _net_state(**kw):
    (ipc.paths.run_dir() / "network.json").write_text(json.dumps(kw))


def test_join_writes_request_file(client):
    r = client.post("/api/wifi/connect", json={"ssid": "Home Net", "password": "correct horse", "hidden": True},
                    headers=H)
    assert r.status_code == 200 and r.json() == {"ok": True, "queued": True, "ssid": "Home Net"}
    f = ipc.paths.inbox_dir() / "wifi_join.json"
    req = json.loads(f.read_text())
    assert req["ssid"] == "Home Net" and req["password"] == "correct horse" and req["hidden"] is True
    if os.name == "posix":
        assert stat.S_IMODE(f.stat().st_mode) == 0o640
    f.unlink()
    assert client.post("/api/wifi/connect", json={"ssid": "", "password": "x"}, headers=H).status_code == 400
    assert not f.exists()


def test_captive_probes_redirect(client):
    for path in ("/generate_204", "/hotspot-detect.html", "/connecttest.txt", "/ncsi.txt"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"].endswith("/#wifi")


def test_hotspot_mode(client):
    _net_state(mode="hotspot", ssid="FlightWall-Setup", ip="10.42.0.1", hotspot_ssid="FlightWall-Setup",
               hotspot_password="secret-pw", join={"ssid": "Home", "state": "failed", "error": "wrong password",
                                                   "ts": time.time()})
    (ipc.paths.run_dir() / "scan.json").write_text(json.dumps({"ts": time.time(), "networks": [
        {"ssid": "Weak", "signal": 20, "security": "WPA2"},
        {"ssid": "Strong", "signal": 80, "security": "WPA2"},
        {"ssid": "Strong", "signal": 60, "security": "WPA2"},
        {"ssid": "Cafe", "signal": 50, "security": "open"},
        {"ssid": "", "signal": 90, "security": ""}]}))
    # foreign hosts -> captive redirect (also flightwall.evil.com: never served, only redirected)
    for host in ("connectivitycheck.gstatic.com", "flightwall.evil.com"):
        r = client.get("/", headers={"Host": host}, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == "http://10.42.0.1/#wifi"
    assert client.put("/api/config", json={"display": {"brightness": 20}},
                      headers={**H, "Host": "evil.com"}, follow_redirects=False).status_code == 302
    assert cfgmod.load_config().display.brightness == 50
    r = client.get("/api/wifi/scan", headers=H).json()
    assert r["from_setup_list"] is True
    assert [(n["ssid"], n["signal"], n["security"]) for n in r["networks"]] == \
        [("Strong", 80, "WPA2"), ("Cafe", 50, ""), ("Weak", 20, "WPA2")]
    w = client.get("/api/wifi").json()
    assert w["hotspot"] is True and w["state"]["join"]["state"] == "failed"
    assert "secret-pw" not in json.dumps(w) and "secret-pw" not in client.get("/api/health").text
    assert client.post("/api/wifi/forget", json={"uuid": "66666666-7777-8888-9999-000000000000"},
                       headers=H).status_code == 400
    assert client.post("/api/network/static-ip", json={"enabled": True, "address": "192.168.1.50/24",
                                                        "gateway": "192.168.1.1"}, headers=H).status_code == 400
    assert client.post("/api/wifi/connect", json={"ssid": "Cafe", "password": ""}, headers=H).status_code == 200


def test_activity_heartbeat(client):
    f = ipc.paths.inbox_dir() / "web_activity"
    client.get("/api/status")
    assert f.exists()
    first = f.stat().st_mtime
    os.utime(f, (first - 100, first - 100))
    client.get("/api/status")  # within 30 s of the last touch: not touched again
    assert f.stat().st_mtime == pytest.approx(first - 100)


def test_wifi_scan_single_flight(client, monkeypatch):
    gate, calls = threading.Event(), []

    def slow_scan():
        calls.append(1)
        gate.wait(2)
        return [{"ssid": "A", "signal": 50, "security": "", "in_use": False}]

    monkeypatch.setattr(network, "scan", slow_scan)
    with TestClient(webapp.create_app(), base_url=BASE) as c:
        t = threading.Thread(target=lambda: c.get("/api/wifi/scan", headers=H))
        t.start()
        assert wait_for(lambda: calls)
        assert c.get("/api/wifi/scan", headers=H).status_code == 503  # no stale value yet -> busy
        gate.set()
        t.join()
        assert c.get("/api/wifi/scan", headers=H).json()["networks"][0]["ssid"] == "A"
        assert len(calls) == 1


# ----------------------------------------------------------------- UI fields <-> config schema

def test_every_ui_field_exists_in_config(client):
    import re

    html = (webapp.STATIC_DIR / "index.html").read_text(encoding="utf-8")
    keys = set(re.findall(r'data-k="([a-z0-9_.]+)"', html))
    # toggles wrapped in data-optional hide themselves while the config does not have the key yet
    optional = set(re.findall(r'data-optional><input[^>]*data-k="([a-z0-9_.]+)"', html))
    assert optional == {"display.large_text", "display.radar_landmarks", "matrix.rotate_180"}
    assert {"display.radar_up_deg", "widgets.airline_logos", "widgets.fare_finder", "widgets.fare_currency",
            "data.api_keys.travelpayouts"} <= keys
    pub = client.get("/api/config").json()
    for k in keys:
        node = pub
        parts = k.split(".")
        for p in parts[:-1]:
            node = node[p]
        if parts[-2:-1] == ["api_keys"]:
            continue  # free-form dict: entries exist only once set
        if k in optional and parts[-1] not in node:
            continue
        assert parts[-1] in node, k


def test_radar_and_fun_fields(client):
    r = client.put("/api/config", json={"display": {"radar_up_deg": 225},
                                        "widgets": {"airline_logos": False, "fare_finder": False,
                                                    "fare_currency": "EUR"}}, headers=H)
    assert r.status_code == 200, r.text
    cfg = cfgmod.load_config()
    assert cfg.display.radar_up_deg == 225 and not cfg.widgets.airline_logos
    assert not cfg.widgets.fare_finder and cfg.widgets.fare_currency == "EUR"
    for bad in ({"display": {"radar_up_deg": 360}}, {"display": {"radar_up_deg": -1}},
                {"widgets": {"fare_currency": "JPY"}}):
        assert client.put("/api/config", json=bad, headers=H).status_code == 422, bad


def test_default_mode_order_and_labels(client):
    assert client.get("/api/config").json()["display"]["modes"] == ["overhead", "radar", "board", "stats"]
    modes = client.get("/api/meta").json()["modes"]
    assert {"radar", "fares"} <= set(modes)
    strings = (webapp.STATIC_DIR / "i18n.js").read_text(encoding="utf-8")
    for m in modes:
        assert f"mode_{m}:" in strings and f"mode_{m}_d:" in strings, m


def test_travelpayouts_token_masked_roundtrip(client):
    _set_secrets(keys={"travelpayouts": "tp-real-token"})
    pub = client.get("/api/config").json()
    assert pub["data"]["api_keys"]["travelpayouts"] == "********"
    assert client.put("/api/config", json={"data": {"api_keys": {"travelpayouts": "********"}}}, headers=H).status_code == 200
    assert cfgmod.load_config().data.api_keys["travelpayouts"] == "tp-real-token"
    exp = client.get("/api/config/export").text
    assert "tp-real-token" not in exp
    client.put("/api/config", json={"data": {"api_keys": {"travelpayouts": ""}}}, headers=H)
    assert "travelpayouts" not in cfgmod.load_config().data.api_keys


def test_large_text_toggle(client):
    if "large_text" not in cfgmod.Display.model_fields:
        pytest.skip("config has no display.large_text yet")
    assert client.get("/api/config").json()["display"]["large_text"] is True
    r = client.put("/api/config", json={"display": {"large_text": False}}, headers=H)
    assert r.status_code == 200, r.text
    assert cfgmod.load_config().display.large_text is False


def test_status_passes_current_through(client):
    flight = {"hex": "4b1234", "callsign": "TEST123", "flight": "TS123", "origin": "ZRH", "destination": "LHR"}
    ipc.write_status({"mode": "radar", "flights": [{"hex": "abcdef", "callsign": "OTHER1"}, flight],
                      "current": {"screen": "overhead", "flight": flight}})
    d = client.get("/api/status").json()
    assert d["current"] == {"screen": "overhead", "flight": flight}
    ipc.write_status({"mode": "stats", "current": {"screen": "stats", "flight": None}})
    assert client.get("/api/status").json()["current"]["flight"] is None


def test_live_card_prefers_current():
    js = (webapp.STATIC_DIR / "app.js").read_text(encoding="utf-8")
    body = js[js.index("function renderNow"):]
    assert "st.current" in body and body.index("st.current") < body.index("(st.flights || [])[0]")


def test_side_effect_gets_need_header(client):
    """<img src=http://<device-ip>/api/update/check> from a foreign page must not trigger a root git fetch."""
    for path in ("/api/update/check", "/api/wifi/scan", "/api/geocode?q=Zurich"):
        assert client.get(path).status_code == 403, path
    assert client.get("/api/status").status_code == 200      # plain reads stay open
