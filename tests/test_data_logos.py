"""Airline logo cache/processing. Only synthetic images: real logos are never in the repo."""

import io
import json

import pytest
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
    a, b = L.placeholder_logo("XQ"), L.placeholder_logo("XQ")
    assert a.tobytes() == b.tobytes() and a.size == (16, 16)
    assert L.placeholder_logo("Q9").tobytes() != a.tobytes()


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
    assert c.logo_for("XQ") is None                                  # non-blocking, queued
    assert list(c._pending) == ["XQ"]
    c.process_one()
    url = c.session.calls[0][1]
    assert url == "https://pics.avs.io/al_square/64/64/XQ.png"
    assert "X-Access-Token" not in json.dumps(c.session.calls[0][2], default=str)
    assert (tmp_path / "logos" / "XQ.png").read_bytes() == data      # raw PNG cached once
    img = c.logo_for("xq")                                           # processed during store
    assert img.size == (16, 16) and c.logo_for("XQ") is img          # memory cache
    assert c.logo_for("XQ", 24) is None                              # other size: worker job
    assert c.process_one() and c.logo_for("XQ", 24).size == (24, 24)
    # a new instance serves from disk (via a worker load job), no network
    c2 = cache(tmp_path, lambda *a: AssertionError("no network"))
    assert c2.logo_for("XQ") is None and list(c2._loads) == [("XQ", 16)] and not c2._pending
    c2.process_one()
    assert c2.logo_for("XQ") is not None and not c2._pending and not c2.session.calls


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
    (d / "XQ.png").write_bytes(b"\x89PNG garbage")
    (d / "Q9.none").write_text("{bad")
    c = cache(tmp_path, lambda m, u, kw: PngResp(png_bytes(tile_with_tail())))
    assert c.logo_for("XQ") is None                       # queued load, no exception
    c.process_one()                                       # load fails: file dropped, refetch
    assert not (d / "XQ.png").exists()
    assert "XQ" in c._pending and not c.session.calls
    assert c.logo_for("XQ") is None
    c.want(["Q9"])
    assert "Q9" in c._pending                             # unreadable marker -> retry


def test_transient_rotates_and_backs_off(tmp_path):
    def h(m, u, kw):
        if "/XQ." in u:
            return requests.ConnectionError("down")
        return PngResp(png_bytes(tile_with_tail()))
    c = cache(tmp_path, h)
    c.want(["XQ", "Q9"])
    c.process_one()
    assert list(c._pending) == ["Q9", "XQ"] and c._backoff_until > c.mono()
    assert not (tmp_path / "logos" / "XQ.none").exists()          # not cached as negative
    c.process_one()
    assert (tmp_path / "logos" / "Q9.png").exists()


def test_invalid_codes_disabled_and_caps(tmp_path, monkeypatch):
    c = cache(tmp_path, lambda *a: AssertionError("no request"))
    for code in ("", None, "LXX", "L", "l-"):
        assert c.logo_for(code) is None
    assert not c._pending
    cfg = Config()
    cfg.widgets.airline_logos = False
    off = cache(tmp_path, lambda *a: AssertionError("no request"), cfg=cfg)
    assert off.logo_for("XQ") is None and not off._pending
    c.want([f"A{i}" for i in range(10)] + [f"B{i}" for i in range(10)] + [f"{a}{b}" for a in "CDEFG" for b in "0123456789"])
    assert len(c._pending) == L.MAX_PENDING
    # file cap: nothing more written once full
    monkeypatch.setattr(L, "MAX_FILES", 1)
    c3 = cache(tmp_path / "x", lambda m, u, kw: PngResp(png_bytes(tile_with_tail())))
    c3.want(["XQ", "Q9"])
    c3.process_one()
    c3.process_one()
    assert len(list((tmp_path / "x" / "logos").glob("*.png"))) == 1
    assert c3.logo_for("Q9") is not None                  # not on disk, but served from RAM


# ---------------------------------------------------------------- tracker glue

