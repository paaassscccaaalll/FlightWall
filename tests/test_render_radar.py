"""Radar screen: geometry, orientation, empty/None data, performance, bounded history."""

from __future__ import annotations

import time
from datetime import datetime

import pytest
from PIL import Image

from flightwall.config import ALL_MODES, Config
from flightwall.render import samples
from flightwall.render.context import Palette, RenderContext
from flightwall.render.modes import create_all
from flightwall.render.modes.radar import (CX, CY, HIST_LEN, HIST_MAX_HEX, R, RadarScreen, blip_xy, compass8,
                                           range_label)
from flightwall.render.scheduler import Scheduler


def ctx_for(flights, cfg=None, mono=10.0) -> RenderContext:
    cfg = cfg or Config()
    return RenderContext(config=cfg, palette=Palette.from_config(cfg), flights=flights, mono=mono,
                         now=datetime(2026, 12, 24, 12, 0))


def test_config_defaults():
    cfg = Config()
    assert "radar" in ALL_MODES
    assert cfg.display.modes[:2] == ["overhead", "radar"]
    assert cfg.display.radar_up_deg == 0
    with pytest.raises(Exception):
        Config.model_validate({"display": {"radar_up_deg": 360}})


def test_bearing_to_pixel_north_up():
    assert blip_xy(0, 0, 15) == (CX, CY)
    assert blip_xy(0, 15, 15) == (CX, CY - (R - 1))          # north = up, on the rim
    assert blip_xy(90, 15, 15) == (CX + R - 1, CY)           # east = right
    assert blip_xy(180, 15 * 10 / (R - 1), 15) == (CX, CY + 10)
    assert blip_xy(270, 15, 15) == (CX - (R - 1), CY)


def test_rotation_and_clamping():
    # east-up: an aircraft due east is drawn at the top, north is to the left
    assert blip_xy(90, 15, 15, up_deg=90) == (CX, CY - (R - 1))
    assert blip_xy(0, 15, 15, up_deg=90) == (CX - (R - 1), CY)
    assert blip_xy(0, 15, 15, up_deg=180) == (CX, CY + (R - 1))
    # beyond range: clamped to the rim, never outside the scope
    assert blip_xy(0, 40, 15) == blip_xy(0, 15, 15)
    for b in range(0, 360, 7):
        x, y = blip_xy(b, 99, 15, up_deg=33)
        assert (x - CX) ** 2 + (y - CY) ** 2 <= R * R
    assert blip_xy(None, None, 0) == (CX, CY)


def test_compass_and_range_label():
    assert [compass8(b) for b in (0, 44, 46, 90, 181, 270, 337.6, 359)] == ["N", "NE", "NE", "E", "S", "W", "N", "N"]
    assert compass8(None) == ""
    assert range_label(15, "metric") == "15KM"
    assert range_label(15, "aviation") == "8NM"
    assert range_label(4, "imperial") == "2.5MI"


def test_all_none_flight_and_empty_scope():
    scr = RadarScreen()
    bare = samples.bare()
    bare.bearing_deg = None  # even worse than the model allows
    for flights in ([bare], [], [samples.ground_vehicle(), bare]):
        ctx = ctx_for(flights)
        scr.update(ctx, 0.0)
        img = Image.new("RGB", (128, 64))
        scr.render(img, 1.0, ctx)
        assert img.size == (128, 64)


def test_wants_display_empty_only_if_only_mode():
    scr = RadarScreen()
    cfg = Config()
    assert scr.wants_display(ctx_for([samples.swiss()], cfg))
    assert not scr.wants_display(ctx_for([], cfg))
    sch = Scheduler(create_all())
    assert sch.rotation(ctx_for([], cfg))[0] == "idle"
    cfg.display.modes = ["radar"]
    assert scr.wants_display(ctx_for([], cfg))
    assert sch.rotation(ctx_for([], cfg)) == ["radar"]
    assert sch.select(ctx_for([], cfg), 1.0).screen.id == "radar"


def test_selection_prefers_emergency_then_rare_and_rotates():
    scr = RadarScreen()
    em, rare, near = samples.emergency(), samples.emirates_a380(), samples.swiss()
    flights = sorted([em, rare, near], key=lambda f: f.distance_km)
    cfg = Config()
    ctx = ctx_for(flights, cfg, mono=0.0)
    scr.update(ctx, 0.0)
    assert scr.selected(ctx) is em
    seen = set()
    for k in range(1, 8):
        c = ctx_for(flights, cfg, mono=k * cfg.display.rotation_seconds + 0.1)
        scr.update(c, 0.0)
        seen.add(scr.selected(c).aircraft.hex)
    assert seen == {f.aircraft.hex for f in flights}


