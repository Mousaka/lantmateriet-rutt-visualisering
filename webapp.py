import os
import secrets
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import requests
from dotenv import load_dotenv
from flask import Flask, Response, abort, g, jsonify, redirect, request, send_file, send_from_directory, session
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from requests.auth import HTTPBasicAuth

import strava_client
from lantmateriet_tiles import get_tile_url
from secure_files import open_private

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Local-only overrides (e.g. PUBLIC_BASE_URL for a dev.<domain> hostname
# trick, see README) from a gitignored file that lives in the repo itself --
# unlike a shell-exported env var, it survives a sandbox being torn down and
# recreated. load_dotenv() doesn't override already-set env vars, and is a
# no-op when the file is absent, as it always will be in production.
load_dotenv(os.path.join(BASE_DIR, ".localenv"))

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

# Pinned rather than derived from request.url_root (i.e. the client-supplied
# Host header) so the OAuth redirect target cannot vary per request, and so
# it stays correct behind a reverse proxy.
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://localhost:8080").rstrip("/")
_parsed_public_base_url = urlsplit(PUBLIC_BASE_URL)
if _parsed_public_base_url.scheme not in ("http", "https") or not _parsed_public_base_url.netloc:
    raise RuntimeError(f"PUBLIC_BASE_URL must be an absolute http(s) URL, got {PUBLIC_BASE_URL!r}")

# The session cookie is now the sole tile credential (see require_tile_access
# below), so it needs hardening even though it was previously just a login
# convenience.
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,   # JS can't read it; limits XSS damage
    SESSION_COOKIE_SAMESITE="Lax",  # Lax, not Strict: /strava/callback is a cross-site
                                     # top-level GET and needs the cookie to survive it,
                                     # or the OAuth state check below breaks
    # Derived from PUBLIC_BASE_URL rather than hardcoded: True would stop the
    # browser sending the cookie at all over plain http (breaking local/sbx
    # testing), while a deployment with an https PUBLIC_BASE_URL should get
    # the Secure flag automatically.
    SESSION_COOKIE_SECURE=(_parsed_public_base_url.scheme == "https"),
)
app.permanent_session_lifetime = timedelta(days=30)

# Default memory:// storage is per-process, which is correct as long as this
# runs as the single process started below; it would silently divide the
# limit if that ever became multiple worker processes.
#
# get_remote_address reads request.remote_addr, which is correct for this
# deployment (nothing in front of it). Do NOT add ProxyFix: with no actual
# proxy in front, trusting X-Forwarded-For would let a client spoof its own
# rate-limit identity, which is worse than not rate-limiting by IP at all.
limiter = Limiter(get_remote_address, app=app, default_limits=[], storage_uri="memory://")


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

tile_url_template = get_tile_url(username, password)
print(f"Resolved tile URL template: {tile_url_template}")

if strava_client.ENABLED:
    print("Tile gate: active -- /tiles requires a connected Strava session")
else:
    print("Tile gate: OPEN -- Strava is not configured, so tiles are served to everyone")


@app.before_request
def require_tile_access():
    if not request.path.startswith("/tiles/"):
        return None
    if not strava_client.ENABLED:
        # Strava isn't configured, so no visitor could ever satisfy this gate.
        # Falling open beats serving nobody a map; the startup banner says so.
        return None
    if strava_client.is_connected(session.get("strava_athlete_id")):
        return None
    # 403, never a redirect: Leaflet would render an HTML login page as a
    # broken image and log a baffling console error.
    abort(403)


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/healthz")
def healthz():
    # Deliberately just liveness: no upstream (Lantmäteriet/Strava) calls,
    # so a third-party outage can't make the platform think this is down
    # and restart it.
    return "ok"


def _tile_hit_upstream(_response):
    # Counting cache hits and the pre-upstream z>15 rejection against the
    # limit would punish ordinary re-viewing of already-fetched tiles instead
    # of the runaway-script case the limit exists for -- only deduct for a
    # request that actually spent a Lantmäteriet credential.
    return getattr(g, "tile_upstream_fetch", False)


