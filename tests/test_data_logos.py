"""Airline logo cache/processing. Only synthetic images: real logos are never in the repo."""

import io
import json

import requests
from PIL import Image, ImageDraw

from flightwall.config import Config
from flightwall.data import logos as L
from flightwall.data.adsbdb import AdsbdbClient
from flightwall.data.fixture import FixtureTracker
from flightwall.data.providers import PositionProvider
from flightwall.data.tracker import Tracker
from flightwall.models import Aircraft, Airline, Flight, Route

from _data_fakes import Clock, FakeResponse, FakeSession

BG = (242, 243, 247, 255)


def tile_with_tail(size=64):
    """Light opaque tile, red parallelogram 'tail' with a white plus inside."""
    im = Image.new("RGBA", (size, size), BG)
    d = ImageDraw.Draw(im)
    d.polygon([(30, 10), (56, 10), (46, 54), (8, 54)], fill=(230, 30, 40, 255))
    d.rectangle([26, 26, 38, 30], fill=(255, 255, 255, 255))
    d.rectangle([30, 20, 34, 36], fill=(255, 255, 255, 255))
    return im


def png_bytes(im):
    b = io.BytesIO()
    im.save(b, "PNG")
    return b.getvalue()


def px(im):
    raw = im.tobytes()
    return [tuple(raw[i:i + 4]) for i in range(0, len(raw), 4)]


# ----------------------------------------------------------------- processing

def test_process_removes_light_background_keeps_inner_white():
    out = L.process_logo(tile_with_tail(), 16)
    assert out.size == (16, 16) and out.mode == "RGBA"
    p = px(out)
    assert {a for *_, a in p} <= {0, 255}                     # hard alpha
    assert p[0][3] == 0 and p[-1][3] == 0                     # corners transparent (bg removed)
    opaque = [q for q in p if q[3]]
    assert any(q[0] > q[1] + 50 for q in opaque)              # red survived
    assert any(min(q[:3]) >= 150 for q in opaque)             # white cross survived (dimmed)
    assert max(max(q[:3]) for q in opaque) <= int(255 * L.MAX_LEVEL)


def test_pure_white_wordmark_visible_but_dimmed():
    im = Image.new("RGBA", (64, 32), (0, 0, 0, 0))
    ImageDraw.Draw(im).rectangle([4, 10, 60, 22], fill=(255, 255, 255, 255))
    out = L.process_logo(im, 16)
    opaque = [q for q in px(out) if q[3]]
    assert opaque and max(max(q[:3]) for q in opaque) <= int(255 * L.WHITE_DIM_LEVEL)
    assert min(min(q[:3]) for q in opaque) > 60                # still visible


def test_colored_full_tile_kept_as_badge_and_capped():
    im = Image.new("RGBA", (64, 64), (255, 102, 0, 255))
    ImageDraw.Draw(im).ellipse([16, 16, 48, 48], fill=(255, 255, 255, 255))
    out = L.process_logo(im, 16)
    p = px(out)
    assert all(q[3] == 255 for q in p)
    assert max(max(q[:3]) for q in p) <= int(255 * L.MAX_LEVEL)


def test_empty_and_other_sizes():
    assert L.process_logo(Image.new("RGBA", (64, 64), (0, 0, 0, 0))) is None
    assert L.process_logo(Image.new("RGBA", (64, 64), BG)) is None          # only background
    assert L.process_logo(tile_with_tail(300), 24).size == (24, 24)
    assert L.process_logo(tile_with_tail().convert("P"), 16) is not None   # palette PNGs


def test_placeholder_is_deterministic():
    a, b = L.placeholder_logo("LX"), L.placeholder_logo("LX")
    assert a.tobytes() == b.tobytes() and a.size == (16, 16)
    assert L.placeholder_logo("U2").tobytes() != a.tobytes()


# ----------------------------------------------------------------------- cache

def cache(tmp_path, handler, clock=None, cfg=None):
    clock = clock or Clock()
    return L.LogoCache(cfg or Config(), tmp_path / "logos", session=FakeSession(handler),
                       min_gap_s=0, clock=clock, mono=clock)


def ok(*a):
    return FakeResponse(200, None, headers={"Content-Type": "image/png"}, text="")


class PngResp(FakeResponse):
    def __init__(self, data, status=200, ctype="image/png"):
        super().__init__(status, None, headers={"Content-Type": ctype}, text="")
        self.content = data


def test_fetch_store_and_serve(tmp_path):
    data = png_bytes(tile_with_tail())
    c = cache(tmp_path, lambda m, u, kw: PngResp(data))
    assert c.logo_for("LX") is None                                  # non-blocking, queued
    assert list(c._pending) == ["LX"]
    c.process_one()
    url = c.session.calls[0][1]
    assert url == "https://pics.avs.io/al_square/64/64/LX.png"
    assert "X-Access-Token" not in json.dumps(c.session.calls[0][2], default=str)
    assert (tmp_path / "logos" / "LX.png").read_bytes() == data      # raw PNG cached once
    img = c.logo_for("lx")
    assert img.size == (16, 16) and c.logo_for("LX") is img          # memory cache
    assert c.logo_for("LX", 24).size == (24, 24)
    # a new instance serves from disk, no network
    c2 = cache(tmp_path, lambda *a: AssertionError("no network"))
    assert c2.logo_for("LX") is not None and not c2._pending


