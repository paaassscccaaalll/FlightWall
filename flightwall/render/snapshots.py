"""Render every screen with sample data to PNGs for visual review.

    python -m flightwall.render.snapshots [OUT_DIR] [--scale 6]

Writes <name>.png (128x64) and <name>@6x.png (nearest-neighbour) to
var/snapshots by default (gitignored), plus contact_sheet.png (large text) and
contact_sheet_dense.png (display.large_text off; single shots in dense/).
"""

from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path

from PIL import Image

from .. import paths
from ..config import Config as _Config
from . import samples
from .context import NetInfo, Palette, RenderContext
from .modes import create_all
from .modes.overhead import render_flight


class _FakeWeather:
    def __init__(self, temp=3.0, code=2, offset=0):
        self.w = {"temp_c": temp, "weather_code": code, "is_day": True, "utc_offset_seconds": offset}

    def get(self, lat, lon):
        if lat is None:
            return None
        # a different look for far-away places
        if abs(lat - 47.4) > 3 or abs(lon - 8.5) > 3:
            return {"temp_c": 24.0, "weather_code": 0, "is_day": True, "utc_offset_seconds": 4 * 3600}
        return self.w


def _ctx(cfg: Config, flights, **kw) -> RenderContext:
    base = dict(config=cfg, palette=Palette.from_config(cfg), flights=flights, online=True,
                stats=samples.sample_stats(), now=datetime(2026, 12, 24, 18, 42, 7), mono=100.0,
                net=NetInfo(ip="192.168.1.42", hostname="flightwall", mode="client"),
                weather=_FakeWeather())
    base.update(kw)
    return RenderContext(**base)


def render_all(out: Path, scale: int = 6) -> list[Path]:
    """Large-text screens to OUT (contact_sheet.png), the dense layouts
    (display.large_text off) to OUT/dense (contact_sheet_dense.png in OUT)."""
    written = _render_set(out, scale, large=True, sheet_path=out / "contact_sheet.png")
    written += _render_set(out / "dense", scale, large=False, sheet_path=out / "contact_sheet_dense.png")
    return written


