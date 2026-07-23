from datetime import datetime, timezone

import pytest

from strava_client import (
    _decode_polyline,
    _polyline_intersects_bounds,
    _simplify,
    add_months,
    parse_activity_id,
)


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


def test_decode_polyline_matches_known_example():
    # The canonical example from Google's encoded polyline algorithm docs.
    points = _decode_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@")
    expected = [(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]
    assert len(points) == len(expected)
    for (lat, lon), (elat, elon) in zip(points, expected):
        assert lat == pytest.approx(elat)
        assert lon == pytest.approx(elon)


def test_polyline_intersects_bounds_with_point_inside():
    points = [(63.0, 12.5)]
    assert _polyline_intersects_bounds(points, sw_lat=62.0, sw_lng=12.0, ne_lat=64.0, ne_lng=13.0)


def test_polyline_intersects_bounds_with_point_outside():
    points = [(10.0, 10.0)]
    assert not _polyline_intersects_bounds(points, sw_lat=62.0, sw_lng=12.0, ne_lat=64.0, ne_lng=13.0)


def test_polyline_intersects_bounds_when_only_middle_point_is_inside():
    points = [(61.0, 10.0), (63.0, 12.5), (61.0, 10.0)]
    assert _polyline_intersects_bounds(points, sw_lat=62.0, sw_lng=12.0, ne_lat=64.0, ne_lng=13.0)


def test_add_months_within_same_year():
    dt = datetime(2026, 5, 10, tzinfo=timezone.utc)
    assert add_months(dt, 1) == datetime(2026, 6, 10, tzinfo=timezone.utc)


def test_add_months_rolls_over_into_next_year():
    dt = datetime(2026, 12, 15, tzinfo=timezone.utc)
    assert add_months(dt, 1) == datetime(2027, 1, 15, tzinfo=timezone.utc)


def test_add_months_clamps_day_for_shorter_target_month():
    dt = datetime(2026, 1, 31, tzinfo=timezone.utc)
    assert add_months(dt, 1) == datetime(2026, 2, 28, tzinfo=timezone.utc)
