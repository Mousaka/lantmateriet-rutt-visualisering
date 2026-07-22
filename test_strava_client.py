import pytest

from strava_client import _simplify, parse_activity_id


def test_parse_activity_id_from_bare_id():
    assert parse_activity_id("12345678") == "12345678"


def test_parse_activity_id_from_url():
    assert parse_activity_id("https://www.strava.com/activities/12345678") == "12345678"


def test_parse_activity_id_from_url_with_trailing_slash():
    assert parse_activity_id("https://www.strava.com/activities/12345678/") == "12345678"


def test_parse_activity_id_rejects_garbage():
    with pytest.raises(ValueError):
        parse_activity_id("not an activity")


def test_simplify_collapses_a_straight_line():
    coords = [[12.5 + i * 0.0001, 63.0] for i in range(50)]
    assert _simplify(coords, tolerance=0.00002) == [coords[0], coords[-1]]


def test_simplify_keeps_a_point_that_deviates_beyond_tolerance():
    coords = [[12.5, 63.0], [12.51, 63.0], [12.52, 63.05], [12.53, 63.0], [12.54, 63.0]]
    simplified = _simplify(coords, tolerance=0.00002)
    assert coords[2] in simplified


def test_simplify_leaves_short_lines_untouched():
    coords = [[12.5, 63.0], [12.51, 63.01]]
    assert _simplify(coords, tolerance=0.00002) == coords
