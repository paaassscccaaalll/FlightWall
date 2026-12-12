from flightwall import units


def test_altitude_aviation():
    assert units.format_altitude(35025, "aviation") == "FL350"
    assert units.format_altitude(6000, "aviation") == "FL060"
    assert units.format_altitude(4475, "aviation") == "4500FT"
    assert units.format_altitude(0, "aviation") == "GND"
    assert units.format_altitude(None, "aviation") == ""
    assert units.format_altitude(12000, "aviation", on_ground=True) == "GND"


def test_altitude_metric_imperial():
    assert units.format_altitude(35000, "metric") == "10670M"
    assert units.format_altitude(35000, "imperial") == "35000FT"
    assert units.format_altitude(3449, "imperial") == "3400FT"


def test_speed():
    assert units.format_speed(452, "aviation") == "452KT"
    assert units.format_speed(452, "metric") == "837KM/H"
    assert units.format_speed(452, "imperial") == "520MPH"
    assert units.format_speed(None, "metric") == ""


def test_distance():
    assert units.format_distance(6.4, "aviation") == "3.5NM"
    assert units.format_distance(28.7, "aviation") == "15NM"
    assert units.format_distance(6.4, "metric") == "6.4KM"
    assert units.format_distance(22.3, "metric") == "22KM"
    assert units.format_distance(10.0, "imperial") == "6.2MI"
    assert units.format_distance(None) == ""
    assert units.format_distance(0.0, "metric") == "0.0KM"


def test_split_altitude():
    assert units.altitude_value(35000, "aviation") == ("350", "FL")
    assert units.altitude_value(4500, "aviation") == ("4500", "FT")
    assert units.altitude_value(None, "metric") == ("", "")


def test_compact_enough():
    # the longest realistic strings must stay short for a 128 px wide panel
    for u in ("aviation", "metric", "imperial"):
        assert len(units.format_altitude(45000, u)) <= 7
        assert len(units.format_speed(650, u)) <= 8
        assert len(units.format_distance(49.9, u)) <= 5