def test_fifty_flights_render_cheaply_and_rotated_differs():
    flights = samples.many_flights(50)
    scr = RadarScreen()
    ctx = ctx_for(flights)
    scr.update(ctx, 0.0)
    t0 = time.perf_counter()
    for i in range(100):
        ctx.mono = 10.0 + i / 30
        img = Image.new("RGB", (128, 64))
        scr.render(img, i / 30, ctx)
    per_frame = (time.perf_counter() - t0) / 100
    assert per_frame < 0.01, per_frame   # ~10x headroom for the Pi at 30 fps
    cfg = Config()
    cfg.display.radar_up_deg = 135
    a, b = Image.new("RGB", (128, 64)), Image.new("RGB", (128, 64))
    scr.render(a, 0.0, ctx_for(flights))
    scr.render(b, 0.0, ctx_for(flights, cfg))
    assert a.tobytes() != b.tobytes()


def test_history_is_bounded_and_pruned():
    scr = RadarScreen()
    t = 0.0
    for wave in range(40):                      # 40 waves of 20 new aircraft each
        fl = samples.many_flights(20)
        for i, f in enumerate(fl):
            f.aircraft.hex = f"{wave:03x}{i:03x}"
        for _ in range(12):
            t += 3.5
            scr.update(ctx_for(fl, mono=t), 0.0)
        assert len(scr.history) <= HIST_MAX_HEX
        assert all(len(d) <= HIST_LEN for d in scr.history.values())
    # after a long quiet spell everything old is forgotten
    scr.update(ctx_for([samples.swiss()], mono=t + 1000), 0.0)
    assert set(scr.history) == {samples.swiss().aircraft.hex}


# ------------------------------------------------------------------ review fixes

def test_range_labels_below_five_units():
    assert range_label(3, "metric") == "3KM"
    assert range_label(4.9, "metric") == "4.9KM"
    assert range_label(0.3, "metric") == "0.3KM"
    assert range_label(2, "imperial") == "1.2MI"
    assert range_label(3, "aviation") == "1.6NM"
    for km in (0.1, 0.5, 1, 2, 3, 4, 4.9):
        for u in ("metric", "imperial", "aviation"):
            s = range_label(km, u)
            assert len(s) <= 6 and s[0].isdigit(), s


def test_nan_and_inf_never_crash_or_draw_garbage():
    from flightwall.render.modes.radar import _vec
    nan, inf = float("nan"), float("inf")
    assert blip_xy(nan, 5, 15) is None
    assert blip_xy(10, nan, 15) is None
    assert blip_xy(10, -inf, 15) is None
    assert blip_xy(inf, 5, 15) is None
    assert blip_xy(10, 5, nan) is not None             # bad radius: fallback, still a pixel
    assert blip_xy(10, 5, 15, up_deg=nan) == blip_xy(10, 5, 15)
    assert compass8(nan) == "" and compass8(inf) == "" and compass8(-inf) == ""
    assert _vec(5, 5, nan, 6) == (5, 5)
    assert _vec(5, 5, 90, inf) == (5, 5)
    weird = []
    for i, (b, d, trk) in enumerate([(nan, 3, 10), (20, nan, nan), (inf, inf, inf), (40, 5, -inf)]):
        f = samples.swiss()
        f.aircraft.hex = f"bad{i}"
        f.bearing_deg, f.distance_km, f.aircraft.track_deg = b, d, trk
        weird.append(f)
    flights = weird + [samples.lufthansa_climb()]
    scr = RadarScreen()
    for k in range(12):                                # cycles the selection through the bad ones
        ctx = ctx_for(flights, mono=10.0 + k * 9)
        scr.update(ctx, 0.0)
        img = Image.new("RGB", (128, 64))
        scr.render(img, 0.0, ctx)


def _heading_pixels(up: int, track: float, bearing=90.0, dist=15.0) -> set:
    """Pixels of the selected aircraft's heading vector (rendered minus no-track render)."""
    f = samples.swiss()
    f.bearing_deg, f.distance_km, f.aircraft.track_deg = bearing, dist, track
    cfg = Config()
    cfg.display.radar_up_deg = up
    out = []
    for trk in (track, None):
        f.aircraft.track_deg = trk
        scr = RadarScreen()
        ctx = ctx_for([f], cfg, mono=0.0)   # sweep at 12 o'clock, far from the test spots
        scr.update(ctx, 0.0)
        img = Image.new("RGB", (128, 64))
        scr.render(img, 0.0, ctx)
        out.append(img)
    a, b = out
    return {(x, y) for x in range(128) for y in range(64) if a.getpixel((x, y)) != b.getpixel((x, y))}


def test_heading_vector_follows_rotation():
    # aircraft due south at mid range, flying east (90 deg)
    for up, (dx, dy) in ((0, (1, 0)), (90, (0, -1)), (180, (-1, 0)), (270, (0, 1))):
        px = _heading_pixels(up, 90.0, bearing=180.0, dist=7.5)
        x0, y0 = blip_xy(180.0, 7.5, 15.0, up)
        far = max(px, key=lambda p: (p[0] - x0) ** 2 + (p[1] - y0) ** 2)
        assert (far[0] - x0) * dx + (far[1] - y0) * dy >= 5, (up, far, (x0, y0))


