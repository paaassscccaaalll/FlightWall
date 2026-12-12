"""Readability: large-text font rules on every screen, contrast floor, status 'current'."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from flightwall.config import Config
from flightwall.render import draw, samples
from flightwall.render.context import Palette

# information text: 5x7 (and other small fonts) only in upper case; 4x6 / tom-thumb never
CAPS_ONLY = {"5x7", "5x8", "6x9"}
FORBIDDEN = {"4x6", "tom-thumb"}


def _record(monkeypatch) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []
    orig_text, orig_clip = draw.text, draw.text_clipped

    def text(img, x, y, s, font, color, align="left"):
        calls.append((font.name, s))
        return orig_text(img, x, y, s, font, color, align)

    def text_clipped(img, x, y, w, s, font, color, offset=0):
        calls.append((font.name, s))
        return orig_clip(img, x, y, w, s, font, color, offset)

    monkeypatch.setattr(draw, "text", text)
    monkeypatch.setattr(draw, "text_clipped", text_clipped)
    return calls


def _violations(calls) -> list[tuple[str, str]]:
    bad = []
    for name, s in calls:
        if not s:
            continue
        if name in FORBIDDEN:
            bad.append((name, s))
        elif name in CAPS_ONLY and any(c.islower() for c in s):
            bad.append((name, s))
    return bad


def test_large_text_rules_on_every_screen(tmp_path: Path, monkeypatch):
    from flightwall.render import snapshots
    calls = _record(monkeypatch)
    snapshots._render_set(tmp_path, 1, large=True, sheet_path=tmp_path / "sheet.png")
    assert len(calls) > 200
    assert _violations(calls) == []
    used = {n for n, _ in calls}
    assert "6x10" in used and "5x7" in used


def test_large_text_rules_over_time_and_edge_cases(monkeypatch):
    """Footer alternation, scrolling, no-route / no-airline flights, all units, offline."""
    from datetime import datetime

    from flightwall.render.context import NetInfo, RenderContext
    from flightwall.render.modes import create_all
    from flightwall.render.modes.overhead import render_flight
    calls = _record(monkeypatch)
    screens = create_all()
    flights = samples.all_samples()
    long_model = samples.swiss()
    long_model.info.type_name = "A320 271NSL WITH A VERY LONG NAME"
    for units_ in ("aviation", "metric", "imperial"):
        cfg = Config()
        cfg.display.units = units_
        cfg.display.modes = ["overhead", "radar", "board", "stats", "destination", "fares"]
        for t in (0.0, 1.0, 3.5, 7.0, 12.0):
            ctx = RenderContext(config=cfg, palette=Palette.from_config(cfg), flights=flights, online=False,
                                stats=samples.sample_stats(), now=datetime(2026, 12, 24, 9, 5), mono=10.0 + t,
                                net=NetInfo(ip=None, mode="connecting"), clock_ok=t > 5,
                                alert_flight=samples.emergency(),
                                fares={f.aircraft.hex: (samples.sample_fare(), None) for f in flights[:3]})
            for f in flights + [long_model]:
                render_flight(Image.new("RGB", (128, 64)), f, ctx, t, 0, 3)
            for sid, scr in screens.items():
                if sid == "test_pattern":
                    continue
                scr.update(ctx, t)
                scr.render(Image.new("RGB", (128, 64)), t, ctx)
    assert _violations(calls) == []


def test_dense_layout_still_available(tmp_path: Path, monkeypatch):
    from flightwall.render import snapshots
    calls = _record(monkeypatch)
    snapshots._render_set(tmp_path, 1, large=False, sheet_path=tmp_path / "sheet.png")
    assert "4x6" in {n for n, _ in calls}          # the denser layouts are untouched
    assert Config().display.large_text is True     # ... but not the default


def test_snapshots_write_both_contact_sheets(tmp_path: Path):
    from flightwall.render import snapshots
    snapshots.render_all(tmp_path, scale=1)
    assert (tmp_path / "contact_sheet.png").exists()
    assert (tmp_path / "contact_sheet_dense.png").exists()
    assert (tmp_path / "dense" / "overhead_swiss.png").exists()


# ------------------------------------------------------------------ contrast

@pytest.mark.parametrize("col", [(0, 0, 0), (0, 96, 128), (0, 0, 255), (96, 96, 96), (0, 124, 158),
                                 (183, 127, 0), (255, 0, 0)])
def test_readable_reaches_the_floor(col):
    out = draw.readable(col)
    assert draw.luminance(out) >= draw.TEXT_MIN_LUM - 1
    assert all(0 <= v <= 255 for v in out)


def test_readable_keeps_bright_colours_and_hue():
    for col in ((255, 176, 0), (0, 200, 255), (124, 255, 79), (170, 175, 185)):
        assert draw.readable(col) == col
    r, g, b = draw.readable((0, 62, 79))           # dim cyan stays cyan-ish
    assert r < g < b or r < g <= b


def test_palette_muted_text_is_readable():
    pal = Palette.from_config(Config())             # theme default #606060
    assert draw.luminance(pal.muted) >= draw.TEXT_MIN_LUM - 1


# ------------------------------------------------------------------ status 'current'

@pytest.fixture
def renderer(tmp_path, monkeypatch):
    for env, sub in (("FLIGHTWALL_CONFIG_DIR", "cfg"), ("FLIGHTWALL_RUN_DIR", "run"),
                     ("FLIGHTWALL_CACHE_DIR", "cache")):
        monkeypatch.setenv(env, str(tmp_path / sub))
    from flightwall.render import app
    from flightwall.render.context import WeatherCache
    monkeypatch.setattr(app, "WeatherCache", lambda: WeatherCache(fn=lambda lat, lon: None))
    monkeypatch.setattr(app, "make_tracker", lambda cfg, fake: samples.SampleTracker(cfg))
    r = app.Renderer(None, emulator=True, preview=False)
    r.scheduler.cancel_overlay()
    return r


def test_status_current_matches_the_panel(renderer):
    from flightwall import ipc
    r = renderer
    r.cfg.display.modes = ["overhead"]
    seen = set()
    for k in range(40):
        now = 1000.0 + k * 3.0
        r.render_frame(now)
        cur = r._current_status()
        assert cur["screen"] == r.mode
        if r.mode == "overhead":
            shown = r.screens["overhead"].current(r._context(now))
            assert cur["hex"] == shown.aircraft.hex == cur["flight"]["hex"]
            seen.add(cur["hex"])
    assert len(seen) >= 2                            # it follows the rotation
    r.write_status()
    st = ipc.read_status()
    assert st["current"]["screen"] == r.mode and "flights" in st


def test_status_current_without_flight(renderer):
    r = renderer
    r.tracker = samples.SampleTracker(flights=[])
    r._data_at = -1e9
    r.render_frame(5000.0)
    cur = r._current_status()
    assert cur["flight"] is None and cur["hex"] is None and cur["screen"] == r.mode
