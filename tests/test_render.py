"""Renderer tests: no network, no hardware. Snapshots go to var/snapshots (gitignored)."""

from __future__ import annotations

from datetime import datetime

import pytest
from PIL import Image

from flightwall import paths
from flightwall.config import BRIGHTNESS_HARD_MAX, Config
from flightwall.render import draw, fonts, samples
from flightwall.render import flightinfo as fi
from flightwall.render.context import NetInfo, Palette, RenderContext
from flightwall.render.modes import create_all
from flightwall.render.modes.boot_info import qr_mask, setup_url, wifi_qr
from flightwall.render.modes.overhead import render_flight
from flightwall.render.scheduler import Scheduler, effective_brightness, in_window, is_night


class FakeWeather:
    def get(self, lat, lon):
        return {"temp_c": 4.2, "weather_code": 61, "is_day": True, "utc_offset_seconds": -5 * 3600}


def make_ctx(flights=None, cfg=None, **kw) -> RenderContext:
    cfg = cfg or Config()
    base = dict(config=cfg, palette=Palette.from_config(cfg),
                flights=samples.all_samples() if flights is None else flights,
                stats=samples.sample_stats(), now=datetime(2026, 12, 24, 23, 30), mono=50.0,
                net=NetInfo(ip="192.168.1.20", mode="client"), weather=FakeWeather())
    base.update(kw)
    return RenderContext(**base)


def lit(img: Image.Image) -> int:
    on = img.point(lambda v: 255 if v else 0).convert("L")
    return img.width * img.height - on.histogram()[0]


# ------------------------------------------------------------------ fonts

def test_fonts_latin1_and_transliteration():
    f = fonts.get("5x7")
    assert f.clean("Zürich") == "Zürich"
    assert f.clean("Łódź – Kraków") == "Lódz - Kraków"
    assert f.clean("Œuvre") == "OEuvre"
    assert f.width("ABC") == 15
    m = f.mask("Genève")
    assert m.mode == "L" and m.height == f.height
    hist = m.histogram()
    assert sum(hist[1:255]) == 0  # no antialiasing
    assert f.mask("Genève") is m  # cached


def test_all_bundled_fonts_load():
    for name in fonts.available():
        f = fonts.get(name)
        assert f.width("A") > 0


# ------------------------------------------------------------------ helpers

def test_marquee_offset():
    # fits: never scrolls
    assert draw.marquee_offset(50, 100, 10.0) == 0
    # pause at the start
    assert draw.marquee_offset(200, 100, 1.0, speed=20, pause=2) == 0
    # scrolling, integer px
    assert draw.marquee_offset(200, 100, 3.0, speed=20, pause=2) == 20
    # end reached and held
    assert draw.marquee_offset(200, 100, 2 + 5 + 1, speed=20, pause=2) == 100
    # loops back to the start
    assert draw.marquee_offset(200, 100, 9.5, speed=20, pause=2) == 0
    offs = [draw.marquee_offset(300, 100, t / 10, speed=20, pause=1) for t in range(0, 200)]
    assert max(offs) == 200 and min(offs) == 0
    assert all(isinstance(o, int) for o in offs)


def test_badge_colors_deterministic_and_dark():
    bg1, fg1 = draw.airline_colors("XYZ")
    assert draw.airline_colors("XYZ") == (bg1, fg1)
    for code in ("LX", "SWR", "XYZ", "QQ", "DLH"):
        bg, fg = draw.airline_colors(code)
        assert max(bg) <= 170       # dark-ish background, no white areas
        assert sum(fg) > sum(bg)


def test_heading_icon_rotations_consistent():
    imgs = []
    for deg in (0, 90, 180, 270):
        im = Image.new("RGB", (13, 13))
        draw.heading_icon(im, 0, 0, deg, (255, 255, 255))
        imgs.append(lit(im))
    assert len(set(imgs)) == 1 and imgs[0] > 10


