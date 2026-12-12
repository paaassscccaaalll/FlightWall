"""Fares screen ("cheapest seat on this route"): no network, no token."""

from __future__ import annotations

import dataclasses

from datetime import datetime

import pytest
from PIL import Image

from flightwall import paths
from flightwall.config import Config
from flightwall.data.fares import search_url
from flightwall.render import fonts, samples
from flightwall.render.context import Palette, RenderContext
from flightwall.render.modes import create_all
from flightwall.render.modes.boot_info import qr_mask
from flightwall.render.modes.fares import detail_line, fare_date, fare_stops, pick
from flightwall.render.scheduler import Scheduler

URL = search_url("ZRH", "LHR")


def ctx_with(flights, fares, cfg=None) -> RenderContext:
    cfg = cfg or Config()
    if "fares" not in cfg.display.modes:
        cfg.display.modes = cfg.display.modes + ["fares"]
    return RenderContext(config=cfg, palette=Palette.from_config(cfg), flights=flights, fares=fares,
                         now=datetime(2026, 12, 24, 15, 0), mono=10.0)


def lit(img: Image.Image) -> int:
    on = img.point(lambda v: 255 if v else 0).convert("L")
    return img.width * img.height - on.histogram()[0]


def render(ctx, t=0.0) -> Image.Image:
    scr = create_all()["fares"]
    img = Image.new("RGB", (128, 64))
    scr.update(ctx, t)
    scr.render(img, t, ctx)
    return img


def test_pick_prefers_flights_with_a_fare_then_nearest():
    near, far = samples.swiss(), samples.long_haul()      # 6.4 km / 28.7 km
    fl = sorted([near, far], key=lambda f: f.distance_km)
    ctx = ctx_with(fl, {near.aircraft.hex: (None, URL), far.aircraft.hex: (samples.sample_fare(), URL)})
    assert pick(ctx)[0] is far
    ctx = ctx_with(fl, {near.aircraft.hex: (None, URL), far.aircraft.hex: (None, URL)})
    assert pick(ctx)[0] is near and pick(ctx)[1] is None
    assert pick(ctx_with(fl, {})) is None


def test_wants_display_needs_widget_and_data():
    scr = create_all()["fares"]
    sw = samples.swiss()
    ctx = ctx_with([sw], {sw.aircraft.hex: (samples.sample_fare(), URL)})
    assert scr.enabled(ctx) and scr.wants_display(ctx)
    ctx.config.widgets.fare_finder = False
    assert not scr.enabled(ctx)
    assert not scr.wants_display(ctx_with([samples.bare(), samples.ga_plane()], {}))
    assert not scr.wants_display(ctx_with([], {}))


def test_rotation_includes_fares_in_configured_order():
    sw = samples.swiss()
    cfg = Config()
    cfg.display.modes = ["fares", "overhead"]
    ctx = ctx_with([sw, samples.long_haul()], {sw.aircraft.hex: (None, URL)}, cfg)
    assert Scheduler(create_all()).rotation(ctx) == ["fares", "overhead"]
    cfg.widgets.fare_finder = False
    assert Scheduler(create_all()).rotation(ctx) == ["overhead"]


@pytest.mark.parametrize("fare_kw", [
    {},
    {"airline": None, "flight_number": None, "departure_at": None, "transfers": None},
    {"price": 1234.4, "transfers": 2, "airline": "LX", "flight_number": "9999"},
    {"price": 99999.0, "currency": "CHF"},
    {"price": 999999.0, "currency": "EUR"},
    {"price": 0.0, "currency": ""},
    {"currency": "LONGCURRENCY", "departure_at": "garbage", "transfers": "x"},
    {"departure_at": "2027-13-45T00:00:00"},
])
def test_price_layouts_render_and_stay_on_panel(fare_kw):
    sw = samples.swiss()
    fare = samples.sample_fare(**fare_kw)
    img = render(ctx_with([sw], {sw.aircraft.hex: (fare, URL)}))
    assert img.size == (128, 64) and lit(img) > 100


@pytest.mark.parametrize("price", [None, float("nan"), -5.0, 1e12, "abc"])
def test_unusable_price_falls_back_to_search_link(price):
    sw = samples.swiss()
    fare = samples.sample_fare()
    fare.price = price
    ctx = ctx_with([sw], {sw.aircraft.hex: (fare, URL)})
    p = pick(ctx)
    assert p is not None and p[1] is None          # treated as "no fare"
    assert lit(render(ctx)) > 500                  # QR drawn


def test_qr_is_two_pixels_per_module_and_fits():
    m = qr_mask(URL, min_scale=2)
    assert m is not None and m.size == (62, 62)   # 29 modules + 1-module quiet zone, 2 px each
    assert qr_mask("x" * 300, min_scale=2) is None  # too big: no 1-px code
    sw = samples.swiss()
    img = render(ctx_with([sw], {sw.aircraft.hex: (None, "https://example.com/" + "x" * 300)}))
    assert lit(img) > 50   # text-only fallback, still renders


