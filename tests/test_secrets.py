"""Secrets file: merged into the config at load time, never written to config.json."""

import json

import pytest

from flightwall import config as cfgmod


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTWALL_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("FLIGHTWALL_SECRETS_FILE", raising=False)
    return tmp_path


def _secrets(d, **data):
    (d / "secrets.json").write_text(json.dumps(data))


def test_secrets_merged_on_load(dirs):
    _secrets(dirs, api_keys={"travelpayouts": "tok123", "adsblol": ""},
             opensky={"client_id": "cid", "client_secret": "csec"})
    c = cfgmod.load_config()
    assert c.data.api_keys == {"travelpayouts": "tok123"}
    assert c.data.opensky.client_id == "cid" and c.data.opensky.client_secret == "csec"


def test_secrets_never_saved_to_config(dirs):
    _secrets(dirs, api_keys={"travelpayouts": "tok123"}, opensky={"client_secret": "csec"})
    c = cfgmod.load_config()
    c.display.brightness = 40
    cfgmod.save_config(c)
    raw = (dirs / "config.json").read_text()
    assert "tok123" not in raw and "csec" not in raw
    again = cfgmod.load_config()
    assert again.display.brightness == 40 and again.data.api_keys["travelpayouts"] == "tok123"


def test_config_value_wins_and_is_kept(dirs):
    _secrets(dirs, api_keys={"travelpayouts": "fromfile"})
    c = cfgmod.load_config()
    c.data.api_keys = {"travelpayouts": "fromui"}
    cfgmod.save_config(c)
    assert cfgmod.load_config().data.api_keys["travelpayouts"] == "fromui"


@pytest.mark.parametrize("content", ["", "{broken", "[]", '{"api_keys": "x", "opensky": 5}'])
def test_broken_secrets_file_ignored(dirs, content):
    (dirs / "secrets.json").write_text(content)
    assert cfgmod.load_config().data.api_keys == {}


def test_secrets_masked_for_browser(dirs):
    _secrets(dirs, api_keys={"travelpayouts": "tok123"})
    assert "tok123" not in json.dumps(cfgmod.load_config().public_dict())


def test_watcher_notices_secrets_change(dirs):
    w = cfgmod.ConfigWatcher()
    import os, time
    _secrets(dirs, api_keys={"travelpayouts": "new"})
    f = dirs / "secrets.json"
    os.utime(f, (time.time() + 5, time.time() + 5))
    new = w.poll()
    assert new is not None and new.data.api_keys["travelpayouts"] == "new"


# ---- salvage of partially invalid config files (lives here: both are load_config behaviour)

def test_invalid_field_keeps_rest_of_config(dirs):
    good = cfgmod.Config()
    good.location.lat, good.location.lon, good.display.brightness = 46.0, 7.0, 40
    d = good.model_dump()
    d["matrix"]["hardware_mapping"] = "adafruit_hat"   # typo -> invalid
    d["display"]["modes"] = ["overhead", "nonsense"]    # invalid list
    (dirs / "config.json").write_text(json.dumps(d))
    c = cfgmod.load_config()
    assert (c.location.lat, c.location.lon, c.display.brightness) == (46.0, 7.0, 40)
    assert c.matrix.hardware_mapping == "adafruit-hat"
    assert c.display.modes == cfgmod.Config().display.modes
    assert len(list(dirs.glob("config.bad-*.json"))) == 1
    cfgmod.load_config()  # loading again must not pile up backups
    assert len(list(dirs.glob("config.bad-*.json"))) == 1


def test_garbage_config_falls_back_to_defaults(dirs):
    (dirs / "config.json").write_text("{nope")
    assert cfgmod.load_config().location == cfgmod.Config().location