def test_transitions_keep_size():
    a, b = Image.new("RGB", (128, 64), (255, 0, 0)), Image.new("RGB", (128, 64), (0, 0, 255))
    for kind in ("slide_left", "slide_up", "fade", "fade_black"):
        for p in (0.0, 0.3, 1.0):
            assert draw.transition(a, b, p, kind).size == (128, 64)
    assert draw.transition(a, b, 1.0, "slide_left").getpixel((5, 5)) == (0, 0, 255)


# ------------------------------------------------------------------ flight info

def test_flightinfo_strings():
    f = samples.swiss()
    assert fi.flight_number(f) == "LX 318"
    assert fi.airline_code(f) == "LX"
    assert "SWISS" in fi.airline_name_candidates(f)
    assert fi.short_airline_name("Swiss International Air Lines") == "SWISS"
    assert fi.type_long(f) == "AIRBUS A320NEO"
    b = samples.bare()
    assert fi.flight_number(b) == ""
    assert fi.identity(b) == "ICAO ABC123"
    assert fi.airline_name_candidates(b) == []
    assert fi.type_long(b) == ""


# ------------------------------------------------------------------ screens

@pytest.mark.parametrize("f", samples.all_samples(), ids=lambda f: f.aircraft.hex)
def test_overhead_renders_every_sample(f):
    for units_ in ("aviation", "metric", "imperial"):
        cfg = Config()
        cfg.display.units = units_
        img = Image.new("RGB", (128, 64))
        render_flight(img, f, make_ctx(cfg=cfg), 0.0, 0, 3)
        assert img.size == (128, 64)
        assert lit(img) > 20


def test_all_missing_fields_flight_renders_on_every_screen():
    bare = samples.bare()
    ctx = make_ctx(flights=[bare, samples.bare()], alert_flight=bare, stats={})
    for name, scr in create_all().items():
        img = Image.new("RGB", (128, 64))
        scr.update(ctx, 0.0)
        scr.render(img, 1.0, ctx)
        assert img.size == (128, 64), name


@pytest.mark.parametrize("t", [0.0, 0.5, 2.0, 7.3, 31.0])
def test_all_screens_render_over_time(t):
    ctx = make_ctx(alert_flight=samples.emirates_a380())
    for name, scr in create_all().items():
        img = Image.new("RGB", (128, 64))
        scr.update(ctx, t)
        scr.render(img, t, ctx)
        assert img.size == (128, 64)


def test_idle_and_boot_variants():
    screens = create_all()
    for net in (NetInfo(ip="192.168.178.123", mode="client"), NetInfo(ip=None, mode="none"),
                NetInfo(ip=None, mode="connecting"),
                NetInfo(ip="10.42.0.1", hotspot=True, mode="hotspot", hotspot_ssid="FlightWall-Setup",
                        hotspot_password="abcd2345")):
        img = Image.new("RGB", (128, 64))
        screens["boot_info"].render(img, 0.0, make_ctx(flights=[], net=net))
        assert lit(img) > 50
    cfg = Config()
    cfg.display.clock_24h = False
    img = Image.new("RGB", (128, 64))
    screens["idle"].render(img, 0.0, make_ctx(flights=[], cfg=cfg, weather=None, stats={}, online=False))
    assert lit(img) > 50


def test_qr_codes_fit_panel():
    m = qr_mask(setup_url("192.168.178.123"))
    assert m.height <= 64 and m.width == m.height
    m = qr_mask(wifi_qr("FlightWall-Setup", "abcd2345"))
    assert m.height <= 64
    assert wifi_qr("a;b", "p:w") == "WIFI:T:WPA;S:a\\;b;P:p\\:w;;"


def test_qr_light_area_is_dim():
    from flightwall.render.modes.boot_info import QR_LIGHT
    assert max(QR_LIGHT) <= 140  # power budget


# ------------------------------------------------------------------ night mode

