import json
import math
import os
import re

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TOKENS_PATH = os.path.join(BASE_DIR, ".strava_tokens.json")

TOKEN_URL = "https://www.strava.com/oauth/token"
AUTHORIZE_URL = "https://www.strava.com/oauth/authorize"
API_BASE = "https://www.strava.com/api/v3"

CLIENT_ID = os.environ.get("STRAVA_CLIENT_ID")
CLIENT_SECRET = os.environ.get("STRAVA_CLIENT_SECRET")

ACTIVITY_ID_RE = re.compile(r"(\d+)/?$")

# Strava's latlng stream is recorded at up to 1Hz, so an hour-long activity
# can carry tens of thousands of points -- an order of magnitude more than
# the (already GPS-recorded) base GPX track. The map re-projects every point
# of every rendered layer on each animation frame of a zoom gesture, so
# leaving a stream at full density is what made zooming noticeably laggy
# once a Strava route was on screen. Simplifying here trims that down before
# it ever reaches the browser, well below what's visually distinguishable at
# the zoom levels the map renders (Lantmäteriet topowebb tops out at z15).
SIMPLIFY_TOLERANCE_DEGREES = 0.00002  # ~2m at Swedish latitudes


def _perpendicular_distance(point, start, end, lon_scale):
    # Longitude degrees cover less ground than latitude degrees away from the
    # equator, so scale by cos(latitude) -- otherwise tolerance would mean a
    # different physical distance depending on which way the track runs.
    px, py = point[0] * lon_scale, point[1]
    sx, sy = start[0] * lon_scale, start[1]
    ex, ey = end[0] * lon_scale, end[1]

    if (sx, sy) == (ex, ey):
        return math.hypot(px - sx, py - sy)

    num = abs((ey - sy) * px - (ex - sx) * py + ex * sy - ey * sx)
    den = math.hypot(ey - sy, ex - sx)
    return num / den


def _simplify(coords, tolerance):
    """Ramer-Douglas-Peucker simplification of a [lon, lat] coordinate list.

    Iterative (not recursive) so a long, mostly-straight activity can't run
    into Python's recursion limit.
    """
    if len(coords) < 3:
        return coords

    lon_scale = math.cos(math.radians(coords[0][1]))

    keep = [False] * len(coords)
    keep[0] = keep[-1] = True
    stack = [(0, len(coords) - 1)]

    while stack:
        start, end = stack.pop()
        if end - start < 2:
            continue

        dmax = 0.0
        index = start
        for i in range(start + 1, end):
            d = _perpendicular_distance(coords[i], coords[start], coords[end], lon_scale)
            if d > dmax:
                index, dmax = i, d

        if dmax > tolerance:
            keep[index] = True
            stack.append((start, index))
            stack.append((index, end))

    return [c for c, k in zip(coords, keep) if k]


def _load_all_tokens():
    if not os.path.exists(TOKENS_PATH):
        return {}
    with open(TOKENS_PATH, "r") as f:
        return json.load(f)


def _save_tokens_for_athlete(athlete_id, tokens):
    all_tokens = _load_all_tokens()
    all_tokens[str(athlete_id)] = tokens
    with open(TOKENS_PATH, "w") as f:
        json.dump(all_tokens, f)


def is_connected(athlete_id):
    return athlete_id is not None and str(athlete_id) in _load_all_tokens()


def exchange_code_for_tokens(code):
    """Exchange an OAuth code for tokens, returning the athlete ID they belong to."""
    resp = requests.post(TOKEN_URL, data={
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "code": code,
        "grant_type": "authorization_code",
    })
    resp.raise_for_status()
    data = resp.json()

    athlete_id = data["athlete"]["id"]
    _save_tokens_for_athlete(athlete_id, {
        "access_token": data["access_token"],
        "refresh_token": data["refresh_token"],
        "expires_at": data["expires_at"],
    })
    return athlete_id


def get_valid_access_token(athlete_id):
    tokens = _load_all_tokens().get(str(athlete_id))
    if not tokens:
        raise ValueError("Strava is not connected yet")
    return tokens["access_token"]


