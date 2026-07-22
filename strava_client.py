import json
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


def _get_streams(activity_id, access_token):
    return requests.get(
        f"{API_BASE}/activities/{activity_id}/streams",
        params={"keys": "latlng", "key_by_type": "true"},
        headers={"Authorization": f"Bearer {access_token}"},
    )


def fetch_activity_route(athlete_id, activity_id):
    access_token = get_valid_access_token(athlete_id)
    resp = _get_streams(activity_id, access_token)

    if resp.status_code == 401:
        # Access token expired -- refresh once and retry, rather than
        # pre-emptively refreshing on every call (Strava rotates the refresh
        # token on each use, so it's best kept to a minimum).
        access_token = refresh_access_token(athlete_id)
        resp = _get_streams(activity_id, access_token)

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
    return {
        "type": "Feature",
        "properties": {},
        "geometry": {"type": "LineString", "coordinates": coords},
    }
