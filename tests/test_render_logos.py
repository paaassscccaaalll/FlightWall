"""Airline logos on the panel: placeholder logos only, no network."""

from __future__ import annotations

import dataclasses
from datetime import datetime

import pytest
from PIL import Image

from flightwall.config import Config
from flightwall.data.fares import search_url
from flightwall.render import draw, samples
from flightwall.render.context import Palette, RenderContext
from flightwall.render.modes import create_all
from flightwall.render.modes.overhead import render_flight

URL = search_url("ZRH", "LHR")


def ctx_for(flights, logos=None, fares=None, cfg=None) -> RenderContext:
    cfg = cfg or Config()
    return RenderContext(config=cfg, palette=Palette.from_config(cfg), flights=flights, fares=fares or {},
                         logos=logos or {}, now=datetime(2026, 12, 24, 15, 0), mono=10.0)


def region(img: Image.Image, box) -> list:
    c = img.crop(box)
    return [c.getpixel((x, y)) for y in range(c.height) for x in range(c.width)]


def overhead(ctx, f) -> Image.Image:
    img = Image.new("RGB", (128, 64))
    render_flight(img, f, ctx, 0.0, 0, 1)
    return img


# ------------------------------------------------------------------ prepare/paste

@pytest.mark.parametrize("mode", ["RGBA", "RGB", "P", "LA", "L", "1", "I;16"])
@pytest.mark.parametrize("size", [(16, 16), (1, 1), (40, 10), (7, 33), (64, 64)])
def test_prepare_logo_any_mode_and_size(mode, size):
    src = Image.new("RGBA", size, (200, 40, 40, 255)).convert(mode)
    before = src.tobytes()
    lg = draw.prepare_logo(src, 16)
    assert lg is not None and lg.size == (16, 16)
    assert lg.rgb.mode == "RGB" and lg.mask.mode == "L"
    hist = lg.mask.histogram()
    assert sum(hist[1:255]) == 0 and hist[255] > 0
    assert src.tobytes() == before                       # shared image never modified
    img = Image.new("RGB", (128, 64))
    assert draw.logo(img, 120, 60, lg) == 16             # partly off-screen: clipped, no error
    assert draw.logo(img, -5, -5, src) == 16             # raw image accepted too


def test_prepare_logo_rejects_junk_and_empty():
    assert draw.prepare_logo(None) is None
    assert draw.prepare_logo("not an image") is None
    assert draw.prepare_logo(Image.new("RGBA", (16, 16), (255, 0, 0, 0))) is None   # fully transparent
    assert draw.prepare_logo(Image.new("RGBA", (0, 0))) is None
    # half-transparent pixels are hard-cut at 50 %
    im = Image.new("RGBA", (16, 16), (255, 255, 255, 100))
    im.putpixel((3, 3), (255, 255, 255, 200))
    lg = draw.prepare_logo(im)
    assert lg is not None and lg.mask.getbbox() == (3, 3, 4, 4)
    assert draw.logo(Image.new("RGB", (8, 8)), 0, 0, None) == 0


def test_palette_image_with_transparency():
    p = Image.new("P", (16, 16), 0)
    p.putpalette([0, 0, 0, 255, 0, 0] + [0] * 762)
    p.info["transparency"] = 0
    for x in range(4, 8):
        p.putpixel((x, 5), 1)
    lg = draw.prepare_logo(p)
    assert lg.mask.getbbox() == (4, 5, 8, 6)


# ------------------------------------------------------------------ screens

def test_overhead_logo_replaces_badge_and_falls_back():
    sw = samples.swiss()
    logos = samples.sample_logos([sw])
    with_logo = overhead(ctx_for([sw], logos), sw)
    without = overhead(ctx_for([sw]), sw)
    assert with_logo.tobytes() != without.tobytes()
    lg = logos[sw.aircraft.hex]
    # logo pixels at the top-left, exactly where the mask says
    crop = with_logo.crop((1, 1, 17, 17))
    assert crop.tobytes() == Image.composite(lg.rgb, Image.new("RGB", (16, 16)), lg.mask).tobytes()
    # widget off -> the badge again, even if logos are in the context
    cfg = Config()
    cfg.widgets.airline_logos = False
    assert overhead(ctx_for([sw], logos, cfg=cfg), sw).tobytes() == without.tobytes()


def test_overhead_logo_skipped_if_route_would_not_fit():
    sw = samples.swiss()
    # ICAO codes are wider: LSZH -> EGLL (copies: the sample airports are shared)
    sw.route.origin = dataclasses.replace(sw.route.origin, iata=None)
    sw.route.destination = dataclasses.replace(sw.route.destination, iata=None)
    logos = samples.sample_logos([sw])
    # 4-letter codes + indent would run into the compass: the badge is used instead
    assert overhead(ctx_for([sw], logos), sw).tobytes() == overhead(ctx_for([sw]), sw).tobytes()


def test_overhead_without_route_with_logo():
    f = samples.lufthansa_climb()
    f.route.origin = f.route.destination = None
    img = overhead(ctx_for([f], samples.sample_logos([f])), f)
    assert any(px != (0, 0, 0) for px in region(img, (1, 1, 17, 17)))