def _render_set(out: Path, scale: int, large: bool, sheet_path: Path) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)

    def Config() -> _Config:   # noqa: N802 - every config of this set shares the text size
        c = _Config()
        c.display.large_text = large
        return c

    cfg = Config()
    screens = create_all()
    shots: list[tuple[str, Image.Image]] = []

    def shot(name: str, fn) -> None:
        img = Image.new("RGB", (128, 64))
        fn(img)
        shots.append((name, img))

    flights = samples.all_samples()
    for name, f in [("overhead_swiss", samples.swiss()), ("overhead_lufthansa_climb", samples.lufthansa_climb()),
                    ("overhead_long_city", samples.edelweiss_long_city()), ("overhead_a380", samples.emirates_a380()),
                    ("overhead_helicopter", samples.rega_heli()), ("overhead_ga", samples.ga_plane()),
                    ("overhead_ground_vehicle", samples.ground_vehicle()), ("overhead_emergency", samples.emergency()),
                    ("overhead_bare", samples.bare()), ("overhead_military", samples.military())]:
        ctx = _ctx(cfg, flights)
        shot(name, lambda img, f=f, ctx=ctx: render_flight(img, f, ctx, 0.0, 1, 4))

    # airline logos: procedural placeholders only (never real logo images)
    noroute = samples.lufthansa_climb()
    noroute.route.origin = noroute.route.destination = None
    for name, f in [("overhead_logo", samples.swiss()), ("overhead_logo_noroute", noroute)]:
        ctx = _ctx(cfg, flights, logos=samples.sample_logos([f]))
        shot(name, lambda img, f=f, ctx=ctx: render_flight(img, f, ctx, 0.0, 1, 4))

    ctx = _ctx(cfg, [])
    shot("idle", lambda img: screens["idle"].render(img, 0.0, ctx))
    cfg12 = Config()
    cfg12.display.clock_24h = False
    ctx12 = _ctx(cfg12, [], online=False, weather=None)
    shot("idle_12h_offline_noweather", lambda img: screens["idle"].render(img, 0.0, ctx12))

    ctxu = _ctx(cfg, [], clock_ok=False)
    shot("idle_clock_unsynced", lambda img: screens["idle"].render(img, 0.0, ctxu))

    ctx = _ctx(cfg, flights)
    shot("board", lambda img: screens["board"].render(img, 0.0, ctx))
    shot("board_scrolled", lambda img: screens["board"].render(img, 9.0, ctx))
    shot("stats", lambda img: screens["stats"].render(img, 0.0, ctx))
    ctxd = _ctx(cfg, [samples.long_haul()])
    shot("destination", lambda img: screens["destination"].render(img, 0.0, ctxd))
    ctxa = _ctx(cfg, flights, alert_flight=samples.emirates_a380())
    shot("rare_alert_anim", lambda img: screens["rare_alert"].render(img, 1.0, ctxa))
    shot("rare_alert", lambda img: screens["rare_alert"].render(img, 4.0, ctxa))
    ctxm = _ctx(cfg, flights, alert_flight=samples.military())
    shot("rare_alert_military", lambda img: screens["rare_alert"].render(img, 4.0, ctxm))
    ctxe = _ctx(cfg, flights, alert_flight=samples.emergency())
    shot("emergency", lambda img: screens["emergency"].render(img, 0.0, ctxe))

    from .modes.radar import RadarScreen

    def radar_shot(name, flights, cfg_, steps=12, **kw):
        scr = RadarScreen()
        c = None
        for i in range(steps):  # build a little position history and settle the sweep
            for f in flights:
                f.bearing_deg = (f.bearing_deg + 1.5) % 360
            c = _ctx(cfg_, list(flights), mono=100.0 + i * 3.1, **kw)   # new list = new data
            scr.update(c, i * 3.1)
        shot(name, lambda img: scr.render(img, 0.0, c))

    radar_set = [f for f in samples.all_samples() if f.aircraft.hex != "abc123"][:8]
    radar_shot("radar", radar_set, cfg)
    cfg_r = Config()
    cfg_r.display.radar_up_deg = 90
    cfg_r.display.units = "metric"
    radar_shot("radar_rotated", [f for f in samples.all_samples() if f.aircraft.hex != "abc123"][:8], cfg_r, 9)
    radar_shot("radar_busy", samples.many_flights(50), cfg)
    rl = [f for f in samples.all_samples() if f.aircraft.hex != "abc123"][:8]
    radar_shot("radar_logo", rl, cfg, logos=samples.sample_logos(rl))

    sw = samples.swiss()
    ctxf = _ctx(cfg, [sw], fares={sw.aircraft.hex: (samples.sample_fare(), "https://www.google.com/travel/flights?q=ZRH+to+LHR")})
    shot("fares", lambda img: screens["fares"].render(img, 0.0, ctxf))
    ctxf2 = _ctx(cfg, [sw], fares={sw.aircraft.hex: (samples.sample_fare(1234.4, "CHF", transfers=2, airline="LX",
                                                                            flight_number="9999"), None)})
    shot("fares_long_price", lambda img: screens["fares"].render(img, 0.0, ctxf2))
    ctxl = _ctx(cfg, [sw], fares=ctxf.fares, logos=samples.sample_logos(airlines=("BA",)))
    shot("fares_logo", lambda img: screens["fares"].render(img, 0.0, ctxl))
    ctxq = _ctx(cfg, [sw], fares={sw.aircraft.hex: (None, "https://www.google.com/travel/flights?q=ZRH+to+LHR")})
    shot("fares_qr", lambda img: screens["fares"].render(img, 0.0, ctxq))

    shot("boot_info", lambda img: screens["boot_info"].render(img, 0.0, _ctx(cfg, [])))
    hs = NetInfo(ip="10.42.0.1", hostname="flightwall", hotspot=True, mode="hotspot",
                 hotspot_ssid="FlightWall-Setup", hotspot_password="abcd2345")
    shot("boot_info_hotspot", lambda img: screens["boot_info"].render(img, 0.0, _ctx(cfg, [], net=hs)))
    shot("boot_info_no_network", lambda img: screens["boot_info"].render(
        img, 1.0, _ctx(cfg, [], net=NetInfo(ip=None, mode="none"))))
    shot("test_pattern", lambda img: screens["test_pattern"].render(img, 0.0, ctx))

    written = []
    for name, img in shots:
        p = out / f"{name}.png"
        img.save(p)
        if scale > 1:
            img.resize((128 * scale, 64 * scale), Image.NEAREST).save(out / f"{name}@{scale}x.png")
        written.append(p)
    # contact sheet
    cols, s, gap = 3, 3, 6
    rows = (len(shots) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * (128 * s + gap), rows * (64 * s + gap)), (45, 45, 45))
    for i, (_, img) in enumerate(shots):
        sheet.paste(img.resize((128 * s, 64 * s), Image.NEAREST),
                    ((i % cols) * (128 * s + gap), (i // cols) * (64 * s + gap)))
    sheet.save(sheet_path)
    return written


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("out", nargs="?", type=Path, default=paths.REPO_ROOT / "var" / "snapshots")
    p.add_argument("--scale", type=int, default=6)
    a = p.parse_args(argv)
    for f in render_all(a.out, a.scale):
        print(f)
    print(a.out / "contact_sheet.png")
    print(a.out / "contact_sheet_dense.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