def test_negative_results_and_30_day_retry(tmp_path):
    clock = Clock()
    answers = {"ZZ": PngResp(b"", 404), "QQ": PngResp(b"<html>", 200, "text/html"),
               "XX": PngResp(png_bytes(Image.new("RGBA", (8, 8), (0, 0, 0, 0))))}
    c = cache(tmp_path, lambda m, u, kw: answers[u.rsplit("/", 1)[1][:2]], clock)
    c.want(["ZZ", "QQ", "XX"])
    while c.process_one():
        pass
    for code in answers:
        assert (tmp_path / "logos" / f"{code}.none").exists()
        assert not (tmp_path / "logos" / f"{code}.png").exists()
    n = len(c.session.calls)
    clock.advance(29 * 86400)
    c2 = cache(tmp_path, lambda m, u, kw: answers[u.rsplit("/", 1)[1][:2]], clock)
    c2.want(["ZZ"])
    assert c2.logo_for("ZZ") is None and not c2._pending
    clock.advance(2 * 86400)
    c2.want(["ZZ"])
    assert list(c2._pending) == ["ZZ"]
    assert len(c.session.calls) == n


def test_corrupt_file_ignored_and_refetched(tmp_path):
    d = tmp_path / "logos"
    d.mkdir()
    (d / "LX.png").write_bytes(b"\x89PNG garbage")
    (d / "U2.none").write_text("{bad")
    c = cache(tmp_path, lambda m, u, kw: PngResp(png_bytes(tile_with_tail())))
    assert c.logo_for("LX") is None                       # ignored, no exception
    assert not (d / "LX.png").exists()
    assert c.logo_for("LX") is None and "LX" in c._pending
    c.want(["U2"])
    assert "U2" in c._pending                             # unreadable marker -> retry


def test_transient_rotates_and_backs_off(tmp_path):
    def h(m, u, kw):
        if "/LX." in u:
            return requests.ConnectionError("down")
        return PngResp(png_bytes(tile_with_tail()))
    c = cache(tmp_path, h)
    c.want(["LX", "U2"])
    c.process_one()
    assert list(c._pending) == ["U2", "LX"] and c._backoff_until > c.mono()
    assert not (tmp_path / "logos" / "LX.none").exists()          # not cached as negative
    c.process_one()
    assert (tmp_path / "logos" / "U2.png").exists()


def test_invalid_codes_disabled_and_caps(tmp_path, monkeypatch):
    c = cache(tmp_path, lambda *a: AssertionError("no request"))
    for code in ("", None, "LXX", "L", "l-"):
        assert c.logo_for(code) is None
    assert not c._pending
    cfg = Config()
    cfg.widgets.airline_logos = False
    off = cache(tmp_path, lambda *a: AssertionError("no request"), cfg=cfg)
    assert off.logo_for("LX") is None and not off._pending
    c.want([f"A{i}" for i in range(10)] + [f"B{i}" for i in range(10)] + [f"{a}{b}" for a in "CDEFG" for b in "0123456789"])
    assert len(c._pending) == L.MAX_PENDING
    # file cap: nothing more written once full
    monkeypatch.setattr(L, "MAX_FILES", 1)
    c3 = cache(tmp_path / "x", lambda m, u, kw: PngResp(png_bytes(tile_with_tail())))
    c3.want(["LX", "U2"])
    c3.process_one()
    c3.process_one()
    assert len(list((tmp_path / "x" / "logos").glob("*.png"))) == 1


# ---------------------------------------------------------------- tracker glue

def test_tracker_prefetch_and_logo_for(tmp_path):
    clock = Clock()

    class P1(PositionProvider):
        name = "p"
        min_interval_s = 0

        def __init__(self):
            pass

        def fetch(self, *a):
            return [Aircraft(hex="4b1814", lat=47.46, lon=8.56, alt_ft=5000, callsign="SWR318")]

    c = Config()
    c.location.lat, c.location.lon = 47.45, 8.56
    db = AdsbdbClient(tmp_path, session=FakeSession(lambda *a: FakeResponse(404)), clock=clock, mono=clock)
    t = Tracker(c, cache_dir=tmp_path, providers=[P1()], adsbdb=db, clock=clock, mono=clock)
    t.logos.session = FakeSession(lambda *a: PngResp(png_bytes(tile_with_tail())))
    t.poll_once()
    assert list(t.logos._pending) == ["LX"]             # airline from callsign SWR -> LX
    t.logos.process_one()
    f = t.flights()[0]
    assert t.logo_for(f).size == (16, 16) and t.airline_logo("LX", 20).size == (20, 20)
    assert t.logo_for(Flight(aircraft=f.aircraft, distance_km=1, bearing_deg=0)) is None
    assert "logos" in t.provider_status()


def test_fixture_tracker_placeholders():
    t = FixtureTracker(Config(), clock=Clock(), mono=Clock())
    flights = [f for f in t.flights() if f.route and f.route.airline and f.route.airline.iata]
    assert flights and t.logo_for(flights[0]).size == (16, 16)
    assert t.airline_logo("LX").tobytes() == L.placeholder_logo("LX").tobytes()
    f = Flight(aircraft=Aircraft(hex="a", lat=1, lon=2), distance_km=1, bearing_deg=0,
               route=Route(callsign="X", airline=Airline(iata="LX")))
    assert t.logo_for(f, 24).size == (24, 24)
    c = Config()
    c.widgets.airline_logos = False
    t.update_config(c)
    assert t.airline_logo("LX") is None
