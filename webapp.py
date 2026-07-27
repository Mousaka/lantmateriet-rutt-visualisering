import os
import secrets
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests
from flask import Flask, Response, abort, jsonify, redirect, request, send_file, send_from_directory, session
from requests.auth import HTTPBasicAuth

import strava_client
from lantmateriet_tiles import get_tile_url
from secure_files import open_private

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TILE_CACHE_DIR = os.path.join(BASE_DIR, ".tile_cache", "proxy")
SECRET_KEY_PATH = os.path.join(BASE_DIR, ".flask_secret_key")

# (connect, read). Tiles are small; a slow one is better dropped than
# queued, since the browser will re-request on the next pan.
TILE_TIMEOUT = (3.05, 10)

# Mirrors static/map.js's maxNativeZoom -- the topowebb-ccby layer's deepest
# level. Kept in sync by hand; the frontend clamp is what prevents these
# requests in normal use, this is the direct-hit backstop.
MIN_TILE_ZOOM = 0
MAX_NATIVE_ZOOM = 15

app = Flask(__name__, static_folder="static", static_url_path="")


def _get_or_create_secret_key():
    if os.path.exists(SECRET_KEY_PATH):
        os.chmod(SECRET_KEY_PATH, 0o600)  # repair installs created before this was enforced
        with open(SECRET_KEY_PATH, "r") as f:
            return f.read().strip()

    key = secrets.token_hex(32)
    with open_private(SECRET_KEY_PATH) as f:
        f.write(key)
    os.chmod(SECRET_KEY_PATH, 0o600)
    return key


# Signs the session cookie tying a browser to its own Strava athlete ID, so
# each visitor can only fetch their own activities.
app.secret_key = _get_or_create_secret_key()


def _require_env(*names):
    """Read required env vars, reporting every missing one at once.

    os.environ[...] raises on the first one, so a fresh setup with neither
    variable set takes two restarts to discover both. Empty string counts as
    missing too (a common outcome of `export FOO=$UNSET_VAR`, and of the
    sandbox placeholder mechanism misfiring), hence os.environ.get(n) rather
    than the `in` check.
    """
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        raise RuntimeError(
            "Missing required environment variable(s): " + ", ".join(missing)
            + ". See the Setup section of README.md."
        )
    return [os.environ[n] for n in names]


username, password = _require_env("LANTMATERIET_USERNAME", "LANTMATERIET_PASSWORD")
strava_client.check_config()
auth = HTTPBasicAuth(username, password)

# Pinned rather than derived from request.url_root (i.e. the client-supplied
# Host header) so the OAuth redirect target cannot vary per request, and so
# it stays correct behind a reverse proxy.
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://localhost:5000").rstrip("/")
_parsed_public_base_url = urlsplit(PUBLIC_BASE_URL)
if _parsed_public_base_url.scheme not in ("http", "https") or not _parsed_public_base_url.netloc:
    raise RuntimeError(f"PUBLIC_BASE_URL must be an absolute http(s) URL, got {PUBLIC_BASE_URL!r}")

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

    # Lantmäteriet's topowebb-ccby layer has no tiles past z15. Reject those
    # here rather than round-tripping upstream to be told the same thing --
    # cheaper, and it keeps "no such tile" distinguishable from "upstream is
    # broken" below.
    if not (MIN_TILE_ZOOM <= z <= MAX_NATIVE_ZOOM):
        return Response(status=204)

    upstream_url = tile_url_template.format(z=z, x=x, y=y)
    try:
        resp = requests.get(upstream_url, auth=auth, timeout=TILE_TIMEOUT)
    except requests.exceptions.RequestException:
        abort(504)

    if resp.status_code == 404:
        return Response(status=204)  # upstream says this tile doesn't exist
    if resp.status_code in (401, 403):
        # Credential problem, not a tile problem -- must not be cached or
        # mistaken for a missing tile.
        abort(500)
    if resp.status_code != 200:
        abort(502)  # genuinely a bad upstream response

    os.makedirs(os.path.dirname(cache_path), exist_ok=True)
    with open(cache_path, "wb") as f:
        f.write(resp.content)

    return Response(resp.content, mimetype="image/png", headers={"Cache-Control": "max-age=86400"})


@app.route("/strava/connect")
def strava_connect():
    if not strava_client.ENABLED:
        return "Strava is not configured on this server", 503

    state = secrets.token_urlsafe(16)
    session["strava_oauth_state"] = state

    redirect_uri = f"{PUBLIC_BASE_URL}/strava/callback"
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
    if not strava_client.ENABLED:
        return jsonify({"connected": False, "available": False})
    return jsonify({
        "connected": strava_client.is_connected(session.get("strava_athlete_id")),
        "available": True,
    })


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
        # UTC window [date, date+1 month) -- matches Strava's own before/after
        # params, which filter against each activity's UTC start_date.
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
    # host="::" so a "localhost"-resolving client trying ::1 first (Happy
    # Eyeballs) doesn't get connection-reset -- Linux dual-stack sockets accept
    # IPv4 on a "::" listener too. debug=False since this may be exposed
    # outside the sandbox, and Werkzeug's debugger allows arbitrary code exec.
    app.run(host="::", port=5000, debug=False)
