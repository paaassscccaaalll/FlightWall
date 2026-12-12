"""netwatch pieces that don't need NetworkManager: parsing, join requests, password."""

import json

import pytest

from flightwall.system import netwatch


@pytest.fixture(autouse=True)
def tmp_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTWALL_RUN_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("FLIGHTWALL_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("FLIGHTWALL_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("FLIGHTWALL_INBOX_DIR", raising=False)
    return tmp_path


def test_split_terse_unescapes_colons():
    assert netwatch.split_terse(r"Cafe\:Gast:72:WPA2") == ["Cafe:Gast", "72", "WPA2"]
    assert netwatch.split_terse(r"back\\slash:1:") == ["back\\slash", "1", ""]


def _write_req(tmp_dirs, **req):
    d = tmp_dirs / "run" / "inbox"
    d.mkdir(parents=True, exist_ok=True)
    (d / "wifi_join.json").write_text(json.dumps(req))


def test_join_request_is_consumed(tmp_dirs):
    _write_req(tmp_dirs, ssid="Home", password="secretpw", hidden=False)
    req = netwatch.take_join_request()
    assert req == {"ssid": "Home", "password": "secretpw", "hidden": False}
    assert not (tmp_dirs / "run" / "inbox" / "wifi_join.json").exists()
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
    d = tmp_dirs / "run" / "inbox"
    d.mkdir(parents=True, exist_ok=True)
    (d / "wifi_join.json").write_text("{not json")
    assert netwatch.take_join_request() is None
    assert not (d / "wifi_join.json").exists()


def test_hotspot_password_generated_once(tmp_dirs):
    pw = netwatch.hotspot_password()
    assert len(pw) == 12 and pw.isalnum()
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


class FakeNM:
    """Minimal NetworkManager stand-in: profiles by uuid, join succeeds only with the right psk."""

    def __init__(self, correct_psk):
        self.correct = correct_psk
        self.profiles = {"u-home": {"name": "preconfigured", "ssid": "Home", "psk": "goodpass1"}}
        self.active = None
        self.n = 0
        self.calls = []

    def __call__(self, *a, timeout=20):
        self.calls.append(a)
        if a[:2] == ("connection", "add"):
            self.n += 1
            kv = dict(zip(a[2::2], a[3::2]))
            self.profiles[f"u-new{self.n}"] = {"name": kv["con-name"], "ssid": kv["ssid"], "psk": kv.get("wifi-sec.psk", "")}
            return 0, "added"
        if a[:3] == ("-t", "-f", "UUID,NAME,TYPE"):
            return 0, "\n".join(f"{u}:{p['name']}:802-11-wireless" for u, p in self.profiles.items())
        if a[:2] == ("-g", "802-11-wireless.ssid"):
            return 0, self.profiles.get(a[-1], {}).get("ssid", "")
        if a[:3] == ("connection", "up", "uuid"):
            p = self.profiles[a[3]]
            if p["psk"] == self.correct:
                self.active = a[3]
                return 0, ""
            return 4, "Error: Connection activation failed: Secrets were required, but not provided."
        if a[:3] == ("connection", "delete", "uuid"):
            self.profiles.pop(a[3], None)
            return 0, ""
        if a[:3] == ("connection", "modify", "uuid"):
            self.profiles[a[3]]["name"] = a[-1]
            return 0, ""
        if a[:3] == ("-t", "-f", "GENERAL.CONNECTION,GENERAL.STATE"):
            if self.active:
                return 0, f"GENERAL.CONNECTION:{self.profiles[self.active]['name']}\nGENERAL.STATE:100 (connected)"
            return 0, "GENERAL.CONNECTION:--\nGENERAL.STATE:30 (disconnected)"
        return 0, ""


def test_wrong_password_keeps_existing_profile(monkeypatch):
    nm = FakeNM(correct_psk="goodpass1")
    monkeypatch.setattr(netwatch, "nmcli", nm)
    monkeypatch.setattr(netwatch.time, "sleep", lambda s: None)
    ok, msg = netwatch.do_join({"ssid": "Home", "password": "typo-pass", "hidden": False})
    assert not ok and "password" in msg
    assert list(nm.profiles) == ["u-home"]          # good credentials untouched, temp profile removed
    assert not any(c[:2] == ("connection", "delete") and "u-home" in c for c in nm.calls)


def test_successful_join_replaces_old_profile_by_uuid(monkeypatch):
    nm = FakeNM(correct_psk="newpass99")
    monkeypatch.setattr(netwatch, "nmcli", nm)
    monkeypatch.setattr(netwatch.time, "sleep", lambda s: None)
    ok, _ = netwatch.do_join({"ssid": "Home", "password": "newpass99", "hidden": False})
    assert ok
    assert list(nm.profiles) == ["u-new1"] and nm.profiles["u-new1"]["name"] == "Home"


def test_keyword_ssid_only_addressed_by_uuid(monkeypatch):
    nm = FakeNM(correct_psk="secretpw")
    monkeypatch.setattr(netwatch, "nmcli", nm)
    monkeypatch.setattr(netwatch.time, "sleep", lambda s: None)
    netwatch.do_join({"ssid": "help", "password": "wrongpass", "hidden": False})
    for c in nm.calls:
        if c[:2] in (("connection", "up"), ("connection", "delete"), ("connection", "modify")):
            assert c[2] in ("uuid", "FlightWall-Setup"), c


def _symlink_or_skip(link, target):
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available here")


def test_join_request_symlink_is_refused(tmp_dirs):
    """The web user must not make root read an arbitrary file via a symlink."""
    secret = tmp_dirs / "shadow"
    secret.write_text(json.dumps({"ssid": "Leak", "password": "rootsecret"}))
    d = tmp_dirs / "run" / "inbox"
    d.mkdir(parents=True, exist_ok=True)
    _symlink_or_skip(d / "wifi_join.json", secret)
    assert netwatch.take_join_request() is None
    assert secret.exists()                               # target untouched, link removed
    assert not (d / "wifi_join.json").is_symlink()


def test_hotspot_password_lives_in_state_dir_and_ignores_symlink(tmp_dirs):
    (tmp_dirs / "state").mkdir()
    secret = tmp_dirs / "shadow"
    secret.write_text("rootpasswordhash123\n")
    _symlink_or_skip(tmp_dirs / "state" / "hotspot_password", secret)
    pw = netwatch.hotspot_password()
    assert pw != "rootpasswordhash123" and len(pw) == 12
    assert secret.read_text() == "rootpasswordhash123\n"  # replaced the link, not the target


def test_nmcli_log_redacts_passwords():
    assert netwatch._redact(["connection", "add", "wifi-sec.psk", "hunter22", "ssid", "Home"]) == \
        ["connection", "add", "wifi-sec.psk", "***", "ssid", "Home"]