def test_missing_route_fields_and_fare_helpers():
    sw = samples.swiss()
    # copies: the sample airports are shared module objects (snapshots use them too)
    sw.route.origin = dataclasses.replace(sw.route.origin, city=None)
    sw.route.destination = dataclasses.replace(sw.route.destination, name=None, city=None)
    img = render(ctx_with([sw], {sw.aircraft.hex: (None, URL)}))
    assert img.size == (128, 64)
    f = samples.sample_fare()
    assert fare_date(f) == "14 JAN" and fare_stops(f) == "NONSTOP"
    f.transfers = 1
    assert fare_stops(f) == "1 STOP"
    s, font = detail_line(f, [fonts.get("5x7"), fonts.get("4x6")], 124)
    assert s and font.width(s) <= 124
    s, _ = detail_line(f, [fonts.get("6x10")], 40)   # drops parts from the left until it fits
    assert fonts.get("6x10").width(s) <= 40


def test_renderer_collects_fares_without_token_or_tracker_support(tmp_path, monkeypatch):
    for env, sub in (("FLIGHTWALL_CONFIG_DIR", "cfg"), ("FLIGHTWALL_RUN_DIR", "run"),
                     ("FLIGHTWALL_CACHE_DIR", "cache")):
        monkeypatch.setenv(env, str(tmp_path / sub))
    from flightwall.render import app
    from flightwall.render.context import WeatherCache
    monkeypatch.setattr(app, "WeatherCache", lambda: WeatherCache(fn=lambda lat, lon: None))
    monkeypatch.setattr(app, "make_tracker", lambda cfg, fake: samples.SampleTracker(cfg))
    r = app.Renderer(None, emulator=True, preview=False)
    r._fetch_data()
    sw_hex = samples.swiss().aircraft.hex
    assert r._fares[sw_hex] == (None, URL)           # SampleTracker has no fare_for: link only
    assert samples.bare().aircraft.hex not in r._fares
    assert len(r._fares) <= app.FARES_MAX

    class Broken(samples.SampleTracker):
        def fare_for(self, f):
            raise RuntimeError("fare cache exploded")

        def fare_search_url(self, f):
            raise RuntimeError("nope")

    r.tracker = Broken()
    r._fetch_data()
    assert r._fares == {}
    r.cfg.widgets.fare_finder = False
    r.tracker = samples.SampleTracker()
    r._fetch_data()
    assert r._fares == {}


def test_fixture_tracker_fares_render():
    from flightwall.data.fixture import FixtureTracker
    cfg = Config()
    t = FixtureTracker(cfg)
    flights = t.flights()
    fares = {}
    for f in flights:
        fare, url = t.fare_for(f), t.fare_search_url(f)
        if fare or url:
            fares[f.aircraft.hex] = (fare, url)
    ctx = ctx_with(flights, fares, cfg)
    if fares:
        assert lit(render(ctx)) > 100


def test_snapshots_include_fares():
    from flightwall.render.snapshots import render_all
    out = paths.REPO_ROOT / "var" / "snapshots"
    names = {p.stem for p in render_all(out, scale=6)}
    assert {"fares", "fares_qr", "fares_long_price"} <= names


@pytest.mark.parametrize("dep", [20270114, 3.5, None, ["2027-01-14"], b"2027-01-14", "", "2027-00-10", "2027-13-01"])
def test_fare_date_never_crashes_on_odd_departure(dep):
    from flightwall.render.modes.fares import departure_day
    f = samples.sample_fare(departure_at=dep)
    assert fare_date(f) == "" and departure_day(f) is None
    sw = samples.swiss()
    assert lit(render(ctx_with([sw], {sw.aircraft.hex: (f, URL)}))) > 100


def test_departed_fare_shows_search_qr_instead():
    sw = samples.swiss()
    past = samples.sample_fare(departure_at="2026-12-20T10:00:00+01:00")   # ctx "now" is 2026-12-24
    ctx = ctx_with([sw], {sw.aircraft.hex: (past, URL)})
    assert pick(ctx)[1] is None
    ctx.clock_ok = False            # untrusted clock: do not judge
    assert pick(ctx)[1] is past
    today = samples.sample_fare(departure_at="2026-12-24T22:00:00+01:00")
    assert pick(ctx_with([sw], {sw.aircraft.hex: (today, URL)}))[1] is today


def test_detail_line_always_keeps_the_fares_own_flight():
    f = samples.sample_fare(airline="LX", flight_number="9999", transfers=3)
    for width in (124, 90, 60, 40):
        s, font = detail_line(f, [fonts.get("5x7"), fonts.get("4x6")], width)
        assert s.startswith("LX 9999") and font.width(s) <= width
    s, _ = detail_line(f, [fonts.get("5x7")], 60)
    assert "STOPS" not in s  # stops dropped before the date
    f2 = samples.sample_fare(airline=None, flight_number=None)
    s, _ = detail_line(f2, [fonts.get("5x7")], 124)
    assert s == "14 JAN \u00b7 NONSTOP"


def test_top_label_is_about_the_route():
    from flightwall.render.modes import fares as fares_mod
    seen = []
    orig = fares_mod.draw.text

    def spy(img, x, y, s, font, color, align="left"):
        seen.append(s)
        return orig(img, x, y, s, font, color, align)

    sw = samples.swiss()
    fares_mod.draw.text = spy
    dense = Config()
    dense.display.large_text = False
    try:
        render(ctx_with([sw], {sw.aircraft.hex: (samples.sample_fare(), URL)}, dense))
        assert "ROUTE OF LX318" in seen and not any(s.endswith(" NOW") for s in seen)
        seen.clear()
        render(ctx_with([sw], {sw.aircraft.hex: (samples.sample_fare(), URL)}))   # large text
        assert "CHEAPEST ON LX318 ROUTE" in seen
    finally:
        fares_mod.draw.text = orig
