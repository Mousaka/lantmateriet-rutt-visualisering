import json
import os

import gpxpy
import requests
from flask import Flask, Response, abort, jsonify, redirect, request, send_file, send_from_directory
from requests.auth import HTTPBasicAuth

import strava_client
from lantmateriet_tiles import get_tile_url

GPX_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Helags__Lunndörren.gpx")
TILE_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".tile_cache", "proxy")

app = Flask(__name__, static_folder="static", static_url_path="")

username = os.environ["LANTMATERIET_USERNAME"]
password = os.environ["LANTMATERIET_PASSWORD"]
auth = HTTPBasicAuth(username, password)

tile_url_template = get_tile_url(username, password)
print(f"Resolved tile URL template: {tile_url_template}")

strava_client.bootstrap_tokens_if_missing()


def _route_geojson():
    with open(GPX_PATH, "r") as gpx_file:
        gpx = gpxpy.parse(gpx_file)

    coords = []
    for track in gpx.tracks:
        for segment in track.segments:
            for point in segment.points:
                coords.append([point.longitude, point.latitude])

    return {
        "type": "Feature",
        "properties": {},
        "geometry": {"type": "LineString", "coordinates": coords},
    }


route_geojson = _route_geojson()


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


@app.route("/route.geojson")
def route():
    return Response(json.dumps(route_geojson), mimetype="application/json")


@app.route("/strava/connect")
def strava_connect():
    redirect_uri = request.url_root.rstrip("/") + "/strava/callback"
    params = {
        "client_id": strava_client.CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "approval_prompt": "auto",
        "scope": "activity:read_all",
    }
    query = "&".join(f"{k}={requests.utils.quote(str(v))}" for k, v in params.items())
    return redirect(f"{strava_client.AUTHORIZE_URL}?{query}")


@app.route("/strava/callback")
def strava_callback():
    error = request.args.get("error")
    if error:
        return f"Strava authorization failed: {error}", 400

    code = request.args.get("code")
    if not code:
        return "Strava authorization failed: no code returned", 400

    strava_client.exchange_code_for_tokens(code)
    return redirect("/")


@app.route("/strava/status")
def strava_status():
    return jsonify({"connected": strava_client.is_connected()})


@app.route("/strava/activity")
def strava_activity():
    user_input = request.args.get("input", "")
    try:
        activity_id = strava_client.parse_activity_id(user_input)
        geojson = strava_client.fetch_activity_route(activity_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    return jsonify(geojson)


if __name__ == "__main__":
    # host="::" so the port is reachable via sandbox port publishing over both
    # IPv4 and IPv6 (Linux dual-stack sockets accept IPv4 traffic on a "::"
    # listener too) -- host clients resolving "localhost" to ::1 first (Happy
    # Eyeballs) would otherwise get a connection reset with an IPv4-only bind.
    # debug=False since this may be exposed outside the sandbox and Werkzeug's
    # debugger allows arbitrary code execution.
    app.run(host="::", port=5000, debug=False)
