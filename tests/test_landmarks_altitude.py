"""Radar landmarks and the QNH altitude correction."""

from __future__ import annotations

import pytest
from PIL import Image

from flightwall.data import tracker, weather
from flightwall.models import Aircraft
from flightwall.render import landmarks
from flightwall.render.modes import radar

ZURICH = (47.3769, 8.5417)   # the repo's generic default location


def test_landmarks_file_loads_and_is_sane():
    items = landmarks.load()
    assert len(items) > 50
    assert {lm.kind for lm in items} == {"city", "mountain", "airport"}
    for lm in items:
        assert 45.5 < lm.lat < 48.0 and 5.8 < lm.lon < 10.6, lm      # Switzerland + border region
        assert 1 <= lm.rank <= 3 and lm.label == lm.label.upper() and len(lm.label) <= 7


def test_nearby_sorted_by_rank_then_distance():
    near = landmarks.nearby(*ZURICH, 20)
    labels = [lm.label for lm, _, _ in near]
    assert "ZH" in labels and "ZRH" in labels and "UETLI" in labels
    ranks = [lm.rank for lm, _, _ in near]
    assert ranks == sorted(ranks)
    assert all(d <= 20 for _, d, _ in near)


@pytest.mark.parametrize("large", [True, False])
@pytest.mark.parametrize("radius", [5, 15, 30, 50])
def test_layout_fits_without_overlap(large, radius):
    from flightwall.render import fonts
    f = fonts.get("5x7" if large else "tom-thumb")
    marks = radar.landmark_layout(*ZURICH, float(radius), 0, large)
    assert len(marks) <= radar.MAX_LANDMARKS
    boxes = []
    for kind, x, y, label, tx, ty in marks:
        assert (x - radar.CX) ** 2 + (y - radar.CY) ** 2 <= radar.R ** 2     # marker inside the scope
        w = f.width(label)
        assert 0 <= tx and tx + w <= radar.SX + radar.S                        # text stays in the scope half
        boxes.append((tx, ty, tx + w - 1, ty + f.metrics.cap_height - 1))
    for i, a in enumerate(boxes):
        for b in boxes[i + 1:]:
            assert not radar._overlaps(a, b)


def test_landmarks_can_be_switched_off():
    from flightwall.config import Config
    from flightwall.render import snapshots
    c = Config()
    on = Image.new("RGB", (128, 64))
    s = radar.RadarScreen()
    ctx = snapshots._ctx(c, [])
    s.update(ctx, 0.0)
    s.render(on, 0.0, ctx)
    c.display.radar_landmarks = False
    off = Image.new("RGB", (128, 64))
    s.render(off, 0.0, snapshots._ctx(c, []))
    assert on.tobytes() != off.tobytes()


def _ac(alt, ground=False):
    return Aircraft(hex="abc123", lat=47.4, lon=9.3, alt_ft=alt, on_ground=ground)


def test_qnh_correction_only_below_transition():
    assert tracker.qnh_correct(_ac(1100), 1033.25).alt_ft == 1100 + 540     # high pressure: raw too low
    assert tracker.qnh_correct(_ac(3000), 1003.25).alt_ft == 3000 - 270
    assert tracker.qnh_correct(_ac(35000), 1033.25).alt_ft == 35000         # flight levels untouched
    assert tracker.qnh_correct(_ac(1100), None).alt_ft == 1100
    assert tracker.qnh_correct(_ac(1100), 500.0).alt_ft == 1100             # implausible pressure ignored
    assert tracker.qnh_correct(_ac(None), 1030.0).alt_ft is None
    assert tracker.qnh_correct(_ac(0, ground=True), 1030.0).on_ground


def test_open_meteo_pressure_parsed():
    w = weather.parse_open_meteo({"current": {"temperature_2m": 2.0, "weather_code": 0, "is_day": 1,
                                              "pressure_msl": 1031.4}})
    assert w.pressure_hpa == 1031.4
    w = weather.parse_open_meteo({"current": {"temperature_2m": 2.0, "pressure_msl": "x"}})
    assert w.pressure_hpa is None


def test_geometric_altitude_not_corrected_and_no_fl_jump():
    from dataclasses import replace
    geo_ac = replace(_ac(1100), alt_geometric=True)
    assert tracker.qnh_correct(geo_ac, 1033.25).alt_ft == 1100              # GNSS height is true already
    assert tracker.qnh_correct(_ac(5800), 1033.25).alt_ft == 5800           # would become FL: stays raw
    assert tracker.qnh_correct(_ac(5000), 1033.25).alt_ft == 5540


def test_provider_marks_geometric_fallback():
    from flightwall.data.providers import parse_readsb_aircraft as parse
    a = parse({"hex": "abc123", "lat": 47.0, "lon": 8.0, "alt_geom": 3000}, "test")
    assert a.alt_ft == 3000 and a.alt_geometric
    b = parse({"hex": "abc123", "lat": 47.0, "lon": 8.0, "alt_baro": 3000, "alt_geom": 3100}, "test")
    assert b.alt_ft == 3000 and not b.alt_geometric


def test_city_line_says_from_and_to():
    from flightwall.render import flightinfo as fi
    assert fi.from_to("Leipzig", "Heraklion") == "from Leipzig to Heraklion"
    assert fi.from_to("Leipzig", None) == "from Leipzig"
    assert fi.from_to(None, "Heraklion") == "to Heraklion"
    assert fi.from_to(None, None) == ""
