import json
import os
import re

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN_PATH = os.path.join(BASE_DIR, ".strava_tokens.json")

TOKEN_URL = "https://www.strava.com/oauth/token"
AUTHORIZE_URL = "https://www.strava.com/oauth/authorize"
API_BASE = "https://www.strava.com/api/v3"

CLIENT_ID = os.environ.get("STRAVA_CLIENT_ID")
CLIENT_SECRET = os.environ.get("STRAVA_CLIENT_SECRET")

ACTIVITY_ID_RE = re.compile(r"(\d+)/?$")


def _load_tokens():
    with open(TOKEN_PATH, "r") as f:
        return json.load(f)


def _save_tokens(tokens):
    with open(TOKEN_PATH, "w") as f:
        json.dump(tokens, f)


def bootstrap_tokens_if_missing():
    if os.path.exists(TOKEN_PATH):
        return

    access_token = os.environ.get("STRAVA_ACCESS_TOKEN")
    refresh_token = os.environ.get("STRAVA_REFRESH_TOKEN")
    if not access_token or not refresh_token:
        return

    _save_tokens({
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": 0,
    })


def is_connected():
    return os.path.exists(TOKEN_PATH)


def exchange_code_for_tokens(code):
    resp = requests.post(TOKEN_URL, data={
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "code": code,
        "grant_type": "authorization_code",
    })
    resp.raise_for_status()
    data = resp.json()
    _save_tokens({
        "access_token": data["access_token"],
        "refresh_token": data["refresh_token"],
        "expires_at": data["expires_at"],
    })


def get_valid_access_token():
    if not is_connected():
        raise ValueError("Strava is not connected yet")
    return _load_tokens()["access_token"]


def refresh_access_token():
    tokens = _load_tokens()
    resp = requests.post(TOKEN_URL, data={
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "grant_type": "refresh_token",
        "refresh_token": tokens["refresh_token"],
    })
    resp.raise_for_status()
    data = resp.json()
    _save_tokens({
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


def fetch_activity_route(activity_id):
    access_token = get_valid_access_token()
    resp = _get_streams(activity_id, access_token)

    if resp.status_code == 401:
        # Access token expired -- refresh once and retry, rather than
        # pre-emptively refreshing on every call (Strava rotates the refresh
        # token on each use, so it's best kept to a minimum).
        access_token = refresh_access_token()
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
