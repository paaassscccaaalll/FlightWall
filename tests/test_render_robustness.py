"""Renderer robustness: matrix options, hardware backend (fake rgbmatrix), commands,
clock sync, systemd notify, data-layer isolation and long-run boundedness."""

from __future__ import annotations

import json
import sys
import threading
import time
import types
from datetime import datetime

import pytest
from PIL import Image
from pydantic import ValidationError

from flightwall import ipc, paths
from flightwall.config import BRIGHTNESS_HARD_MAX, Config, Matrix, load_config
from flightwall.models import Aircraft, AircraftInfo, Flight
from flightwall.render import draw, fonts, samples, sysd
from flightwall.render import flightinfo as fi
from flightwall.render.scheduler import effective_brightness


@pytest.fixture
def tmp_dirs(tmp_path, monkeypatch):
    for env, sub in (("FLIGHTWALL_CONFIG_DIR", "cfg"), ("FLIGHTWALL_RUN_DIR", "run"),
                     ("FLIGHTWALL_CACHE_DIR", "cache")):
        monkeypatch.setenv(env, str(tmp_path / sub))
    # no network in tests: the renderer's weather cache gets a provider that knows nothing
    from flightwall.render import app as _app
    from flightwall.render.context import WeatherCache
    monkeypatch.setattr(_app, "WeatherCache", lambda: WeatherCache(fn=lambda lat, lon: None))
    return tmp_path


# ------------------------------------------------------------------ fake rgbmatrix

class _Opts:
    def __init__(self):
        self.drop_privileges = True
        self.led_rgb_sequence = "RGB"
        self.pwm_dither_bits = 0
        self.disable_hardware_pulsing = False


class _Canvas:
    def __init__(self):
        self.brightness = 100
        self.images = 0
        self.clears = 0

    def SetImage(self, img, x=0, y=0, unsafe=True):
        assert img.mode == "RGB"
        self.images += 1
        self.last = img

    def Clear(self):
        self.clears += 1


class _Matrix:
    instances: list = []

    def __init__(self, options):
        self.options = options
        self.width = options.cols * options.chain_length
        self.height = options.rows * options.parallel
        self.brightness = options.brightness
        self.canvas = _Canvas()
        self.cleared = 0
        _Matrix.instances.append(self)

    def CreateFrameCanvas(self):
        return self.canvas

    def SwapOnVSync(self, c):
        return c

    def Clear(self):
        self.cleared += 1


@pytest.fixture
def fake_rgbmatrix(monkeypatch):
    mod = types.ModuleType("rgbmatrix")
    mod.RGBMatrixOptions = _Opts
    mod.RGBMatrix = _Matrix
    _Matrix.instances = []
    monkeypatch.setitem(sys.modules, "rgbmatrix", mod)
    return mod


def test_hardware_backend_options_and_brightness_cap(fake_rgbmatrix):
    from flightwall.render.backends import HardwareBackend, RestartRequired, create_backend
    m = Matrix(hardware_mapping="adafruit-hat-pwm", gpio_slowdown=3, pwm_bits=9, led_rgb_sequence="bgr",
               panel_type="fm6126a", pwm_dither_bits=1, disable_hardware_pulsing=True, multiplexing=2,
               row_address_type=1, scan_mode=1, limit_refresh_rate_hz=120)
    be = create_backend(m, preview=False, brightness=95)
    assert isinstance(be, HardwareBackend)
    o = _Matrix.instances[-1].options
    assert o.hardware_mapping == "adafruit-hat-pwm" and o.gpio_slowdown == 3 and o.pwm_bits == 9
    assert o.led_rgb_sequence == "BGR" and o.panel_type == "FM6126A" and o.pwm_dither_bits == 1
    assert o.disable_hardware_pulsing is True and o.drop_privileges is False
    assert (o.multiplexing, o.row_address_type, o.scan_mode, o.limit_refresh_rate_hz) == (2, 1, 1, 120)
    assert o.rows == 64 and o.cols == 128
    assert o.brightness == BRIGHTNESS_HARD_MAX  # 95 requested -> capped
    mx = be.matrix
    be.set_brightness(250)
    assert mx.brightness == BRIGHTNESS_HARD_MAX and mx.canvas.brightness == BRIGHTNESS_HARD_MAX
    be.set_brightness(20)
    assert mx.brightness == 20
    be.show(Image.new("RGB", (128, 64)))
    assert mx.canvas.images == 1
    be.set_brightness(0)          # night "off"
    be.show(Image.new("RGB", (128, 64), (255, 0, 0)))
    assert mx.canvas.clears == 1 and mx.canvas.images == 1
    # live fields do not need a restart, hardware fields do (no in-process re-init)
    be.reconfigure(m.model_copy(update={"fps": 20}))
    with pytest.raises(RestartRequired):
        be.reconfigure(m.model_copy(update={"gpio_slowdown": 4}))
    assert len(_Matrix.instances) == 1
    be.close()
    assert mx.cleared >= 1


