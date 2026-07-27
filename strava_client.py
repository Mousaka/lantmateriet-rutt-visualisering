import calendar
import json
import math
import os
import re

import requests

from secure_files import open_private

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TOKENS_PATH = os.path.join(BASE_DIR, ".strava_tokens.json")

TOKEN_URL = "https://www.strava.com/oauth/token"
AUTHORIZE_URL = "https://www.strava.com/oauth/authorize"
API_BASE = "https://www.strava.com/api/v3"

# (connect, read). Strava's activity-list endpoint is genuinely slow for
# large date windows, hence the roomier read budget.
STRAVA_TIMEOUT = (3.05, 20)

CLIENT_ID = os.environ.get("STRAVA_CLIENT_ID")
CLIENT_SECRET = os.environ.get("STRAVA_CLIENT_SECRET")

ACTIVITY_ID_RE = re.compile(r"(\d+)/?$")

# Strava's latlng stream is recorded at up to 1Hz, tens of thousands of points
# for an hour-long activity -- re-projecting all of them every zoom frame is
# what made zooming laggy once a route was on screen. Simplify before it
# reaches the browser, well below what's visible at the map's max zoom (z15).
SIMPLIFY_TOLERANCE_DEGREES = 0.00002  # ~2m at Swedish latitudes


def _perpendicular_distance(point, start, end, lon_scale):
    # Longitude degrees cover less ground than latitude degrees away from the
    # equator, so scale by cos(latitude) -- otherwise tolerance would vary
    # with the track's direction.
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


def _decode_polyline(encoded):
    """Decode a Google encoded polyline (precision 5) into a list of (lat, lon)
    points. Same format Strava uses for map.summary_polyline/map.polyline."""
    points = []
    lat = lon = 0
    index = 0
    length = len(encoded)

    while index < length:
        for coord_is_lat in (True, False):
            shift = result = 0
            while True:
                byte = ord(encoded[index]) - 63
                index += 1
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            delta = ~(result >> 1) if result & 1 else (result >> 1)
            if coord_is_lat:
                lat += delta
            else:
                lon += delta
        points.append((lat / 1e5, lon / 1e5))

    return points


def _polyline_intersects_bounds(points, sw_lat, sw_lng, ne_lat, ne_lng):
    """True if any decoded (lat, lon) point falls within the given box."""
    return any(sw_lat <= lat <= ne_lat and sw_lng <= lon <= ne_lng for lat, lon in points)


def add_months(dt, months):
    """Add whole calendar months to dt, clamping the day if the target month
    is shorter (e.g. Jan 31 + 1 month -> Feb 28/29) rather than overflowing
    into the following month."""
    month_index = dt.month - 1 + months
    year = dt.year + month_index // 12
    month = month_index % 12 + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def _load_all_tokens():
    if not os.path.exists(TOKENS_PATH):
        return {}
    os.chmod(TOKENS_PATH, 0o600)  # repair installs created before this was enforced
    with open(TOKENS_PATH, "r") as f:
        return json.load(f)


def _save_tokens_for_athlete(athlete_id, tokens):
    all_tokens = _load_all_tokens()
    all_tokens[str(athlete_id)] = tokens
    # open_private, not open(): every visitor's tokens live in this one file, so
    # a world-readable window here leaks all of them, not just this athlete's.
    # (A future atomic-write pass replacing this with a temp-file+os.replace
    # sequence must create the temp file with open_private too, since
    # os.replace preserves the source file's mode.)
    with open_private(TOKENS_PATH) as f:
        json.dump(all_tokens, f)
    os.chmod(TOKENS_PATH, 0o600)


def is_connected(athlete_id):
    return athlete_id is not None and str(athlete_id) in _load_all_tokens()


def exchange_code_for_tokens(code):
    """Exchange an OAuth code for tokens, returning the athlete ID they belong to."""
    resp = requests.post(TOKEN_URL, data={
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "code": code,
        "grant_type": "authorization_code",
    }, timeout=STRAVA_TIMEOUT)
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
    }, timeout=STRAVA_TIMEOUT)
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
    try:
        resp = requests.get(
            f"{API_BASE}{path}",
            params=params,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=STRAVA_TIMEOUT,
        )

        if resp.status_code == 401:
            access_token = refresh_access_token(athlete_id)
            resp = requests.get(
                f"{API_BASE}{path}",
                params=params,
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=STRAVA_TIMEOUT,
            )
    except requests.exceptions.Timeout:
        raise ValueError("Strava did not respond in time -- please try again")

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

    # The streams endpoint only carries raw latlng samples, so fetch the
    # activity's summary fields (name/date/distance/etc.) separately.
    details = _authorized_get(athlete_id, f"/activities/{activity_id}").json()

    return {
        "type": "Feature",
        "properties": {
            # Lets the frontend key a route by activity id (e.g. to tell which
            # of several shown routes to remove), regardless of whether the
            # input was a bare id or a full URL.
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
            "start_date_local": a.get("start_date_local"),
        }
        for a in activities
    ]


# Safety backstop against a runaway pagination loop for very active athletes --
# not expected to matter for the 30-day windows the area search uses in
# practice.
AREA_SEARCH_PER_PAGE = 200
AREA_SEARCH_MAX_PAGES = 5


def fetch_activities_in_area(athlete_id, after_epoch, before_epoch, sw_lat, sw_lng, ne_lat, ne_lng):
    """Return summary dicts (same shape as fetch_recent_activities) for every
    activity between after_epoch and before_epoch whose summary_polyline
    passes through the given box, newest first.

    Strava's activity list has no geographic filter, so this fetches every
    activity in the date window and tests each one's summary_polyline
    client-side; activities with no polyline (e.g. manual/indoor entries) are
    excluded.
    """
    matches = []

    for page in range(1, AREA_SEARCH_MAX_PAGES + 1):
        resp = _authorized_get(athlete_id, "/athlete/activities", {
            "after": after_epoch,
            "before": before_epoch,
            "per_page": AREA_SEARCH_PER_PAGE,
            "page": page,
        })

        if resp.status_code == 429:
            raise ValueError("Strava rate limit reached -- please wait a few minutes and try again")
        resp.raise_for_status()

        activities = resp.json()
        if not activities:
            break

        for a in activities:
            encoded = (a.get("map") or {}).get("summary_polyline")
            if not encoded:
                continue
            points = _decode_polyline(encoded)
            if not _polyline_intersects_bounds(points, sw_lat, sw_lng, ne_lat, ne_lng):
                continue

            matches.append({
                "id": a["id"],
                "name": a["name"],
                "type": a.get("sport_type") or a.get("type"),
                "distance_km": round(a.get("distance", 0) / 1000, 1),
                "start_date_local": a.get("start_date_local"),
            })

        if len(activities) < AREA_SEARCH_PER_PAGE:
            break

    matches.sort(key=lambda m: m["start_date_local"] or "", reverse=True)
    return matches