def test_tracker_prefetch_and_logo_for(tmp_path):
    clock = Clock()

    class P1(PositionProvider):
        name = "p"
        min_interval_s = 0

        def __init__(self):
            pass

        def fetch(self, *a):
            return [Aircraft(hex="4b1814", lat=47.46, lon=8.56, alt_ft=5000, callsign="KLM318")]

    c = Config()
    c.location.lat, c.location.lon = 47.45, 8.56
    db = AdsbdbClient(tmp_path, session=FakeSession(lambda *a: FakeResponse(404)), clock=clock, mono=clock)
    t = Tracker(c, cache_dir=tmp_path, providers=[P1()], adsbdb=db, clock=clock, mono=clock)
    t.logos.session = FakeSession(lambda *a: PngResp(png_bytes(tile_with_tail())))
    t.poll_once()
    assert list(t.logos._pending) == ["KL"]             # airline from callsign KLM -> KL
    t.logos.process_one()
    f = t.flights()[0]
    assert t.logo_for(f).size == (16, 16) and t.airline_logo("KL", 20) is None
    t.logos.process_one()
    assert t.airline_logo("KL", 20).size == (20, 20)
    assert t.logo_for(Flight(aircraft=f.aircraft, distance_km=1, bearing_deg=0)) is None
    assert "logos" in t.provider_status()


def test_fixture_tracker_placeholders():
    t = FixtureTracker(Config(), clock=Clock(), mono=Clock())
    flights = [f for f in t.flights() if f.route and f.route.airline and f.route.airline.iata]
    assert flights and t.logo_for(flights[0]).size == (16, 16)
    assert t.airline_logo("XQ").tobytes() == L.placeholder_logo("XQ").tobytes()
    f = Flight(aircraft=Aircraft(hex="a", lat=1, lon=2), distance_km=1, bearing_deg=0,
               route=Route(callsign="X", airline=Airline(iata="XQ")))
    assert t.logo_for(f, 24).size == (24, 24)
    c = Config()
    c.widgets.airline_logos = False
    t.update_config(c)
    assert t.airline_logo("XQ") is None


# ------------------------------------------------------------- review fixes

def raw_png(w, h, extra_chunks=b""):
    """Minimal valid PNG header for a w x h RGBA image with tiny (wrong) data:
    claims a huge size without allocating it."""
    import struct
    import zlib

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + extra_chunks
            + chunk(b"IDAT", zlib.compress(b"\0" * 16)) + chunk(b"IEND", b""))


def apng_bytes():
    frames = [tile_with_tail(), tile_with_tail().rotate(90)]
    b = io.BytesIO()
    frames[0].save(b, "PNG", save_all=True, append_images=frames[1:])
    return b.getvalue()


def test_open_png_safe_rejects_bombs_before_decoding():
    # these headers come with garbage pixel data: decoding would raise OSError,
    # so _Rejected proves the size check ran before any decode
    for w, h in ((513, 512), (2000, 10), (60000, 60000)):
        with pytest.raises(L._Rejected):
            L.open_png_safe(raw_png(w, h))
    with pytest.raises(OSError):
        L.open_png_safe(raw_png(64, 64))                          # small: decoded, data broken
    with pytest.raises(L._Rejected):
        L.open_png_safe(apng_bytes())                             # animated
    with pytest.raises(Exception):
        L.open_png_safe(png_bytes(tile_with_tail()).replace(b"PNG", b"GIF", 1))
    gif = io.BytesIO()
    tile_with_tail().convert("RGB").save(gif, "GIF")
    with pytest.raises(Exception):
        L.open_png_safe(gif.getvalue())                           # PNG only
    assert L.open_png_safe(png_bytes(tile_with_tail(512))).size == (512, 512)
    # process_logo refuses oversized / animated images itself (no decode of a lazy image)
    lazy = Image.open(io.BytesIO(raw_png(4000, 4000)))
    assert L.process_logo(lazy) is None
    assert L.process_logo(Image.open(io.BytesIO(apng_bytes()))) is None


def test_bomb_download_is_negative_and_cached_bomb_deleted(tmp_path):
    c = cache(tmp_path, lambda m, u, kw: PngResp(raw_png(30000, 30000)))
    c.want(["XQ"])
    c.process_one()
    d = tmp_path / "logos"
    assert (d / "XQ.none").exists() and not (d / "XQ.png").exists() and "XQ" in c._neg
    # a bomb already in the cache (e.g. from an older version) is rejected at load time
    (d / "Q9.png").write_bytes(raw_png(30000, 30000))
    (d / "BA.png").write_bytes(apng_bytes())
    c2 = cache(tmp_path, lambda *a: AssertionError("no network"))
    assert c2.logo_for("Q9") is None and c2.logo_for("BA") is None
    while c2.process_one():
        pass
    for code in ("Q9", "BA"):
        assert not (d / f"{code}.png").exists() and (d / f"{code}.none").exists()
        assert c2.logo_for(code) is None and not c2._pending and not c2._loads