def refresh_access_token(athlete_id):
    tokens = _load_all_tokens().get(str(athlete_id))
    if not tokens:
        raise ValueError("Strava is not connected yet")

    resp = requests.post(TOKEN_URL, data={
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "grant_type": "refresh_token",
        "refresh_token": tokens["refresh_token"],
    })
    resp.raise_for_status()
    data = resp.json()
    _save_tokens_for_athlete(athlete_id, {
        "access_token": data["access_token"],
        "refresh_token": data["refresh_token"],
        "expires_at": data["expires_at"],
    })
    return data["access_token"]


def parse_activity_id(user_input):
    match = ACTIVITY_ID_RE.search(user_input.strip())
    if not match:
        raise ValueError(f"Could not find an activity ID in {user_input!r}")
    return match.group(1)


def _authorized_get(athlete_id, path, params=None):
    """GET API_BASE+path with the athlete's token, refreshing once and
    retrying on a 401 (Strava rotates the refresh token on each use, so
    refreshes are kept to a minimum rather than done pre-emptively).

    Returns the raw Response -- callers own status-code interpretation.
    """
    access_token = get_valid_access_token(athlete_id)
    resp = requests.get(
        f"{API_BASE}{path}",
        params=params,
        headers={"Authorization": f"Bearer {access_token}"},
    )

    if resp.status_code == 401:
        access_token = refresh_access_token(athlete_id)
        resp = requests.get(
            f"{API_BASE}{path}",
            params=params,
            headers={"Authorization": f"Bearer {access_token}"},
        )

    return resp


def fetch_activity_route(athlete_id, activity_id):
    resp = _authorized_get(
        athlete_id,
        f"/activities/{activity_id}/streams",
        {"keys": "latlng", "key_by_type": "true"},
    )

    if resp.status_code == 404:
        raise ValueError(f"Activity {activity_id} was not found (or isn't yours)")
    if resp.status_code in (401, 403):
        raise ValueError(f"Not authorized to read activity {activity_id} (private activity or missing scope?)")
    resp.raise_for_status()

    data = resp.json()
    latlng = data.get("latlng", {}).get("data")
    if not latlng:
        raise ValueError(f"Activity {activity_id} has no GPS data")

    coords = [[lon, lat] for lat, lon in latlng]
    coords = _simplify(coords, SIMPLIFY_TOLERANCE_DEGREES)

    # A second call for the activity's own detail fields (name/date/distance/
    # duration/elevation) -- the streams endpoint above only carries the raw
    # latlng samples, not any of the summary info the frontend's popup shows.
    details = _authorized_get(athlete_id, f"/activities/{activity_id}").json()

    return {
        "type": "Feature",
        "properties": {
            # The frontend needs this to key a route by activity ID (e.g. to
            # tell which of several simultaneously-shown routes to remove),
            # since the input that was fetched with can be a bare ID or a
            # full URL.
            "id": int(activity_id),
            "name": details.get("name"),
            "type": details.get("sport_type") or details.get("type"),
            "distance_km": round(details.get("distance", 0) / 1000, 1),
            "moving_time_s": details.get("moving_time", 0),
            "elevation_gain_m": round(details.get("total_elevation_gain", 0)),
            "start_date_local": details.get("start_date_local"),
        },
        "geometry": {"type": "LineString", "coordinates": coords},
    }


def fetch_recent_activities(athlete_id, count=10):
    """Return the athlete's `count` most recent activities (newest first) as
    a list of summary dicts, ready to hand to the frontend as-is."""
    resp = _authorized_get(athlete_id, "/athlete/activities", {"per_page": count})

    if resp.status_code == 429:
        raise ValueError("Strava rate limit reached -- please wait a few minutes and try again")
    resp.raise_for_status()

    activities = resp.json()
    return [
        {
            "id": a["id"],
            "name": a["name"],
            "type": a.get("sport_type") or a.get("type"),
            "distance_km": round(a.get("distance", 0) / 1000, 1),
        }
        for a in activities
    ]