def test_heading_vector_never_reaches_text_column():
    from flightwall.render.modes.radar import TEXT_X
    for up in (0, 45, 90, 315):
        for trk in range(0, 360, 15):
            px = _heading_pixels(up, float(trk), bearing=(90 + up) % 360, dist=15.0)   # on the right rim
            assert all(x < 64 <= TEXT_X for x, _ in px), (up, trk)
    # pointing inwards from the right rim it is drawn in full
    assert len(_heading_pixels(0, 270.0, bearing=90.0, dist=15.0)) >= 4


def test_north_marker_clear_of_rings():
    from flightwall.render.modes.radar import north_label_xy
    import math
    for up in (0, 90, 180, 270, 45):
        lx, ly = north_label_xy(up)
        r = math.hypot(lx - CX, ly - CY)
        # the 3x5 letter (+-2 px) stays between the 2/3 ring (r=20) and the rim tick (r>=R-2)
        assert 2 * R / 3 + 2 < r - 2 and r + 2 < R - 2, (up, r)
    # north-up: letter at the top, centred on the vertical axis
    assert north_label_xy(0) == (CX, CY - (R - 5))
    assert north_label_xy(90) == (CX - (R - 5), CY)     # east-up: north is to the left


def test_wants_display_uses_effectively_enabled_modes():
    scr = RadarScreen()
    cfg = Config()
    cfg.display.modes = ["radar", "fares"]
    cfg.widgets.fare_finder = True
    assert not scr.wants_display(ctx_for([], cfg))
    cfg.widgets.fare_finder = False                   # fares can never show: radar-only
    assert scr.wants_display(ctx_for([], cfg))
    sch = Scheduler(create_all())
    assert sch.rotation(ctx_for([], cfg)) == ["radar"]
    cfg.display.modes = ["radar", "board"]
    assert not scr.wants_display(ctx_for([], cfg))


def test_over_200_aircraft_history_only_for_candidates():
    from flightwall.render.modes.radar import MAX_SELECT
    scr = RadarScreen()
    flights = samples.many_flights(300)
    for k in range(30):
        ctx = ctx_for(list(flights), mono=10.0 + k * 3.5)
        scr.update(ctx, 0.0)
        img = Image.new("RGB", (128, 64))
        scr.render(img, 0.0, ctx)
    assert 0 < len(scr.history) <= MAX_SELECT
    assert all(len(d) <= HIST_LEN for d in scr.history.values())
    assert set(scr.history) <= {f.aircraft.hex for f in scr._candidates(ctx)}


def test_observe_keeps_trails_warm_while_hidden(tmp_path, monkeypatch):
    for env, sub in (("FLIGHTWALL_CONFIG_DIR", "cfg"), ("FLIGHTWALL_RUN_DIR", "run"),
                     ("FLIGHTWALL_CACHE_DIR", "cache")):
        monkeypatch.setenv(env, str(tmp_path / sub))
    from flightwall.render import app
    from flightwall.render.context import WeatherCache
    monkeypatch.setattr(app, "WeatherCache", lambda: WeatherCache(fn=lambda lat, lon: None))
    monkeypatch.setattr(app, "make_tracker", lambda cfg, fake: samples.SampleTracker(cfg))
    r = app.Renderer(None, emulator=True, preview=False)
    r.cfg.display.modes = ["overhead", "radar"]
    radar = r.screens["radar"]
    for k in range(20):
        r._data_at = -1e9                       # force a data refresh each frame
        r.render_frame(100.0 + k * 3.5)
    assert radar.history and max(len(d) for d in radar.history.values()) >= 3
    r.cfg.display.modes = ["overhead"]          # radar not configured: no work at all
    radar.history.clear()
    r.render_frame(200.0)
    assert radar.history == {}


def test_200_flights_frame_time_and_per_update_cache():
    flights = samples.many_flights(200)
    scr = RadarScreen()
    ctx = ctx_for(flights)
    scr.update(ctx, 0.0)
    fr = scr._frame
    t0 = time.perf_counter()
    n = 60
    for i in range(n):
        ctx.mono = 10.0 + i / 30
        scr.update(ctx, i / 30)
        img = Image.new("RGB", (128, 64))
        scr.render(img, i / 30, ctx)
    per_frame = (time.perf_counter() - t0) / n
    assert scr._frame is fr                     # no per-frame recomputation for the same data
    assert per_frame < 0.003, per_frame         # Pi 3 is ~10x slower: < 30 ms there worst case
    # a new data update (new list) rebuilds it
    scr.update(ctx_for(list(flights)), 0.0)
    assert scr._frame is not fr