def test_night_window_wraps_midnight():
    assert in_window(datetime(2026, 1, 1, 23, 0), "23:00", "07:00")
    assert in_window(datetime(2026, 1, 1, 2, 30), "23:00", "07:00")
    assert in_window(datetime(2026, 1, 1, 6, 59), "23:00", "07:00")
    assert not in_window(datetime(2026, 1, 1, 7, 0), "23:00", "07:00")
    assert not in_window(datetime(2026, 1, 1, 12, 0), "23:00", "07:00")
    assert not in_window(datetime(2026, 1, 1, 22, 59), "23:00", "07:00")
    # same-day window
    assert in_window(datetime(2026, 1, 1, 13, 0), "12:00", "14:00")
    assert not in_window(datetime(2026, 1, 1, 14, 0), "12:00", "14:00")
    assert not in_window(datetime(2026, 1, 1, 14, 0), "08:00", "08:00")


def test_effective_brightness():
    cfg = Config()
    day, night = datetime(2026, 1, 1, 12, 0), datetime(2026, 1, 1, 1, 0)
    assert effective_brightness(cfg, day) == 50
    assert effective_brightness(cfg, night) == cfg.display.night.brightness
    assert is_night(cfg, night) and not is_night(cfg, day)
    cfg.display.night.action = "off"
    assert effective_brightness(cfg, night) == 0
    cfg.display.night.enabled = False
    assert effective_brightness(cfg, night) == 50
    cfg.display.brightness = BRIGHTNESS_HARD_MAX
    assert effective_brightness(cfg, day) <= BRIGHTNESS_HARD_MAX


# ------------------------------------------------------------------ scheduler

def test_scheduler_idle_overhead_and_alerts():
    screens = create_all()
    sch = Scheduler(screens)
    cfg = Config()
    ctx = make_ctx(flights=[], cfg=cfg)
    assert sch.select(ctx, 0.0).screen.id == "idle"
    ctx = make_ctx(flights=[samples.swiss(), samples.lufthansa_climb()], cfg=cfg)
    sel = sch.select(ctx, 1.0)
    assert sel.screen.id == "overhead" and sel.entered
    # rotation advances after the overhead duration
    d = screens["overhead"].duration(ctx)
    ids = {sch.select(make_ctx(flights=ctx.flights, cfg=cfg), 1.0 + d + k).screen.id for k in range(3)}
    assert ids & {"radar", "board", "stats"}
    # emergency interrupts
    em = samples.emergency()
    ctx = make_ctx(flights=[samples.swiss(), em], cfg=cfg)
    sel = sch.select(ctx, 100.0)
    assert sel.screen.id == "emergency" and ctx.alert_flight is em
    # after it ends, overhead focuses the emergency flight
    ctx = make_ctx(flights=[samples.swiss(), em], cfg=cfg)
    sel = sch.select(ctx, 100.0 + screens["emergency"].duration(ctx) + 0.1)
    assert sel.screen.id == "overhead"
    sel.screen.update(ctx, 0.0)
    assert sel.screen.content_key() == em.aircraft.hex


def test_scheduler_rare_alert_respects_widgets():
    screens = create_all()
    cfg = Config()
    cfg.widgets.rare_alert = False
    sch = Scheduler(screens)
    assert sch.select(make_ctx(flights=[samples.emirates_a380()], cfg=cfg), 0.0).screen.id == "overhead"
    cfg.widgets.rare_alert = True
    sch = Scheduler(screens)
    assert sch.select(make_ctx(flights=[samples.emirates_a380()], cfg=cfg), 0.0).screen.id == "rare_alert"
    cfg.widgets.include_helicopters = False
    sch = Scheduler(screens)
    assert sch.select(make_ctx(flights=[samples.rega_heli()], cfg=cfg), 0.0).screen.id == "overhead"


def test_scheduler_boot_overlay():
    sch = Scheduler(create_all())
    sch.show("boot_info", 30, 0.0)
    ctx = make_ctx()
    assert sch.select(ctx, 5.0).screen.id == "boot_info"
    assert sch.select(make_ctx(), 31.0).screen.id != "boot_info"


def test_modes_order_and_toggles():
    cfg = Config()
    cfg.display.modes = ["overhead"]
    sch = Scheduler(create_all())
    ctx = make_ctx(flights=[samples.swiss(), samples.long_haul()], cfg=cfg)
    assert sch.rotation(ctx) == ["overhead"]
    cfg.display.modes = ["board", "overhead"]
    cfg.widgets.board = False
    assert sch.rotation(make_ctx(flights=ctx.flights, cfg=cfg)) == ["overhead"]