def test_oversized_body_is_negative(tmp_path):
    class Big(FakeResponse):
        def __init__(self):
            super().__init__(200, None, headers={"Content-Type": "image/png"}, text="")

        def iter_content(self, chunk_size=1):
            for _ in range(L.MAX_RAW_BYTES // 16384 + 2):
                yield b"x" * 16384

        def close(self):
            pass
    c = cache(tmp_path, lambda *a: Big())
    c.want(["XQ"])
    c.process_one()
    assert (tmp_path / "logos" / "XQ.none").exists() and c._backoff_until == 0.0 and c.failures == 0


def test_cap_keeps_results_in_ram_and_evicts_markers(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(L, "MAX_FILES", 3)
    clock = Clock()
    d = tmp_path / "logos"
    d.mkdir()
    (d / "AA.png").write_bytes(png_bytes(tile_with_tail()))
    (d / "Q1.none").write_text(json.dumps({"at": clock() - 40 * 86400}))   # expired
    (d / "Q2.none").write_text(json.dumps({"at": clock() - 86400}))
    c = cache(tmp_path, lambda m, u, kw: PngResp(png_bytes(tile_with_tail())), clock)
    c.want(["XQ"])
    c.process_one()                                    # evicts the expired marker Q1
    assert (d / "XQ.png").exists() and not (d / "Q1.none").exists() and (d / "Q2.none").exists()
    c.want(["Q9"])
    c.process_one()                                    # evicts the oldest marker Q2 (kept in RAM)
    assert (d / "Q9.png").exists() and not (d / "Q2.none").exists()
    c.want(["Q2"])
    assert not c._pending                              # negative still known
    caplog.set_level("WARNING", logger="flightwall.data.logos")
    for code in ("B1", "B2", "B3"):                    # full, no markers left: RAM only
        c.want([code])
        c.process_one()
    assert not (d / "B1.png").exists() and set(c._raw) == {"B1", "B2", "B3"}
    assert sum("cache full" in r.getMessage() for r in caplog.records) == 1   # rate-limited
    n = len(c.session.calls)
    c.want(["B1", "B2", "B3"])
    assert not c._pending and len(c.session.calls) == n   # no re-download loop
    assert c.logo_for("B1") is not None and c.logo_for("B1", 24) is None
    c.process_one()
    assert c.logo_for("B1", 24).size == (24, 24)


def test_write_error_keeps_result_in_ram(tmp_path, monkeypatch):
    c = cache(tmp_path, lambda m, u, kw: PngResp(png_bytes(tile_with_tail()) if "/XQ." in u else b"", 200 if "/XQ." in u else 404))

    def boom(*a):
        raise OSError("read-only file system")
    monkeypatch.setattr(c, "_write_atomic", boom)
    c.want(["XQ", "ZZ"])
    c.process_one()
    c.process_one()
    assert "XQ" in c._raw and "ZZ" in c._neg
    c.want(["XQ", "ZZ"])
    assert not c._pending
    assert c.logo_for("XQ") is not None


def test_scan_cleans_tmp_files_and_normalises_names(tmp_path):
    d = tmp_path / "logos"
    d.mkdir()
    good = png_bytes(tile_with_tail())
    (d / ".XQ.png.abc123.tmp").write_bytes(good[:10])
    (d / "xq.png").write_bytes(good)                   # non-canonical spelling
    (d / "Q9.png").write_bytes(good)
    (d / "BA.png").write_bytes(b"\0" * (L.MAX_RAW_BYTES + 1))
    (d / "notes.txt").write_text("keep")
    c = cache(tmp_path, lambda *a: PngResp(good))
    names = {f.name for f in d.iterdir()}
    assert ".XQ.png.abc123.tmp" not in names and "BA.png" not in names and "notes.txt" in names
    assert c._have == {"Q9"} and "xq.png" not in names
    c.logo_for("XQ")
    assert list(c._pending) == ["XQ"]                  # refetched under the canonical name
    c.process_one()
    assert (d / "XQ.png").exists()


def test_logo_for_never_decodes(tmp_path, monkeypatch):
    d = tmp_path / "logos"
    d.mkdir()
    (d / "XQ.png").write_bytes(png_bytes(tile_with_tail()))
    c = cache(tmp_path, lambda *a: AssertionError("no network"))

    def no(*a, **k):
        raise AssertionError("decode/process on the caller thread")
    monkeypatch.setattr(L, "process_logo", no)
    monkeypatch.setattr(L, "open_png_safe", no)
    for _ in range(3):
        assert c.logo_for("XQ") is None
    assert list(c._loads) == [("XQ", 16)]              # one job, not one per call
    monkeypatch.undo()
    c.process_one()
    assert c.logo_for("XQ").size == (16, 16)


def test_worker_thread_serves_logo(tmp_path):
    import time as _t
    d = tmp_path / "logos"
    d.mkdir()
    (d / "XQ.png").write_bytes(png_bytes(tile_with_tail()))
    c = L.LogoCache(Config(), d, session=FakeSession(lambda *a: AssertionError("no network")), min_gap_s=0)
    c.start()
    try:
        assert c.logo_for("XQ") is None
        t_end = _t.monotonic() + 5
        while c.logo_for("XQ") is None and _t.monotonic() < t_end:
            _t.sleep(0.01)
        assert c.logo_for("XQ") is not None
    finally:
        c.stop()


def test_process_logo_then_draw_prepare_logo():
    from flightwall.render import draw
    out = L.process_logo(tile_with_tail(64), 16)
    lg = draw.prepare_logo(out, 16)
    assert lg is not None and lg.size == (16, 16)
    mask = lg.mask.tobytes() if hasattr(lg.mask, "tobytes") else bytes(lg.mask)
    rgb = lg.rgb.tobytes() if hasattr(lg.rgb, "tobytes") else bytes(lg.rgb)
    assert set(mask) <= {0, 255} and mask[0] == 0 and 0 < sum(1 for v in mask if v) < 256
    # opaque pixels keep the capped colours; the light tile background is gone
    opaque_rgb = [rgb[3 * i:3 * i + 3] for i, v in enumerate(mask) if v]
    assert max(max(p) for p in opaque_rgb) <= int(255 * L.MAX_LEVEL)
    assert not any(min(p) >= 235 for p in opaque_rgb)


# ------------------------------------------------------------ pixel-art look

def test_process_snaps_to_logo_colours_no_blended_edges():
    """Anti-aliased edges (pink between red and white) must not reach the panel."""
    big = tile_with_tail(256).resize((64, 64), Image.LANCZOS)   # real-world AA edges
    out = L.process_logo(big, 16)
    colours = {q[:3] for q in px(out) if q[3]}
    assert len(colours) == 2                                    # just red and white
    for r, g, b in colours:
        assert (r > g + 100) or min(r, g, b) >= 150             # no pink in-betweens


def test_palette_drops_blend_colours():
    red, white, pink = (230, 30, 40), (255, 255, 255), (242, 142, 147)
    assert L._is_blend(pink, [red, white])
    assert not L._is_blend((40, 60, 200), [red, white])


def test_sprites_are_valid_and_within_power_cap():
    from flightwall.data.logo_sprites import SPRITES, sprite
    cap = int(255 * L.MAX_LEVEL)
    for code, (grid, colours) in SPRITES.items():
        assert len(grid) == 16 and all(len(r) == 16 for r in grid), code
        assert set("".join(grid)) - {"."} <= set(colours), code
        assert all(max(c) <= cap for c in colours.values()), code
        im = sprite(code)
        assert im.size == (16, 16) and sprite(code, 24).size == (24, 24)


def test_sprite_wins_without_network_and_alias(tmp_path):
    sess = FakeSession([])
    cache = L.LogoCache(logo_dir=tmp_path, session=sess)
    assert cache.logo_for("lx").getpixel((10, 7))[3] == 255      # immediately, hand-drawn
    cache.want(["LX", "WK"])
    assert not cache._pending                                     # never downloaded
    cache.want(["DS", "EC", "U2"])
    assert not cache._pending
    assert cache.logo_for("DS") is cache.logo_for("U2")           # easyJet CH -> easyJet logo
