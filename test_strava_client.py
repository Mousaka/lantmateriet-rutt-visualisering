import pytest

from strava_client import parse_activity_id


def test_parse_activity_id_from_bare_id():
    assert parse_activity_id("12345678") == "12345678"


def test_parse_activity_id_from_url():
    assert parse_activity_id("https://www.strava.com/activities/12345678") == "12345678"


def test_parse_activity_id_from_url_with_trailing_slash():
    assert parse_activity_id("https://www.strava.com/activities/12345678/") == "12345678"


def test_parse_activity_id_rejects_garbage():
    with pytest.raises(ValueError):
        parse_activity_id("not an activity")