# ------------------------------------------------------------------ renderer + backend

@pytest.fixture
def tmp_dirs(tmp_path, monkeypatch):
    for env, sub in (("FLIGHTWALL_CONFIG_DIR", "cfg"), ("FLIGHTWALL_RUN_DIR", "run")):
        monkeypatch.setenv(env, str(tmp_path / sub))
    # no network in tests: the renderer's weather cache gets a provider that knows nothing
    from flightwall.render import app as _app
    from flightwall.render.context import WeatherCache
    monkeypatch.setattr(_app, "WeatherCache", lambda: WeatherCache(fn=lambda lat, lon: None))
    return tmp_path


def test_renderer_frames_and_status(tmp_dirs, monkeypatch):
    import json

    from flightwall import ipc
    from flightwall.render import app

    monkeypatch.setattr(app, "make_tracker", lambda cfg, fake: samples.SampleTracker(cfg))
    r = app.Renderer(None, emulator=True, fake_data=True, preview=True)
    assert r.backend.name == "emulator"
    for i in range(60):
        frame = r.render_frame(float(i) * 0.5)
        assert frame.size == (128, 64)
        r.backend.show(frame)
    r.write_status()
    st = json.loads((paths.run_dir() / ipc.STATUS_FILE).read_text())
    assert st["backend"] == "emulator" and st["aircraft_in_range"] > 0
    assert (paths.run_dir() / ipc.FRAME_FILE).exists()
    # commands
    ipc.send_command("show_ip")
    for c in ipc.take_commands():
        r.handle_command(c, 100.0)
    r.render_frame(100.1)
    assert r.mode == "boot_info"
    r.handle_command({"cmd": "restart"}, 101.0)
    assert r.stop_requested and r.exit_code == app.EXIT_RESTART


def test_renderer_survives_screen_exceptions(tmp_dirs, monkeypatch):
    from flightwall.render import app

    monkeypatch.setattr(app, "make_tracker", lambda cfg, fake: samples.SampleTracker(cfg))
    r = app.Renderer(None, emulator=True, preview=False)

    def boom(*a, **k):
        raise RuntimeError("boom")

    for scr in r.screens.values():
        monkeypatch.setattr(scr, "render", boom)
    frame = r.render_frame(1.0)
    assert frame.size == (128, 64)
    assert any("boom" in e["msg"] for e in r.errors)


def test_emulator_brightness_preview():
    from flightwall.render.backends import EmulatorBackend, preview_dim_factor
    be = EmulatorBackend(Config().matrix, preview=False)
    be.set_brightness(500)
    assert be.brightness == BRIGHTNESS_HARD_MAX
    assert preview_dim_factor(BRIGHTNESS_HARD_MAX) == 1.0
    assert 0 < preview_dim_factor(10) < preview_dim_factor(50) < 1.0
    img = Image.new("RGB", (128, 64), (200, 100, 0))
    be.set_brightness(10)
    assert be._preview_image(img).getpixel((0, 0))[0] < 200


def test_panel_test_patterns_render():
    from flightwall.render.modes.test_pattern import CYCLE, _panel_test
    mod = _panel_test()
    assert mod is not None
    for name in CYCLE:
        img = mod.render(name, (128, 64), 3.0)
        assert img.size == (128, 64)
    grid = mod.render("grid", (128, 64))
    # border on all four sides, distinct marker rows 0/31/32/63
    assert grid.getpixel((64, 0)) != (0, 0, 0) and grid.getpixel((64, 63)) != (0, 0, 0)
    assert grid.getpixel((0, 40)) != (0, 0, 0) and grid.getpixel((127, 40)) != (0, 0, 0)
    assert grid.getpixel((64, 31)) != grid.getpixel((64, 32))


def test_write_snapshots():
    from flightwall.render.snapshots import render_all
    out = paths.REPO_ROOT / "var" / "snapshots"
    written = render_all(out, scale=6)
    assert len(written) >= 15
    for p in written:
        assert Image.open(p).size == (128, 64)