def test_renderer_exits_for_restart_on_matrix_change(fake_rgbmatrix, tmp_dirs, monkeypatch):
    from flightwall.render import app
    monkeypatch.setattr(app, "make_tracker", lambda cfg, fake: samples.SampleTracker(cfg))
    r = app.Renderer(None, emulator=False, preview=False)
    assert r.backend.name == "hardware"
    cfg = Config()
    cfg.display.brightness = 30
    r.apply_config(cfg)                    # brightness only: stays live
    assert not r.stop_requested
    cfg2 = Config()
    cfg2.matrix.hardware_mapping = "regular"
    r.apply_config(cfg2)
    assert r.stop_requested and r.exit_code == app.EXIT_RESTART
    assert len(_Matrix.instances) == 1     # never re-initialised in-process


# ------------------------------------------------------------------ matrix config validation

@pytest.mark.parametrize("bad", [
    {"hardware_mapping": "adafruit_hat"}, {"hardware_mapping": "adafruithat"},
    {"panel_type": "FM9999"}, {"led_rgb_sequence": "RRG"}, {"multiplexing": 25},
    {"multiplexing": -1}, {"row_address_type": 6}, {"scan_mode": 2}, {"pwm_dither_bits": 3},
    {"rows": 0}, {"parallel": 4},
])
def test_matrix_rejects_values_upstream_would_abort_on(bad):
    with pytest.raises(ValidationError):
        Matrix(**bad)


def test_matrix_accepts_known_values():
    for hm in ("regular", "adafruit-hat", "adafruit-hat-pwm", "regular-pi1", "classic", "classic-pi1",
               "compute-module"):
        assert Matrix(hardware_mapping=hm).hardware_mapping == hm
    assert Matrix(panel_type="fm6127").panel_type == "FM6127"
    assert Matrix(panel_type="").panel_type == ""
    assert Matrix(led_rgb_sequence="gbr").led_rgb_sequence == "GBR"
    d = Matrix()
    assert d.led_rgb_sequence == "RGB" and d.pwm_dither_bits == 0 and d.disable_hardware_pulsing is False


def test_load_config_survives_bad_matrix_and_unreadable_file(tmp_dirs):
    p = paths.config_dir() / "config.json"
    p.write_text(json.dumps({"matrix": {"hardware_mapping": "typo"}}))
    cfg = load_config(p)
    assert cfg.matrix.hardware_mapping == "adafruit-hat"
    d = paths.config_dir() / "dir_as_config.json"
    d.mkdir()
    assert load_config(d).matrix.hardware_mapping == "adafruit-hat"   # OSError -> defaults


# ------------------------------------------------------------------ commands + loop

