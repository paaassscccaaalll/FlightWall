"""Web API tests: FastAPI TestClient, temp dirs, no network."""

from __future__ import annotations

import json
import os
import stat
import time

import pytest
from fastapi.testclient import TestClient

from flightwall import config as cfgmod, ipc
from flightwall.system import health, network
from flightwall.web import app as webapp, auth
from flightwall.web.geocode import Geocoder, parse_coords

H = {"X-FlightWall": "1"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTWALL_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("FLIGHTWALL_RUN_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("FLIGHTWALL_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("FLIGHTWALL_NETWORK_MOCK", "1")
    monkeypatch.setattr(network, "_mock", network._Mock())
    monkeypatch.setattr(health, "_cache", None)
    monkeypatch.setattr(auth, "ITERATIONS", 1000)  # fast tests
    with TestClient(webapp.create_app()) as c:
        yield c


def set_pin(c, pin="1234"):
    r = c.post("/api/pin", json={"new_pin": pin}, headers=H)
    assert r.status_code == 200, r.text
    c.cookies.clear()  # behave like another device


# ----------------------------------------------------------------- pages

def test_index_and_dev_pages(client):
    r = client.get("/")
    assert r.status_code == 200 and "FlightWall" in r.text
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert client.get("/dev").status_code == 200
    assert client.get("/static/vendor/leaflet/leaflet.js").status_code == 200
    assert client.get("/static/vendor/leaflet/LICENSE").status_code == 200


# ----------------------------------------------------------------- config

def test_get_config_defaults(client):
    r = client.get("/api/config")
    assert r.status_code == 200
    d = r.json()
    assert d["display"]["brightness"] == 50
    assert d["security"] == {"pin_set": False}
    assert r.headers["cache-control"].startswith("no-store")


def test_put_partial_update_and_persist(client):
    r = client.put("/api/config", json={"display": {"brightness": 60, "night": {"start": "22:30"}}}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["display"]["brightness"] == 60
    saved = cfgmod.load_config()
    assert saved.display.brightness == 60
    assert saved.display.night.start == "22:30"
    assert saved.display.night.end == "07:00"  # untouched sibling kept
    assert saved.location.lat == pytest.approx(47.3769)  # other section untouched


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
    assert client.get("/api/config").json() == before  # nothing saved


def test_put_rejects_unknown_and_protected_sections(client):
    for body in ({"security": {"pin_hash": "x"}}, {"nope": {}}, {"network": {"static_ip": "1.2.3.4/24"}}, {}):
        assert client.put("/api/config", json=body, headers=H).status_code == 422


def test_alt_min_above_max_rejected(client):
    r = client.put("/api/config", json={"location": {"alt_min_ft": 30000, "alt_max_ft": 1000}}, headers=H)
    assert r.status_code == 422


def test_csrf_header_required(client):
    r = client.put("/api/config", json={"display": {"brightness": 40}})
    assert r.status_code == 403
    assert client.post("/api/commands", json={"cmd": "show_ip"}).status_code == 403


def test_secrets_never_returned(client):
    cfg = cfgmod.load_config()
    cfg.data.opensky.client_id = "me"
    cfg.data.opensky.client_secret = "topsecret"
    cfg.security.pin_hash = auth.hash_pin("1234")
    cfgmod.save_config(cfg)
    c = client.get("/api/config").text
    assert "topsecret" not in c and "pbkdf2" not in c
    assert json.loads(c)["data"]["opensky"]["client_secret"] == "********"
    client.post("/api/login", json={"pin": "1234"}, headers=H)
    exp = client.get("/api/config/export").text
    assert "topsecret" not in exp and "pbkdf2" not in exp and "pin_hash" not in exp
    # sending the mask back must not overwrite the real secret
    r = client.put("/api/config", json={"data": {"opensky": {"client_secret": "********"}, "poll_seconds": 15}}, headers=H)
    assert r.status_code == 200
    assert cfgmod.load_config().data.opensky.client_secret == "topsecret"
    assert "topsecret" not in r.text


def test_masked_api_keys_roundtrip(client):
    cfg = cfgmod.load_config()
    cfg.data.api_keys = {"airplaneslive": "realkey123"}
    cfg.data.opensky.client_id = "id"
    cfg.data.opensky.client_secret = "realsecret"
    cfgmod.save_config(cfg)
    pub = client.get("/api/config").json()
    assert pub["data"]["api_keys"] == {"airplaneslive": "********"}
    # browser sends the whole (masked) data section back
    r = client.put("/api/config", json={"data": pub["data"]}, headers=H)
    assert r.status_code == 200 and "realkey123" not in r.text
    cfg = cfgmod.load_config()
    assert cfg.data.api_keys == {"airplaneslive": "realkey123"}
    assert cfg.data.opensky.client_secret == "realsecret"
    # a new value replaces it
    client.put("/api/config", json={"data": {"api_keys": {"airplaneslive": "newkey"}}}, headers=H)
    assert cfgmod.load_config().data.api_keys["airplaneslive"] == "newkey"
    # export has no keys; import of the export (or of masked values) keeps them
    exp = client.get("/api/config/export").json()
    assert exp["data"]["api_keys"] == {"airplaneslive": ""} and "newkey" not in json.dumps(exp)
    assert client.post("/api/config/import", json=exp, headers=H).status_code == 200
    assert cfgmod.load_config().data.api_keys["airplaneslive"] == "newkey"
    assert client.post("/api/config/import", json={"data": pub["data"]}, headers=H).status_code == 200
    cfg = cfgmod.load_config()
    assert cfg.data.api_keys["airplaneslive"] == "newkey" and cfg.data.opensky.client_secret == "realsecret"


# ----------------------------------------------------------------- PIN

def test_pin_flow(client):
    assert client.get("/api/auth").json() == {"pin_set": False, "logged_in": True}
    set_pin(client, "2468")
    assert client.get("/api/auth").json() == {"pin_set": True, "logged_in": False}
    # reading stays open
    assert client.get("/api/config").status_code == 200
    assert client.get("/api/status").status_code == 200
    assert client.get("/api/frame.png").status_code in (200, 404)
    # writing needs the session
    r = client.put("/api/config", json={"display": {"brightness": 40}}, headers=H)
    assert r.status_code == 401 and r.json()["detail"] == "pin_required"
    assert client.get("/api/config/export").status_code == 401
    assert client.post("/api/login", json={"pin": "0000"}, headers=H).status_code == 401
    r = client.post("/api/login", json={"pin": "2468"}, headers=H)
    assert r.status_code == 200
    assert "httponly" in r.headers["set-cookie"].lower() and "samesite=strict" in r.headers["set-cookie"].lower()
    assert client.put("/api/config", json={"display": {"brightness": 40}}, headers=H).status_code == 200
    # change PIN -> old sessions invalid, caller gets a fresh one
    r = client.post("/api/pin", json={"new_pin": "13579"}, headers=H)
    assert r.status_code == 200
    assert client.get("/api/auth").json()["logged_in"] is True
    # logout
    client.post("/api/logout", headers=H)
    assert client.get("/api/auth").json()["logged_in"] is False
    # remove PIN
    client.post("/api/login", json={"pin": "13579"}, headers=H)
    assert client.post("/api/pin", json={"new_pin": None}, headers=H).json()["pin_set"] is False
    assert cfgmod.load_config().security.pin_hash == ""


def test_pin_format_validation(client):
    for bad in ("12", "abcd", "1234567890123"):
        assert client.post("/api/pin", json={"new_pin": bad}, headers=H).status_code == 422


def test_login_rate_limit(client):
    set_pin(client, "1234")
    for _ in range(auth.FAILS_PER_CLIENT):
        assert client.post("/api/login", json={"pin": "9999"}, headers=H).status_code == 401
    r = client.post("/api/login", json={"pin": "1234"}, headers=H)  # even the right PIN is blocked now
    assert r.status_code == 429
    assert r.json()["retry_after"] >= 1
    assert int(r.headers["retry-after"]) >= 1


def test_login_limiter_window_expires():
    lim = auth.LoginLimiter(per_client=2, global_=10, window=0.2)
    lim.fail("a"); lim.fail("a")
    assert lim.retry_after("a") > 0
    assert lim.retry_after("b") == 0
    time.sleep(0.25)
    assert lim.retry_after("a") == 0


def test_hash_and_verify():
    h = auth.hash_pin("4711", iterations=1000)
    assert h.startswith("pbkdf2$1000$")
    assert auth.verify_pin("4711", h)
    assert not auth.verify_pin("4712", h)
    assert not auth.verify_pin("4711", "garbage")
    assert not auth.verify_pin(None, h)


# ----------------------------------------------------------------- import / export / reset

def test_export_import_roundtrip(client):
    client.put("/api/config", json={"location": {"lat": 46.5, "lon": 7.1, "radius_km": 22},
                                    "widgets": {"watchlist": {"registrations": ["hb-jna"]}}}, headers=H)
    r = client.get("/api/config/export")
    assert r.status_code == 200
    assert "attachment" in r.headers["content-disposition"]
    exported = r.json()
    assert "security" not in exported
    # change something, then restore the export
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


def test_import_keeps_pin_and_network(client):
    cfg = cfgmod.load_config()
    cfg.network.static_ip_enabled = True
    cfg.network.static_ip = "192.168.1.50/24"
    cfgmod.save_config(cfg)
    set_pin(client, "1234")
    client.post("/api/login", json={"pin": "1234"}, headers=H)
    r = client.post("/api/config/import", json={"display": {"brightness": 30},
                                                 "network": {"static_ip_enabled": False},
                                                 "security": {"pin_hash": ""}}, headers=H)
    assert r.status_code == 200
    cfg = cfgmod.load_config()
    assert cfg.display.brightness == 30
    assert cfg.security.pin_hash and cfg.network.static_ip == "192.168.1.50/24"


def test_factory_reset(client):
    cfg = cfgmod.load_config()
    cfg.network.hotspot_ssid = "KeepMe"
    cfgmod.save_config(cfg)
    client.put("/api/config", json={"display": {"brightness": 20}}, headers=H)
    set_pin(client)
    client.post("/api/login", json={"pin": "1234"}, headers=H)
    r = client.post("/api/config/factory-reset", json={"keep_network": True}, headers=H)
    assert r.status_code == 200
    cfg = cfgmod.load_config()
    assert cfg.display.brightness == 50 and cfg.security.pin_hash == "" and cfg.network.hotspot_ssid == "KeepMe"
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
    from PIL import Image
    import io

    img = Image.open(io.BytesIO(webapp._placeholder_png()))
    assert img.size == (128, 64)


def test_status_staleness(client):
    assert client.get("/api/status").json()["stale"] is True
    ipc.write_status({"mode": "overhead", "aircraft_in_range": 3})
    d = client.get("/api/status").json()
    assert d["stale"] is False and d["mode"] == "overhead" and d["age_s"] < 5
    p = ipc.paths.run_dir() / ipc.STATUS_FILE
    p.write_text(json.dumps({"ts": time.time() - 60, "mode": "idle"}))
    assert client.get("/api/status").json()["stale"] is True


def test_health_does_not_crash(client):
    ipc.write_status({"mode": "idle", "providers": {"adsblol": {"last_success": time.time(), "calls": 3, "failures": 0}}})
    r = client.get("/api/health")
    assert r.status_code == 200
    h = r.json()
    for key in ("hostname", "ips", "cpu_temp_c", "throttled", "uptime_s", "memory", "disk", "version", "renderer"):
        assert key in h
    assert h["renderer"]["running"] is True
    assert "adsblol" in h["renderer"]["providers"]
    assert h["version"]["version"]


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
    # order not asserted: ipc file names use time.time(), which can tie on Windows
    assert sorted(c["cmd"] for c in cmds) == ["restart", "show_ip", "test_pattern"]
    assert next(c for c in cmds if c["cmd"] == "test_pattern")["args"]["seconds"] == 300


def test_reboot_simulated_on_dev(client, monkeypatch):
    monkeypatch.setattr("flightwall.system.services._on_pi", lambda: False)
    assert client.post("/api/system/reboot", headers=H).json() == {"ok": True, "simulated": True}


def test_update_simulated_on_dev(client, monkeypatch):
    monkeypatch.setattr("flightwall.system.services._on_pi", lambda: False)
    r = client.get("/api/update/check").json()
    assert r["available"] is False and r["simulated"] is True
    assert client.post("/api/update/install").status_code == 403  # CSRF header missing
    assert client.post("/api/update/install", headers=H).json()["ok"] is True
    for _ in range(50):
        if client.get("/api/update/status").json().get("phase") == "done":
            break
        time.sleep(0.1)
    assert client.get("/api/update/status").json()["phase"] == "done"


# ----------------------------------------------------------------- captive portal

def _hotspot(on: bool):
    p = ipc.paths.run_dir() / "network.json"
    p.write_text(json.dumps({"mode": "hotspot" if on else "client", "ssid": "x", "ip": "10.42.0.1",
                             "hotspot_ssid": "FlightWall-Setup", "hotspot_password": "pw-not-exposed"}))


def test_captive_probes_redirect(client):
    for path in ("/generate_204", "/hotspot-detect.html", "/connecttest.txt", "/ncsi.txt"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"].endswith("/#wifi")


def test_foreign_host_redirects_only_in_hotspot_mode(client):
    _hotspot(False)
    assert client.get("/api/config", headers={"Host": "connectivity.example.com"}).status_code == 200
    _hotspot(True)
    r = client.get("/", headers={"Host": "connectivity.example.com"}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "http://10.42.0.1/#wifi"
    for host in ("10.42.0.1", "flightwall.local", "flightwall", "localhost:8080"):
        assert client.get("/api/status", headers={"Host": host}).status_code == 200, host
    # network state shown, hotspot password never sent to the browser
    own = {"Host": "10.42.0.1"}
    assert client.get("/api/wifi", headers=own).json()["state"]["mode"] == "hotspot"
    h = client.get("/api/health", headers=own).text
    assert "pw-not-exposed" not in h and '"hotspot"' in h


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
    r = client.get("/api/geocode", params={"q": "47.1, 8.2"})
    assert r.json()["results"][0]["lat"] == 47.1 and not calls
    r = client.get("/api/geocode", params={"q": "Zurich"})
    assert r.json()["results"][0]["label"].startswith("Zürich")
    client.get("/api/geocode", params={"q": "zurich"})
    assert len(calls) == 1  # cached
    assert client.get("/api/geocode", params={"q": "ab"}).status_code == 400


def test_geocode_offline_and_disabled(client, monkeypatch):
    def boom(self, url):
        raise OSError("no network")

    monkeypatch.setattr(Geocoder, "fetch", boom)
    r = client.get("/api/geocode", params={"q": "Bern"})
    assert r.status_code == 400 and "coordinates" in r.json()["detail"]
    monkeypatch.setenv("FLIGHTWALL_GEOCODER_URL", "off")
    assert client.get("/api/geocode", params={"q": "Basel"}).status_code == 400


# ----------------------------------------------------------------- wifi (mock)

def test_wifi_mock_flow(client):
    w = client.get("/api/wifi").json()
    assert w["mock"] is True and w["current"]["ssid"] == "MockHome"
    nets = client.get("/api/wifi/scan").json()["networks"]
    assert nets[0]["in_use"]
    r = client.post("/api/wifi/connect", json={"ssid": "Neighbour 5G", "password": "short"}, headers=H)
    assert r.status_code == 400
    r = client.post("/api/wifi/connect", json={"ssid": "Neighbour 5G", "password": "longenough"}, headers=H)
    assert r.status_code == 200 and r.json()["queued"] is True
    assert client.get("/api/wifi").json()["current"]["ssid"] == "Neighbour 5G"
    saved = client.get("/api/wifi").json()["saved"]
    active = next(s for s in saved if s["active"])
    assert client.post("/api/wifi/forget", json={"uuid": active["uuid"]}, headers=H).status_code == 400
    old = next(s for s in saved if s["name"] == "Old Office")
    assert client.post("/api/wifi/forget", json={"uuid": old["uuid"]}, headers=H).status_code == 200


def test_wifi_static(client):
    r = client.post("/api/wifi/static", json={"enabled": True, "address": "192.168.1.50/24",
                                             "gateway": "192.168.1.1", "dns": ""}, headers=H)
    assert r.status_code == 200 and r.json()["new_url"] == "http://192.168.1.50/"
    cfg = cfgmod.load_config()
    assert cfg.network.static_ip_enabled and cfg.network.static_ip == "192.168.1.50/24"
    r = client.post("/api/wifi/static", json={"enabled": True, "address": "192.168.1.50/24",
                                             "gateway": "10.0.0.1"}, headers=H)
    assert r.status_code == 400
    assert client.post("/api/wifi/static", json={"enabled": False}, headers=H).status_code == 200
    assert not cfgmod.load_config().network.static_ip_enabled


def test_network_validation_and_terse_parsing():
    assert network.split_terse(r"yes:My\:Net:70") == ["yes", "My:Net", "70"]
    assert network.split_terse(r"*:back\\slash:5:WPA2") == ["*", "back\\slash", "5", "WPA2"]
    with pytest.raises(network.NetworkError):
        network.validate_ssid("x" * 33)
    with pytest.raises(network.NetworkError):
        network.validate_ssid("bad\nname")
    with pytest.raises(network.NetworkError):
        network.validate_password("äöüäöüäöü")
    assert network.validate_password("a" * 64) == "a" * 64  # 64 hex chars = raw PSK
    assert network.validate_password("") == ""  # open network
    assert network.validate_static("192.168.1.50", "192.168.1.1", "1.1.1.1, 8.8.8.8") == \
        ("192.168.1.50/24", "192.168.1.1", ["1.1.1.1", "8.8.8.8"])
    with pytest.raises(network.NetworkError):
        network.validate_static("192.168.1.255/24", "192.168.1.1", "")
    with pytest.raises(network.NetworkError):
        network.validate_static("192.168.1.50/24", "192.168.1.1", "not-an-ip")


# ----------------------------------------------------------------- netwatch contract

def _net_state(**kw):
    (ipc.paths.run_dir() / "network.json").write_text(json.dumps(kw))


def test_join_writes_request_file(client):
    r = client.post("/api/wifi/connect", json={"ssid": "Home Net", "password": "correct horse", "hidden": True},
                    headers=H)
    assert r.status_code == 200 and r.json() == {"ok": True, "queued": True, "ssid": "Home Net"}
    f = ipc.paths.run_dir() / "wifi_join.json"
    req = json.loads(f.read_text())
    assert req["ssid"] == "Home Net" and req["password"] == "correct horse" and req["hidden"] is True
    assert time.time() - req["ts"] < 5
    if os.name == "posix":
        assert stat.S_IMODE(f.stat().st_mode) == 0o640
    # invalid input never reaches the file
    f.unlink()
    assert client.post("/api/wifi/connect", json={"ssid": "", "password": "x"}, headers=H).status_code == 400
    assert not f.exists()


def test_hotspot_mode_scan_and_restrictions(client):
    own = {**H, "Host": "10.42.0.1"}
    _net_state(mode="hotspot", ssid="FlightWall-Setup", ip="10.42.0.1", hotspot_ssid="FlightWall-Setup",
               hotspot_password="secret-pw", join={"ssid": "Home", "state": "failed", "error": "wrong password",
                                                   "ts": time.time()})
    (ipc.paths.run_dir() / "scan.json").write_text(json.dumps({"ts": time.time(), "networks": [
        {"ssid": "Weak", "signal": 20, "security": "WPA2"},
        {"ssid": "Strong", "signal": 80, "security": "WPA2"},
        {"ssid": "Strong", "signal": 60, "security": "WPA2"},
        {"ssid": "", "signal": 90, "security": ""}]}))
    r = client.get("/api/wifi/scan", headers=own).json()
    assert r["from_setup_list"] is True
    assert [(n["ssid"], n["signal"]) for n in r["networks"]] == [("Strong", 80), ("Weak", 20)]
    w = client.get("/api/wifi", headers=own).json()
    assert w["hotspot"] is True and w["state"]["join"]["state"] == "failed"
    assert "secret-pw" not in json.dumps(w)
    assert client.post("/api/wifi/forget", json={"uuid": "66666666-7777-8888-9999-000000000000"},
                       headers=own).status_code == 400
    assert client.post("/api/wifi/static", json={"enabled": True, "address": "192.168.1.50/24",
                                                "gateway": "192.168.1.1"}, headers=own).status_code == 400
    # joining still works (queued)
    assert client.post("/api/wifi/connect", json={"ssid": "Strong", "password": "longenough"},
                       headers=own).status_code == 200
    # back in client mode: live scan again
    _net_state(mode="client", ssid="MockHome", ip="192.168.1.42", hotspot_ssid="FlightWall-Setup")
    assert client.get("/api/wifi/scan").json()["from_setup_list"] is False


def test_activity_heartbeat(client):
    f = ipc.paths.run_dir() / "web_activity"
    client.get("/api/status")
    assert f.exists()
    first = f.stat().st_mtime
    os.utime(f, (first - 100, first - 100))
    client.get("/api/status")  # within 30 s of the last touch: not touched again
    assert f.stat().st_mtime == pytest.approx(first - 100)
