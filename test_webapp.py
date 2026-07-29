import os

# webapp.py requires these at import time (see _require_env) and would
# otherwise fail before a single test could run.
os.environ.setdefault("LANTMATERIET_USERNAME", "test-user")
os.environ.setdefault("LANTMATERIET_PASSWORD", "test-pass")

# webapp.py also does `tile_url_template = get_tile_url(username, password)`
# at import time, which is a real network call to Lantmäteriet's WMTS
# capabilities endpoint -- neutralize it before `import webapp` runs, since
# `from lantmateriet_tiles import get_tile_url` binds the name at that point.
# Safe as long as no earlier-imported test module has already imported
# webapp.py for real (true today -- test_webapp_tiles.py never imports it).
import lantmateriet_tiles

lantmateriet_tiles.get_tile_url = lambda username, password: "https://example.invalid/{z}/{x}/{y}.png"

import webapp  # noqa: E402


def test_activity_photos_route_returns_photos_when_connected(monkeypatch):
    monkeypatch.setattr(webapp.strava_client, "is_connected", lambda athlete_id: True)
    monkeypatch.setattr(
        webapp.strava_client, "fetch_activity_photos",
        lambda athlete_id, activity_id: [{"id": "p1", "lat": 63.1, "lon": 12.6, "url": "https://cdn/p1.jpg", "caption": ""}],
    )

    client = webapp.app.test_client()
    resp = client.get("/strava/activity/555/photos")

    assert resp.status_code == 200
    assert resp.get_json() == {"photos": [
        {"id": "p1", "lat": 63.1, "lon": 12.6, "url": "https://cdn/p1.jpg", "caption": ""},
    ]}


def test_activity_photos_route_requires_strava_connection(monkeypatch):
    monkeypatch.setattr(webapp.strava_client, "is_connected", lambda athlete_id: False)

    client = webapp.app.test_client()
    resp = client.get("/strava/activity/555/photos")

    assert resp.status_code == 400
    assert resp.get_json() == {"error": "Connect to Strava first"}


def test_activity_photos_route_surfaces_upstream_error(monkeypatch):
    monkeypatch.setattr(webapp.strava_client, "is_connected", lambda athlete_id: True)

    def raise_rate_limit(athlete_id, activity_id):
        raise ValueError("Strava rate limit reached -- please wait a few minutes and try again")

    monkeypatch.setattr(webapp.strava_client, "fetch_activity_photos", raise_rate_limit)

    client = webapp.app.test_client()
    resp = client.get("/strava/activity/555/photos")

    assert resp.status_code == 400
    assert resp.get_json() == {"error": "Strava rate limit reached -- please wait a few minutes and try again"}
