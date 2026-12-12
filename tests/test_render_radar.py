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