def test_malformed_command_files_are_ignored(tmp_dirs, monkeypatch):
    from flightwall.render import app
    monkeypatch.setattr(app, "make_tracker", lambda cfg, fake: samples.SampleTracker(cfg))
    r = app.Renderer(None, emulator=True, preview=False)
    cdir = paths.inbox_dir()
    payloads = ["{not json", "[1, 2, 3]", '"show_ip"', "null", '{"cmd": 5}', '{"args": {}}',
                '{"cmd": "test_pattern", "args": "x"}', '{"cmd": "test_pattern", "args": {"seconds": "abc"}}',
                '{"cmd": "test_pattern", "args": {"seconds": "inf"}}', '{"cmd": "test_pattern", "args": {"seconds": "nan"}}',
                '{"cmd": "test_pattern", "args": {"seconds": [1]}}', '{"cmd": "no_such_cmd"}',
                '{"cmd": "show_ip", "args": null}']
    for i, p in enumerate(payloads):
        (cdir / f"cmd-{i:03d}.json").write_text(p, encoding="utf-8")
    (cdir / "cmd-bin.json").write_bytes(b"\xff\xfe\x00garbage")
    r.tick(time.monotonic())
    assert not list(cdir.glob("cmd-*.json"))
    assert not r.stop_requested
    for c in (None, 42, "x", {"cmd": None}, {"cmd": "test_pattern", "args": {"seconds": 1e400}}):
        r.handle_command(c, 1.0)
    assert r.scheduler.overlay is not None


def test_loop_backstop_keeps_running(tmp_dirs, monkeypatch):
    from flightwall.render import app
    monkeypatch.setattr(app, "make_tracker", lambda cfg, fake: samples.SampleTracker(cfg))
    r = app.Renderer(None, emulator=True, preview=False)
    calls = {"n": 0}

    def flaky(now):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("tick exploded")
        if calls["n"] >= 3:
            r.request_stop(0)
        return 50

    monkeypatch.setattr(r, "tick", flaky)
    monkeypatch.setattr(r, "start_data_pump", lambda: None)
    assert r.run() == 0
    assert calls["n"] >= 3
    assert any("tick exploded" in e["msg"] for e in r.errors)


def test_night_off_resets_transition(tmp_dirs, monkeypatch):
    from flightwall.render import app
    monkeypatch.setattr(app, "make_tracker", lambda cfg, fake: samples.SampleTracker(cfg))
    r = app.Renderer(None, emulator=True, preview=False)
    seq = iter([50, 50, 0, 50])
    monkeypatch.setattr(app, "effective_brightness", lambda *a, **k: next(seq))
    r.tick(1.0)
    r.tick(1.1)
    r.tick(2.0)
    assert r.mode == "night_off" and r._last_key is None and r._trans_from is None
    r.tick(3.0)
    assert r._trans_from is None  # first morning frame: no fade from a stale image


def test_frame_loop_never_waits_for_the_data_layer(tmp_dirs, monkeypatch):
    from flightwall.render import app

    class Slow(samples.SampleTracker):
        def flights(self):
            time.sleep(1.5)
            return super().flights()

        def stats(self):
            time.sleep(1.5)
            return super().stats()

    monkeypatch.setattr(app, "make_tracker", lambda cfg, fake: Slow(cfg))
    r = app.Renderer(None, emulator=True, preview=False)
    r.start_data_pump()
    try:
        t0 = time.monotonic()
        for i in range(10):
            r.tick(t0 + i * 0.05)
        assert time.monotonic() - t0 < 1.0
    finally:
        r._pump_stop.set()


# ------------------------------------------------------------------ clock + systemd

def test_clock_check(tmp_path, monkeypatch):
    ts = tmp_path / "timesync"
    ts.mkdir()
    c = sysd.ClockCheck(ts, platform="linux")
    assert c.ok(0.0) is False
    (ts / "synchronized").touch()
    assert c.ok(1.0) is False          # re-checked at most every 5 s
    assert c.ok(6.0) is True
    (ts / "synchronized").unlink()
    assert c.ok(100.0) is True         # latched
    assert sysd.ClockCheck(tmp_path / "missing", platform="linux").ok(0.0) is True
    assert sysd.ClockCheck(ts, platform="win32").ok(0.0) is True
    old = time.localtime()
    monkeypatch.setattr(sysd.time, "localtime", lambda *a: time.struct_time((1970,) + tuple(old)[1:]))
    assert sysd.ClockCheck(tmp_path / "missing", platform="win32").ok(0.0) is False