def test_fares_logo_next_to_price():
    sw = samples.swiss()
    fares = {sw.aircraft.hex: (samples.sample_fare(), URL)}
    scr = create_all()["fares"]

    def render(ctx):
        img = Image.new("RGB", (128, 64))
        scr.update(ctx, 0.0)
        scr.render(img, 0.0, ctx)
        return img

    plain = render(ctx_for([sw], fares=fares))
    logo = render(ctx_for([sw], fares=fares, logos=samples.sample_logos(airlines=("BA",))))
    assert plain.tobytes() != logo.tobytes()
    # a logo of another airline is not used
    other = render(ctx_for([sw], fares=fares, logos=samples.sample_logos(airlines=("LX",))))
    assert other.tobytes() == plain.tobytes()
    # huge price: no room, logo dropped, no crash
    big = {sw.aircraft.hex: (samples.sample_fare(123456, "CHF"), URL)}
    render(ctx_for([sw], fares=big, logos=samples.sample_logos(airlines=("BA",))))


def test_radar_logo_in_text_panel():
    from flightwall.render.modes.radar import TEXT_X, RadarScreen
    sw = samples.swiss()
    scr = RadarScreen()
    ctx = ctx_for([sw], samples.sample_logos([sw]))
    scr.update(ctx, 0.0)
    img = Image.new("RGB", (128, 64))
    scr.render(img, 0.0, ctx)
    lg = ctx.logos[sw.aircraft.hex]
    got = img.crop((TEXT_X, 1, TEXT_X + 16, 17))
    assert got.tobytes() == Image.composite(lg.rgb, Image.new("RGB", (16, 16)), lg.mask).tobytes()


def test_alert_screens_use_the_logo():
    a = samples.emirates_a380()
    ctx = ctx_for([a], samples.sample_logos([a]))
    ctx.alert_flight = a
    img = Image.new("RGB", (128, 64))
    create_all()["rare_alert"].render(img, 4.0, ctx)
    assert img.size == (128, 64)


# ------------------------------------------------------------------ data pump

@pytest.fixture
def renderer(tmp_path, monkeypatch):
    for env, sub in (("FLIGHTWALL_CONFIG_DIR", "cfg"), ("FLIGHTWALL_RUN_DIR", "run"),
                     ("FLIGHTWALL_CACHE_DIR", "cache")):
        monkeypatch.setenv(env, str(tmp_path / sub))
    from flightwall.render import app
    from flightwall.render.context import WeatherCache
    monkeypatch.setattr(app, "WeatherCache", lambda: WeatherCache(fn=lambda lat, lon: None))
    monkeypatch.setattr(app, "make_tracker", lambda cfg, fake: samples.SampleTracker(cfg))
    return app.Renderer(None, emulator=True, preview=False)


def test_pump_collects_flight_and_fare_logos(renderer):
    class WithFares(samples.SampleTracker):
        def fare_for(self, f):
            return samples.sample_fare() if f.aircraft.hex == samples.swiss().aircraft.hex else None

    renderer.cfg.widgets.fare_finder = True
    renderer.tracker = WithFares()
    renderer._fetch_data()
    logos = renderer._logos
    assert samples.swiss().aircraft.hex in logos
    assert samples.bare().aircraft.hex not in logos        # no airline -> no logo
    assert "@BA" in logos                                   # the fare's airline
    assert all(isinstance(v, draw.Logo) for v in logos.values())
    ctx = renderer._context(1e9)
    assert ctx.flight_logo(samples.swiss()) is logos[samples.swiss().aircraft.hex]
    assert ctx.airline_logo("ba") is logos["@BA"]
    # prepared once per source image
    n = len(renderer._logo_prep)
    renderer._fetch_data()
    assert len(renderer._logo_prep) == n


def test_pump_logos_off_broken_and_odd(renderer):
    renderer.cfg.widgets.airline_logos = False
    renderer._fetch_data()
    assert renderer._logos == {}
    assert renderer._context(1e9).logos == {}

    renderer.cfg.widgets.airline_logos = True

    class Broken(samples.SampleTracker):
        def logo_for(self, f, size=16):
            raise RuntimeError("logo cache exploded")

    renderer.tracker = Broken()
    renderer._fetch_data()
    assert renderer._logos == {}

    class Odd(samples.SampleTracker):
        def logo_for(self, f, size=16):
            return Image.new("LA", (30, 9), (200, 255))   # wrong mode and size

    renderer.tracker = Odd()
    renderer._fetch_data()
    assert renderer._logos and all(v.size == (16, 16) for v in renderer._logos.values())
    renderer.render_frame(1000.0)

    class NoLogoApi:                      # tracker without the logo API at all
        online = True

        def flights(self):
            return [samples.swiss()]

        def stats(self):
            return {}

    renderer.tracker = NoLogoApi()
    renderer._fetch_data()
    assert renderer._logos == {}


def test_snapshots_include_logos():
    import inspect
    from flightwall.render import snapshots
    src = inspect.getsource(snapshots._render_set)
    for name in ("overhead_logo", "fares_logo", "radar_logo"):
        assert f'"{name}"' in src
