import os
import secrets
from datetime import datetime, timezone

import requests
from flask import Flask, Response, abort, jsonify, redirect, request, send_file, send_from_directory, session
from requests.auth import HTTPBasicAuth

import strava_client
from lantmateriet_tiles import get_tile_url

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TILE_CACHE_DIR = os.path.join(BASE_DIR, ".tile_cache", "proxy")
SECRET_KEY_PATH = os.path.join(BASE_DIR, ".flask_secret_key")

app = Flask(__name__, static_folder="static", static_url_path="")


def _get_or_create_secret_key():
    if os.path.exists(SECRET_KEY_PATH):
        with open(SECRET_KEY_PATH, "r") as f:
            return f.read().strip()

    key = secrets.token_hex(32)
    with open(SECRET_KEY_PATH, "w") as f:
        f.write(key)
    return key


# Signs the session cookie that ties a browser to its own Strava athlete ID --
# each visitor connects (and can only fetch) their own activities.
app.secret_key = _get_or_create_secret_key()

username = os.environ["LANTMATERIET_USERNAME"]
password = os.environ["LANTMATERIET_PASSWORD"]
auth = HTTPBasicAuth(username, password)

tile_url_template = get_tile_url(username, password)
print(f"Resolved tile URL template: {tile_url_template}")


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/tiles/<int:z>/<int:x>/<int:y>.png")
def tile(z, x, y):
    cache_path = os.path.join(TILE_CACHE_DIR, str(z), str(x), f"{y}.png")
    if os.path.exists(cache_path):
        return send_file(cache_path, mimetype="image/png", max_age=86400)

    upstream_url = tile_url_template.format(z=z, x=x, y=y)
    resp = requests.get(upstream_url, auth=auth)
    if resp.status_code != 200:
        abort(502)

    os.makedirs(os.path.dirname(cache_path), exist_ok=True)
    with open(cache_path, "wb") as f:
        f.write(resp.content)

    return Response(resp.content, mimetype="image/png", headers={"Cache-Control": "max-age=86400"})


@app.route("/strava/connect")
def strava_connect():
    state = secrets.token_urlsafe(16)
    session["strava_oauth_state"] = state

    redirect_uri = request.url_root.rstrip("/") + "/strava/callback"
    params = {
        "client_id": strava_client.CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "approval_prompt": "auto",
        "scope": "activity:read_all",
        "state": state,
    }
    query = "&".join(f"{k}={requests.utils.quote(str(v))}" for k, v in params.items())
    return redirect(f"{strava_client.AUTHORIZE_URL}?{query}")


@app.route("/strava/callback")
def strava_callback():
    error = request.args.get("error")
    if error:
        return f"Strava authorization failed: {error}", 400

    expected_state = session.pop("strava_oauth_state", None)
    if not expected_state or request.args.get("state") != expected_state:
        return "Strava authorization failed: invalid state", 400

    code = request.args.get("code")
    if not code:
        return "Strava authorization failed: no code returned", 400

    athlete_id = strava_client.exchange_code_for_tokens(code)
    session["strava_athlete_id"] = athlete_id
    return redirect("/")


@app.route("/strava/status")
def strava_status():
    return jsonify({"connected": strava_client.is_connected(session.get("strava_athlete_id"))})


@app.route("/strava/activity")
def strava_activity():
    athlete_id = session.get("strava_athlete_id")
    if not strava_client.is_connected(athlete_id):
        return jsonify({"error": "Connect to Strava first"}), 400

    user_input = request.args.get("input", "")
    try:
        activity_id = strava_client.parse_activity_id(user_input)
        geojson = strava_client.fetch_activity_route(athlete_id, activity_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    return jsonify(geojson)


@app.route("/strava/activities")
def strava_activities():
    athlete_id = session.get("strava_athlete_id")
    if not strava_client.is_connected(athlete_id):
        return jsonify({"error": "Connect to Strava first"}), 400

    try:
        activities = strava_client.fetch_recent_activities(athlete_id, count=10)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    return jsonify({"activities": activities})


@app.route("/strava/activities_in_area")
def strava_activities_in_area():
    athlete_id = session.get("strava_athlete_id")
    if not strava_client.is_connected(athlete_id):
        return jsonify({"error": "Connect to Strava first"}), 400

    try:
        # UTC-based window [date, date+1 month) -- no per-activity timezone
        # correction, consistent with Strava's own before/after params which
        # filter against each activity's UTC start_date.
        selected_date = datetime.strptime(request.args["date"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        after_epoch = int(selected_date.timestamp())
        before_epoch = int(strava_client.add_months(selected_date, 1).timestamp())

        sw_lat = float(request.args["sw_lat"])
        sw_lng = float(request.args["sw_lng"])
        ne_lat = float(request.args["ne_lat"])
        ne_lng = float(request.args["ne_lng"])
    except (KeyError, ValueError):
        return jsonify({"error": "Missing or invalid date/bounds parameters"}), 400

    try:
        activities = strava_client.fetch_activities_in_area(
            athlete_id, after_epoch, before_epoch, sw_lat, sw_lng, ne_lat, ne_lng
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    return jsonify({"activities": activities})


if __name__ == "__main__":
    # host="::" so the port is reachable via sandbox port publishing over both
    # IPv4 and IPv6 (Linux dual-stack sockets accept IPv4 traffic on a "::"
    # listener too) -- host clients resolving "localhost" to ::1 first (Happy
    # Eyeballs) would otherwise get a connection reset with an IPv4-only bind.
    # debug=False since this may be exposed outside the sandbox and Werkzeug's
    # debugger allows arbitrary code execution.
    app.run(host="::", port=5000, debug=False)