def test_unsynced_clock_never_switches_panel_off_and_hides_time():
    cfg = Config()
    cfg.display.night.action = "off"
    night = datetime(2026, 1, 1, 2, 0)
    assert effective_brightness(cfg, night, clock_ok=True) == 0
    assert effective_brightness(cfg, night, clock_ok=False) > 0
    from flightwall.render.context import Palette, RenderContext
    from flightwall.render.modes import create_all
    img_ok, img_unsynced = Image.new("RGB", (128, 64)), Image.new("RGB", (128, 64))
    scr = create_all()["idle"]
    base = dict(config=cfg, palette=Palette.from_config(cfg), flights=[], stats={}, now=datetime(2026, 1, 1, 12, 34))
    scr.render(img_ok, 0.0, RenderContext(**base, clock_ok=True))
    scr.render(img_unsynced, 0.0, RenderContext(**base, clock_ok=False))
    assert img_ok.tobytes() != img_unsynced.tobytes()


def test_sd_notify(monkeypatch, tmp_path):
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    assert sysd.notify("READY=1") is False
    monkeypatch.setenv("WATCHDOG_USEC", str(30_000_000))
    assert sysd.watchdog_interval() == 5.0
    monkeypatch.setenv("WATCHDOG_USEC", str(4_000_000))
    assert sysd.watchdog_interval() == 2.0
    monkeypatch.setenv("WATCHDOG_USEC", "junk")
    assert sysd.watchdog_interval() == 5.0
    if not sys.platform.startswith("linux"):
        monkeypatch.setenv("NOTIFY_SOCKET", str(tmp_path / "nope"))
        assert sysd.notify("READY=1") is False   # never raises
        return
    import socket
    path = str(tmp_path / "notify.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    srv.bind(path)
    try:
        monkeypatch.setenv("NOTIFY_SOCKET", path)
        assert sysd.notify("WATCHDOG=1") is True
        assert srv.recv(64) == b"WATCHDOG=1"
    finally:
        srv.close()


# ------------------------------------------------------------------ misc fixes

def test_whitespace_manufacturer_does_not_crash():
    f = Flight(aircraft=Aircraft(hex="abcdef", lat=0, lon=0, type_code="ZZZZ"), distance_km=1, bearing_deg=0,
               info=AircraftInfo("abcdef", type_name="Thing 1", manufacturer="   "))
    assert fi.type_long(f) == "THING 1"
    f.info.type_name = "   "
    assert fi.type_long(f) == "ZZZZ"
    f.info.manufacturer = ""
    assert fi.short_airline_name("   ") == ""


def test_45_degree_plane_is_hand_drawn_and_symmetric():
    for size in (11, 13):
        m = draw._shape_mask("plane", size, 1)   # octant 1 = 45 degrees
        assert m.tobytes() == draw._plane_ne(size).tobytes()
        c = size - 1
        for y in range(size):
            for x in range(size):
                assert m.getpixel((x, y)) == m.getpixel((c - y, c - x))
        # the rotated octants are exact transposes of it
        assert draw._shape_mask("plane", size, 3).tobytes() == m.transpose(Image.ROTATE_270).tobytes()


def test_hotspot_ssid_fits_without_scrolling():
    from flightwall.render.context import NetInfo, Palette, RenderContext
    from flightwall.render.modes import create_all
    cfg = Config()
    net = NetInfo(ip="10.42.0.1", hotspot=True, mode="hotspot", hotspot_ssid="FlightWall-Setup",
                  hotspot_password="abcd2345")
    ctx = RenderContext(config=cfg, palette=Palette.from_config(cfg), net=net)
    scr = create_all()["boot_info"]
    a, b = Image.new("RGB", (128, 64)), Image.new("RGB", (128, 64))
    scr.render(a, 0.0, ctx)
    scr.render(b, 9.0, ctx)   # a marquee would have moved by now
    assert a.tobytes() == b.tobytes()


# ------------------------------------------------------------------ long run

class ChurnTracker(samples.SampleTracker):
    """Aircraft come and go constantly; some are rare or squawk 7700."""

    def __init__(self, cfg=None):
        super().__init__(cfg, flights=[])
        self.tick = 0

    def flights(self):
        self.tick += 1
        base = self.tick // 7
        out = []
        for k in range(6):
            n = base + k
            tags = ["rare"] if n % 5 == 0 else (["emergency"] if n % 17 == 0 else [])
            ac = Aircraft(hex=f"{n:06x}", lat=47.0, lon=8.0, callsign=f"TST{n % 10000}",
                          alt_ft=1000 + (n * 37 + self.tick) % 40000, ground_speed_kt=100 + n % 400,
                          track_deg=(n * 13) % 360, squawk="7700" if "emergency" in tags else None)
            out.append(Flight(ac, distance_km=1 + k * 2.5, bearing_deg=0, tags=tags,
                              info=AircraftInfo(ac.hex, f"R-{n % 99999}", "A320")))
        return out


def test_long_run_caches_stay_bounded(tmp_dirs, monkeypatch):
    from flightwall.render import app
    monkeypatch.setattr(app, "make_tracker", lambda cfg, fake: ChurnTracker(cfg))
    r = app.Renderer(None, emulator=True, preview=False)
    t = 0.0
    for i in range(10_000):
        t += 0.5 if i % 2 else 0.05   # mix of smooth frames and big time jumps
        frame = r.render_frame(t)
        assert frame.size == (128, 64)
    assert len(r.scheduler._alerted) <= 501
    assert len(r.errors) <= 20 and not any("render failed" in e["msg"] for e in r.errors)
    for name in fonts.available():
        f = fonts.get(name)
        assert len(f._masks) <= 1025 and len(f._clean) <= 2049
    for fn in (draw._shape_mask, draw._glyph_ink, draw.airline_colors, draw._icon_layers):
        info = fn.cache_info()
        assert info.maxsize is not None and info.currsize <= info.maxsize
    assert len(r.weather._data) <= 64
    assert threading.active_count() < 50


def test_pillow_fast_path_only_for_matching_build(tmp_path):
    import PIL
    from flightwall.render.backends import pillow_fast_path_ok
    mark = tmp_path / ".matrix-built"
    assert not pillow_fast_path_ok(mark)                          # no marker: safe path
    mark.write_text(f"0669a0e pillow-{PIL.__version__}\n")
    assert pillow_fast_path_ok(mark)
    mark.write_text("0669a0e pillow-1.0.0\n")                      # Pillow upgraded since the build
    assert not pillow_fast_path_ok(mark)


def test_rotate_180_is_live_and_preview_stays_upright(fake_rgbmatrix, monkeypatch):
    from PIL import Image
    from flightwall.render.backends import create_backend
    be = create_backend(Matrix(), preview=False, brightness=50)
    exported = []
    monkeypatch.setattr(be, "maybe_export", lambda img: exported.append(img))
    img = Image.new("RGB", (128, 64))
    img.putpixel((0, 0), (200, 0, 0))                    # top-left marker
    be.show(img)
    assert be.matrix.canvas.last.getpixel((0, 0)) == (200, 0, 0)
    be.reconfigure(Matrix(rotate_180=True))               # live: no RestartRequired
    be.show(img)
    assert be.matrix.canvas.last.getpixel((127, 63)) == (200, 0, 0)    # panel: turned around
    assert exported[-1].getpixel((0, 0)) == (200, 0, 0)                # preview: as the viewer sees it
