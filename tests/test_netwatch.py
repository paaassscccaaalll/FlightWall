"""netwatch pieces that don't need NetworkManager: parsing, join requests, password."""

import json

import pytest

from flightwall.system import netwatch


@pytest.fixture(autouse=True)
def tmp_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTWALL_RUN_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("FLIGHTWALL_CONFIG_DIR", str(tmp_path / "cfg"))
    return tmp_path


def test_split_terse_unescapes_colons():
    assert netwatch.split_terse(r"Cafe\:Gast:72:WPA2") == ["Cafe:Gast", "72", "WPA2"]
    assert netwatch.split_terse(r"back\\slash:1:") == ["back\\slash", "1", ""]


def _write_req(tmp_dirs, **req):
    d = tmp_dirs / "run"
    d.mkdir(exist_ok=True)
    (d / "wifi_join.json").write_text(json.dumps(req))


def test_join_request_is_consumed(tmp_dirs):
    _write_req(tmp_dirs, ssid="Home", password="secretpw", hidden=False)
    req = netwatch.take_join_request()
    assert req == {"ssid": "Home", "password": "secretpw", "hidden": False}
    assert not (tmp_dirs / "run" / "wifi_join.json").exists()
    assert netwatch.take_join_request() is None


@pytest.mark.parametrize("ssid,pw", [("", "secretpw"), ("x" * 33, "secretpw"), ("Home", "short"), ("Home", "p" * 64)])
def test_invalid_join_request_reported_not_attempted(tmp_dirs, ssid, pw):
    _write_req(tmp_dirs, ssid=ssid, password=pw)
    req = netwatch.take_join_request()
    assert req["invalid"]
    ok, msg = netwatch.do_join(req)
    assert not ok and "not valid" in msg


def test_open_network_allowed(tmp_dirs):
    _write_req(tmp_dirs, ssid="Open", password="")
    assert not netwatch.take_join_request().get("invalid")


def test_corrupt_join_request_ignored_and_removed(tmp_dirs):
    d = tmp_dirs / "run"
    d.mkdir(exist_ok=True)
    (d / "wifi_join.json").write_text("{not json")
    assert netwatch.take_join_request() is None
    assert not (d / "wifi_join.json").exists()


def test_hotspot_password_generated_once(tmp_dirs):
    pw = netwatch.hotspot_password()
    assert len(pw) == 8 and pw.isalnum()
    assert netwatch.hotspot_password() == pw


def test_scan_parsing_dedupes_and_sorts(monkeypatch):
    out = "Home:40:WPA2\nHome:70:WPA2\n:90:WPA2\nCafe\\:Gast:55:\n"
    monkeypatch.setattr(netwatch, "nmcli", lambda *a, **k: (0, out))
    nets = netwatch.scan()
    assert nets == [{"ssid": "Home", "signal": 70, "security": "WPA2"},
                    {"ssid": "Cafe:Gast", "signal": 55, "security": "open"}]


def test_publish_and_read_state(tmp_dirs):
    pub = netwatch.Publisher("abcdefgh")
    pub("client", "Home", "192.168.1.20", "FlightWall-Setup")
    s = netwatch.read_network_state()
    assert s["mode"] == "client" and s["ip"] == "192.168.1.20" and s["join"] is None
