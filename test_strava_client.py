import json
import os
from datetime import datetime, timezone

import pytest
import requests

import strava_client
from strava_client import (
    _decode_polyline,
    _polyline_intersects_bounds,
    _simplify,
    add_months,
    check_config,
    fetch_activity_photos,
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


def test_check_config_is_a_noop_when_both_unset(monkeypatch):
    monkeypatch.setattr(strava_client, "CLIENT_ID", None)
    monkeypatch.setattr(strava_client, "CLIENT_SECRET", None)
    check_config()


def test_check_config_is_a_noop_when_both_set(monkeypatch):
    monkeypatch.setattr(strava_client, "CLIENT_ID", "test-id")
    monkeypatch.setattr(strava_client, "CLIENT_SECRET", "test-secret")
    check_config()


def test_check_config_raises_when_only_client_id_is_set(monkeypatch):
    monkeypatch.setattr(strava_client, "CLIENT_ID", "test-id")
    monkeypatch.setattr(strava_client, "CLIENT_SECRET", None)
    with pytest.raises(RuntimeError, match="STRAVA_CLIENT_SECRET"):
        check_config()


def test_check_config_raises_when_only_client_secret_is_set(monkeypatch):
    monkeypatch.setattr(strava_client, "CLIENT_ID", None)
    monkeypatch.setattr(strava_client, "CLIENT_SECRET", "test-secret")
    with pytest.raises(RuntimeError, match="STRAVA_CLIENT_ID"):
        check_config()


@pytest.fixture
def token_store(tmp_path, monkeypatch):
    """Point strava_client at a throwaway token file.

    Mandatory isolation: the module-level TOKENS_PATH otherwise points at the
    real .strava_tokens.json and a test would overwrite live credentials.
    """
    path = tmp_path / "tokens.json"
    monkeypatch.setattr(strava_client, "TOKENS_PATH", str(path))
    if hasattr(strava_client, "LOCK_PATH"):
        monkeypatch.setattr(strava_client, "LOCK_PATH", str(path) + ".lock")
    monkeypatch.setattr(strava_client, "CLIENT_ID", "test-id")
    monkeypatch.setattr(strava_client, "CLIENT_SECRET", "test-secret")
    monkeypatch.setattr(strava_client, "_tokens_cache", (None, None, None))

    def seed(athlete_id, **tokens):
        path.write_text(json.dumps({str(athlete_id): {
            "access_token": "at-old", "refresh_token": "rt-old", "expires_at": 0, **tokens,
        }}))

    return seed, path


def test_load_all_tokens_serves_a_cache_hit_without_rereading_the_file(token_store):
    seed, path = token_store
    seed(42)

    first = strava_client._load_all_tokens()
    # Overwrite the file's *content* without touching its mtime, so a
    # correct cache hit still returns the pre-overwrite data.
    stat = os.stat(path)
    path.write_text(json.dumps({"999": {"access_token": "at-injected"}}))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    second = strava_client._load_all_tokens()

    assert second == first
    assert "999" not in second


def test_load_all_tokens_invalidates_the_cache_when_the_file_changes(token_store):
    seed, path = token_store
    seed(42)

    strava_client._load_all_tokens()
    strava_client._save_tokens_for_athlete(43, {
        "access_token": "at-43", "refresh_token": "rt-43", "expires_at": 0,
    })

    tokens = strava_client._load_all_tokens()

    assert set(tokens) == {"42", "43"}


def test_authorized_get_refreshes_once_and_retries_on_401(requests_mock, token_store):
    seed, path = token_store
    seed(42)

    # First API call 401s, the retry (after refresh) succeeds.
    requests_mock.get(
        f"{strava_client.API_BASE}/athlete/activities",
        [{"status_code": 401, "json": {}}, {"status_code": 200, "json": [{"id": 1}]}],
    )
    requests_mock.post(strava_client.TOKEN_URL, json={
        "access_token": "at-new", "refresh_token": "rt-new", "expires_at": 9999999999,
    })

    resp = strava_client._authorized_get(42, "/athlete/activities")

    assert resp.status_code == 200
    # (a) exactly one refresh -- not zero, not a loop
    assert len([r for r in requests_mock.request_history if r.method == "POST"]) == 1
    # (b) the retry used the NEW token, not the stale one
    assert requests_mock.request_history[-1].headers["Authorization"] == "Bearer at-new"
    # (c) rotation persisted -- Strava invalidates rt-old, so keeping it locks the athlete out
    stored = json.loads(path.read_text())["42"]
    assert stored["refresh_token"] == "rt-new"
    assert stored["access_token"] == "at-new"


def test_authorized_get_does_not_refresh_twice_when_the_new_token_also_401s(requests_mock, token_store):
    seed, path = token_store
    seed(42)

    requests_mock.get(
        f"{strava_client.API_BASE}/athlete/activities",
        [{"status_code": 401, "json": {}}, {"status_code": 401, "json": {}}],
    )
    requests_mock.post(strava_client.TOKEN_URL, json={
        "access_token": "at-new", "refresh_token": "rt-new", "expires_at": 9999999999,
    })

    resp = strava_client._authorized_get(42, "/athlete/activities")

    assert resp.status_code == 401
    assert len([r for r in requests_mock.request_history if r.method == "POST"]) == 1


def test_authorized_get_turns_a_timeout_into_a_user_facing_valueerror(requests_mock, token_store):
    seed, _ = token_store
    seed(42)

    requests_mock.get(
        f"{strava_client.API_BASE}/athlete/activities",
        exc=requests.exceptions.ConnectTimeout,
    )

    with pytest.raises(ValueError, match="not reachable"):
        strava_client._authorized_get(42, "/athlete/activities")


def test_authorized_get_turns_a_connection_error_into_a_user_facing_valueerror(requests_mock, token_store):
    seed, _ = token_store
    seed(42)

    requests_mock.get(
        f"{strava_client.API_BASE}/athlete/activities",
        exc=requests.exceptions.ConnectionError,
    )

    with pytest.raises(ValueError, match="not reachable"):
        strava_client._authorized_get(42, "/athlete/activities")


def test_exchange_code_for_tokens_saves_all_fields_and_returns_athlete_id(requests_mock, token_store):
    _, path = token_store

    requests_mock.post(strava_client.TOKEN_URL, json={
        "access_token": "at-1", "refresh_token": "rt-1", "expires_at": 1234567890,
        "athlete": {"id": 99},
    })

    athlete_id = strava_client.exchange_code_for_tokens("the-code")

    assert athlete_id == 99
    sent = requests_mock.request_history[0]
    body = dict(pair.split("=") for pair in sent.text.split("&"))
    assert body["client_id"] == "test-id"
    assert body["client_secret"] == "test-secret"
    assert body["code"] == "the-code"
    assert body["grant_type"] == "authorization_code"

    stored = json.loads(path.read_text())["99"]
    assert stored == {"access_token": "at-1", "refresh_token": "rt-1", "expires_at": 1234567890}


def test_exchange_code_for_tokens_raises_on_non_2xx(requests_mock, token_store):
    requests_mock.post(strava_client.TOKEN_URL, status_code=400, json={"message": "bad code"})

    with pytest.raises(requests.HTTPError):
        strava_client.exchange_code_for_tokens("bad-code")


def test_refresh_access_token_sends_stored_refresh_token_and_persists_rotation(requests_mock, token_store):
    seed, path = token_store
    seed(42, refresh_token="rt-old")

    requests_mock.post(strava_client.TOKEN_URL, json={
        "access_token": "at-new", "refresh_token": "rt-new", "expires_at": 9999999999,
    })

    access_token = strava_client.refresh_access_token(42)

    assert access_token == "at-new"
    sent = requests_mock.request_history[0]
    body = dict(pair.split("=") for pair in sent.text.split("&"))
    assert body["grant_type"] == "refresh_token"
    assert body["refresh_token"] == "rt-old"

    stored = json.loads(path.read_text())["42"]
    assert stored["refresh_token"] == "rt-new"
    assert stored["access_token"] == "at-new"


def test_refresh_access_token_raises_on_non_2xx(requests_mock, token_store):
    seed, _ = token_store
    seed(42)
    requests_mock.post(strava_client.TOKEN_URL, status_code=401, json={})

    with pytest.raises(requests.HTTPError):
        strava_client.refresh_access_token(42)


def test_refresh_access_token_raises_for_unknown_athlete(token_store):
    with pytest.raises(ValueError, match="Strava is not connected yet"):
        strava_client.refresh_access_token(999)


def test_get_valid_access_token_raises_for_unknown_athlete(token_store):
    with pytest.raises(ValueError, match="Strava is not connected yet"):
        strava_client.get_valid_access_token(999)


def test_fetch_activity_route_happy_path(requests_mock, token_store):
    seed, _ = token_store
    seed(42)

    latlng = [[63.0 + i * 0.0001, 12.5] for i in range(10)]
    requests_mock.get(
        f"{strava_client.API_BASE}/activities/555/streams",
        json={"latlng": {"data": latlng}},
    )
    requests_mock.get(
        f"{strava_client.API_BASE}/activities/555",
        json={
            "name": "Morning Run",
            "sport_type": "Run",
            "type": "Run",
            "distance": 5432,
            "moving_time": 1800,
            "total_elevation_gain": 42.4,
            "start_date_local": "2026-07-01T06:00:00Z",
        },
    )

    feature = strava_client.fetch_activity_route(42, "555")

    assert feature["type"] == "Feature"
    assert feature["properties"]["id"] == 555
    assert feature["properties"]["name"] == "Morning Run"
    assert feature["properties"]["type"] == "Run"
    assert feature["properties"]["distance_km"] == pytest.approx(5.4)
    assert feature["properties"]["moving_time_s"] == 1800
    assert feature["properties"]["elevation_gain_m"] == 42
    assert feature["properties"]["total_photo_count"] == 0
    assert feature["geometry"]["type"] == "LineString"
    # Straight-ish line at RDP tolerance simplifies down to endpoints only.
    assert feature["geometry"]["coordinates"] == [[12.5, 63.0], [12.5, 63.0009]]


def test_fetch_activity_route_404_raises_not_found(requests_mock, token_store):
    seed, _ = token_store
    seed(42)
    requests_mock.get(f"{strava_client.API_BASE}/activities/555/streams", status_code=404, json={})

    with pytest.raises(ValueError, match="was not found"):
        strava_client.fetch_activity_route(42, "555")


@pytest.mark.parametrize("status_code", [401, 403])
def test_fetch_activity_route_401_403_raises_not_authorized(requests_mock, token_store, status_code):
    seed, _ = token_store
    seed(42)
    # Both GETs return the same auth-failure status so the refresh-and-retry
    # in _authorized_get doesn't mask it with a second, different response.
    requests_mock.get(
        f"{strava_client.API_BASE}/activities/555/streams",
        [{"status_code": status_code, "json": {}}, {"status_code": status_code, "json": {}}],
    )
    requests_mock.post(strava_client.TOKEN_URL, json={
        "access_token": "at-new", "refresh_token": "rt-new", "expires_at": 9999999999,
    })

    with pytest.raises(ValueError, match="Not authorized"):
        strava_client.fetch_activity_route(42, "555")


def test_fetch_activity_route_empty_latlng_raises_no_gps_data(requests_mock, token_store):
    seed, _ = token_store
    seed(42)
    requests_mock.get(f"{strava_client.API_BASE}/activities/555/streams", json={"latlng": {"data": []}})

    with pytest.raises(ValueError, match="no GPS data"):
        strava_client.fetch_activity_route(42, "555")


def test_fetch_activity_route_detail_429_raises_instead_of_zeroed_feature(requests_mock, token_store):
    seed, _ = token_store
    seed(42)
    latlng = [[63.0, 12.5], [63.001, 12.501], [63.002, 12.502]]
    requests_mock.get(
        f"{strava_client.API_BASE}/activities/555/streams",
        json={"latlng": {"data": latlng}},
    )
    requests_mock.get(f"{strava_client.API_BASE}/activities/555", status_code=429, json={})

    with pytest.raises(ValueError, match="rate limit"):
        strava_client.fetch_activity_route(42, "555")


def test_fetch_activity_photos_filters_photos_without_location(requests_mock, token_store):
    seed, _ = token_store
    seed(42)
    requests_mock.get(f"{strava_client.API_BASE}/activities/555/photos", json=[
        {
            "unique_id": "with-location", "caption": "Summit", "location": [63.1, 12.6],
            "urls": {"600": "https://cdn.example/with-location.jpg"},
        },
        {
            "unique_id": "no-location", "caption": "No GPS", "location": None,
            "urls": {"600": "https://cdn.example/no-location.jpg"},
        },
    ])

    photos = fetch_activity_photos(42, "555")

    assert photos == [{
        "id": "with-location",
        "lat": 63.1,
        "lon": 12.6,
        "url": "https://cdn.example/with-location.jpg",
        "caption": "Summit",
    }]


def test_fetch_activity_photos_sends_expected_params(requests_mock, token_store):
    seed, _ = token_store
    seed(42)
    requests_mock.get(f"{strava_client.API_BASE}/activities/555/photos", json=[])

    fetch_activity_photos(42, "555")

    sent = requests_mock.request_history[0]
    assert sent.qs["size"] == ["600"]
    assert sent.qs["photo_sources"] == ["true"]


def test_fetch_activity_photos_empty_list_returns_empty_list(requests_mock, token_store):
    seed, _ = token_store
    seed(42)
    requests_mock.get(f"{strava_client.API_BASE}/activities/555/photos", json=[])

    assert fetch_activity_photos(42, "555") == []


def test_fetch_activity_photos_404_raises_not_found(requests_mock, token_store):
    seed, _ = token_store
    seed(42)
    requests_mock.get(f"{strava_client.API_BASE}/activities/555/photos", status_code=404, json={})

    with pytest.raises(ValueError, match="was not found"):
        fetch_activity_photos(42, "555")


@pytest.mark.parametrize("status_code", [401, 403])
def test_fetch_activity_photos_401_403_raises_not_authorized(requests_mock, token_store, status_code):
    seed, _ = token_store
    seed(42)
    requests_mock.get(
        f"{strava_client.API_BASE}/activities/555/photos",
        [{"status_code": status_code, "json": {}}, {"status_code": status_code, "json": {}}],
    )
    requests_mock.post(strava_client.TOKEN_URL, json={
        "access_token": "at-new", "refresh_token": "rt-new", "expires_at": 9999999999,
    })

    with pytest.raises(ValueError, match="Not authorized"):
        fetch_activity_photos(42, "555")


def test_fetch_activity_photos_429_raises_rate_limit(requests_mock, token_store):
    seed, _ = token_store
    seed(42)
    requests_mock.get(f"{strava_client.API_BASE}/activities/555/photos", status_code=429, json={})

    with pytest.raises(ValueError, match="rate limit"):
        fetch_activity_photos(42, "555")


def test_fetch_recent_activities_429_raises_rate_limit_error(requests_mock, token_store):
    seed, _ = token_store
    seed(42)
    requests_mock.get(f"{strava_client.API_BASE}/athlete/activities", status_code=429, json={})

    with pytest.raises(ValueError, match="rate limit"):
        strava_client.fetch_recent_activities(42)


def test_fetch_recent_activities_happy_path_prefers_sport_type_and_rounds_distance(requests_mock, token_store):
    seed, _ = token_store
    seed(42)
    requests_mock.get(f"{strava_client.API_BASE}/athlete/activities", json=[
        {
            "id": 1, "name": "Evening Ride", "type": "Ride", "sport_type": "MountainBikeRide",
            "distance": 12345, "start_date_local": "2026-07-01T18:00:00Z",
        },
    ])

    activities = strava_client.fetch_recent_activities(42)

    assert activities == [{
        "id": 1,
        "name": "Evening Ride",
        "type": "MountainBikeRide",
        "distance_km": pytest.approx(12.3),
        "start_date_local": "2026-07-01T18:00:00Z",
    }]


def test_fetch_activities_in_area_stops_on_a_short_page(requests_mock, token_store):
    seed, _ = token_store
    seed(42)
    requests_mock.get(f"{strava_client.API_BASE}/athlete/activities", json=[
        {
            "id": 1, "name": "In bounds", "type": "Run", "distance": 1000,
            "start_date_local": "2026-07-01T06:00:00Z",
            "map": {"summary_polyline": "_p~iF~ps|U_ulLnnqC_mqNvxq`@"},
        },
    ])

    matches = strava_client.fetch_activities_in_area(
        42, after_epoch=0, before_epoch=9999999999,
        sw_lat=30, sw_lng=-130, ne_lat=50, ne_lng=-110,
    )

    assert len(matches) == 1
    assert matches[0]["id"] == 1
    assert len([r for r in requests_mock.request_history if r.method == "GET"]) == 1


def test_fetch_activities_in_area_stops_at_max_pages(requests_mock, token_store):
    seed, _ = token_store
    seed(42)
    full_page = [
        {
            "id": i, "name": f"Activity {i}", "type": "Run", "distance": 1000,
            "start_date_local": "2026-07-01T06:00:00Z",
            "map": {"summary_polyline": "_p~iF~ps|U_ulLnnqC_mqNvxq`@"},
        }
        for i in range(strava_client.AREA_SEARCH_PER_PAGE)
    ]
    requests_mock.get(f"{strava_client.API_BASE}/athlete/activities", json=full_page)

    strava_client.fetch_activities_in_area(
        42, after_epoch=0, before_epoch=9999999999,
        sw_lat=30, sw_lng=-130, ne_lat=50, ne_lng=-110,
    )

    get_requests = [r for r in requests_mock.request_history if r.method == "GET"]
    assert len(get_requests) == strava_client.AREA_SEARCH_MAX_PAGES


def test_fetch_activities_in_area_skips_activities_without_a_polyline(requests_mock, token_store):
    seed, _ = token_store
    seed(42)
    requests_mock.get(f"{strava_client.API_BASE}/athlete/activities", json=[
        {"id": 1, "name": "No map", "type": "Run", "distance": 1000, "start_date_local": "2026-07-01T06:00:00Z"},
    ])

    matches = strava_client.fetch_activities_in_area(
        42, after_epoch=0, before_epoch=9999999999,
        sw_lat=30, sw_lng=-130, ne_lat=50, ne_lng=-110,
    )

    assert matches == []


def test_fetch_activities_in_area_excludes_out_of_bounds_polylines(requests_mock, token_store):
    seed, _ = token_store
    seed(42)
    requests_mock.get(f"{strava_client.API_BASE}/athlete/activities", json=[
        {
            "id": 1, "name": "Out of bounds", "type": "Run", "distance": 1000,
            "start_date_local": "2026-07-01T06:00:00Z",
            "map": {"summary_polyline": "_p~iF~ps|U_ulLnnqC_mqNvxq`@"},
        },
    ])

    matches = strava_client.fetch_activities_in_area(
        42, after_epoch=0, before_epoch=9999999999,
        sw_lat=-10, sw_lng=-10, ne_lat=10, ne_lng=10,
    )

    assert matches == []


def test_fetch_activities_in_area_sorts_newest_first(requests_mock, token_store):
    seed, _ = token_store
    seed(42)
    encoded = "_p~iF~ps|U_ulLnnqC_mqNvxq`@"
    requests_mock.get(f"{strava_client.API_BASE}/athlete/activities", json=[
        {
            "id": 1, "name": "Older", "type": "Run", "distance": 1000,
            "start_date_local": "2026-01-01T06:00:00Z", "map": {"summary_polyline": encoded},
        },
        {
            "id": 2, "name": "Newer", "type": "Run", "distance": 1000,
            "start_date_local": "2026-06-01T06:00:00Z", "map": {"summary_polyline": encoded},
        },
    ])

    matches = strava_client.fetch_activities_in_area(
        42, after_epoch=0, before_epoch=9999999999,
        sw_lat=30, sw_lng=-130, ne_lat=50, ne_lng=-110,
    )

    assert [m["id"] for m in matches] == [2, 1]