@app.route("/tiles/<int:z>/<int:x>/<int:y>.png")
@limiter.limit("1000/minute", deduct_when=_tile_hit_upstream)  # a fast pan is ~8 tiles; 1000/min leaves ample headroom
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

    g.tile_upstream_fetch = True
    upstream_url = tile_url_template.format(z=z, x=x, y=y)
    try:
        resp = requests.get(upstream_url, auth=auth, timeout=TILE_TIMEOUT)
    except requests.exceptions.RequestException:
        print(
            f"tile fetch error: athlete={session.get('strava_athlete_id')} "
            f"remote={request.remote_addr} z={z} x={x} y={y}",
            file=sys.stderr,
        )
        abort(504)

    # Visibility into who's using the proxy and how -- only for uncached
    # fetches, or this is 90% noise from repeat views of the same tile.
    print(
        f"tile fetch: athlete={session.get('strava_athlete_id')} remote={request.remote_addr} "
        f"z={z} x={x} y={y} upstream_status={resp.status_code}",
        file=sys.stderr,
    )

    if resp.status_code == 404:
        return Response(status=204)  # upstream says this tile doesn't exist
    if resp.status_code in (401, 403):
        # Credential problem, not a tile problem -- must not be cached or
        # mistaken for a missing tile.
        abort(500)
    if resp.status_code != 200:
        abort(502)  # genuinely a bad upstream response

    # Two threads racing on the same uncached tile both write this path; the
    # temp-file-plus-os.replace pattern (see strava_client._write_all_tokens)
    # means a concurrent send_file always sees a whole file, never a torn one.
    os.makedirs(os.path.dirname(cache_path), exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(cache_path), prefix=".tmp.", suffix=".png")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(resp.content)
        os.replace(tmp_path, cache_path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise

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
    session.permanent = True  # survive browser restarts; see permanent_session_lifetime above
    return redirect("/")


@app.route("/strava/status")
def strava_status():
    if not strava_client.ENABLED:
        return jsonify({"connected": False, "available": False, "tiles_gated": False})
    return jsonify({
        "connected": strava_client.is_connected(session.get("strava_athlete_id")),
        "available": True,
        "tiles_gated": True,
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


@app.route("/strava/activity/<int:activity_id>/photos")
def strava_activity_photos(activity_id):
    athlete_id = session.get("strava_athlete_id")
    if not strava_client.is_connected(athlete_id):
        return jsonify({"error": "Connect to Strava first"}), 400

    try:
        photos = strava_client.fetch_activity_photos(athlete_id, activity_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    return jsonify({"photos": photos})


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
    # PORT is honored for hosts like Render that assign the listen port
    # dynamically; everything else (sbx ports, plain local runs) keeps
    # relying on the 5001 default described below.
    port = int(os.environ.get("PORT", 5001))

    # FLASK_DEV=1 for auto-reload while editing. Never in a shared deployment:
    # use_reloader also implies the app runs in a subprocess, and it's easy to
    # slip debug=True in alongside it -- Werkzeug's debugger is remote code
    # execution.
    if os.environ.get("FLASK_DEV") == "1":
        app.run(host="::", port=port, debug=False, use_reloader=True, threaded=True)
    else:
        from waitress import serve

        # Two explicit listeners, not just "[::]:<port>": unlike Werkzeug's
        # host="::", waitress's IPv6 wildcard listener sets IPV6_V6ONLY, so it
        # refuses IPv4 connections instead of accepting them as v4-mapped --
        # verified against this sandbox, where a plain "[::]:5001" listener
        # left ********* connection-refused. The explicit *******:<port> is
        # what sbx ports needs for IPv4 clients.
        #
        # Port 5001, not 5000, is the default: on macOS, ControlCenter's
        # AirPlay Receiver listens on 5000 by default, so binding there either
        # fails outright or silently loses requests to it. 5001 keeps a plain
        # local `python webapp.py` working without touching System Settings.
        #
        # PUBLIC_BASE_URL is independent of this and still defaults to
        # http://localhost:8080 (the host-facing port an `sbx ports` mapping
        # publishes). Running locally, set PUBLIC_BASE_URL=http://localhost:5001
        # so the Strava OAuth redirect_uri matches where the browser actually
        # reaches the app; inside a sandbox, publish 8080 -> 5001 instead
        # (`sbx ports <name> --publish 8080:5001/tcp`) and leave the default.
        #
        # waitress rather than app.run(): the dev server is single-request-at-a-
        # time by default, so one slow upstream tile fetch blocks every visitor.
        # threads=8 comfortably covers the 6-8 tile requests a single pan fires.
        serve(app, listen=f"[::]:{port} 0.0.0.0:{port}", threads=8)
