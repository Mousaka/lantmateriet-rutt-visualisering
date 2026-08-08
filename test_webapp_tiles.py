"""Covers zoom behavior past Lantmäteriet's max native zoom (15) for the topowebb layer."""

import os
import re

import pytest

BASE_URL = os.environ.get("TEST_BASE_URL", "http://localhost:5001")

# The gate tests below need a server started WITH Strava configured, which is
# the opposite of every other test in this file (see the module docstring in
# README.md's Tests section). Opt-in via env var rather than autodetecting,
# so a plain `pytest` run against the normal (Strava-unconfigured) test server
# skips them instead of failing confusingly.
GATED_TESTS_ENABLED = os.environ.get("RUN_GATED_TILE_TESTS") == "1"
requires_gated_server = pytest.mark.skipif(
    not GATED_TESTS_ENABLED,
    reason="set RUN_GATED_TILE_TESTS=1 and start the test server with STRAVA_CLIENT_ID/SECRET set",
)

# z16 is past the topowebb-ccby layer's max native zoom (15).
OUT_OF_RANGE_TILE_PATH = "/tiles/16/35081/17931.png"

MAX_NATIVE_ZOOM = 15


def test_deep_zoom_still_zooms_but_requests_no_tiles_past_native_max(page):
    tile_requests = []

    def on_request(request):
        match = re.search(r"/tiles/(\d+)/(\d+)/(\d+)\.png", request.url)
        if match:
            tile_requests.append(int(match.group(1)))

    page.on("request", on_request)

    page.goto(f"{BASE_URL}/")
    page.wait_for_timeout(500)  # let the initial tile requests settle

    # Zoom well past MAX_NATIVE_ZOOM. `map` is reachable here since map.js is
    # a classic (non-module) script sharing the page's global scope.
    page.evaluate("map.setZoom(18)")
    page.wait_for_timeout(3000)

    assert page.evaluate("map.getZoom()") == 18, "the map should still zoom in past the native max"

    over_max = [z for z in tile_requests if z > MAX_NATIVE_ZOOM]
    assert not over_max, (
        f"expected no tile requests past zoom {MAX_NATIVE_ZOOM}, but saw requests for zooms: {over_max}"
    )


def test_wheel_zoom_is_smooth_and_hard_clamps_at_the_max_zoom(page):
    page.goto(f"{BASE_URL}/")
    page.wait_for_timeout(300)  # let the initial view settle

    page.mouse.move(640, 400)

    # A burst of zoom-in wheel ticks should move the zoom smoothly through
    # fractional levels rather than snapping straight to the next integer.
    zoom_trace = []
    for _ in range(8):
        page.mouse.wheel(0, -120)
        zoom_trace.append(page.evaluate("map.getZoom()"))
        page.wait_for_timeout(16)

    fractional_steps = [z for z in zoom_trace if abs(z - round(z)) > 0.01]
    assert fractional_steps, f"expected fractional zoom levels during a wheel burst, got {zoom_trace}"
    assert zoom_trace == sorted(zoom_trace), f"zoom should increase monotonically while zooming in, got {zoom_trace}"

    # A big zoom-in burst should clamp exactly at the configured max zoom (18),
    # never past it.
    for _ in range(40):
        page.mouse.wheel(0, -200)
    page.wait_for_timeout(800)
    assert page.evaluate("map.getZoom()") == 18, "the zoom should clamp at the hard max"


def test_fast_wheel_zoom_accelerates_relative_to_slow_wheel_zoom(page):
    page.goto(f"{BASE_URL}/")
    page.wait_for_timeout(300)

    def zoom_change(n_ticks, delay_ms):
        # Start low with plenty of headroom below the max zoom (18) so a fast
        # burst has room to show its full acceleration instead of clipping.
        page.evaluate("map.setZoom(2, {animate: false})")
        page.wait_for_timeout(300)
        start = page.evaluate("map.getZoom()")
        page.mouse.move(640, 400)
        for _ in range(n_ticks):
            page.mouse.wheel(0, -120)
            if delay_ms:
                page.wait_for_timeout(delay_ms)
        page.wait_for_timeout(600)
        return page.evaluate("map.getZoom()") - start

    # A deliberate, evenly-paced scroll (one notch per second) should stay at
    # the steady base rate; a rapid-fire burst of the same number of notches
    # should accelerate well past it.
    slow = zoom_change(n_ticks=5, delay_ms=1000)
    fast = zoom_change(n_ticks=5, delay_ms=0)

    assert fast > slow * 1.3, (
        f"expected a fast wheel burst to zoom noticeably more than a slow one for the same "
        f"number of ticks, got slow={slow:.3f} fast={fast:.3f}"
    )


def test_tiles_stay_visible_while_zooming_instead_of_flashing_grey(page):
    page.goto(f"{BASE_URL}/")
    page.wait_for_timeout(300)

    page.evaluate("map.setZoom(10, {animate: false})")
    page.wait_for_timeout(500)
    page.mouse.move(640, 400)

    # Sample, each frame, what fraction of attached tiles are loaded.
    # Already-displayed tiles must never be pulled out from under the user
    # mid-zoom -- only genuinely new tiles (a new integer zoom level crossed)
    # should unload, and only briefly while in flight.
    worst_ratio = 1.0
    for _ in range(30):
        page.mouse.wheel(0, -120)
        info = page.evaluate(
            """
            () => {
              const tiles = Array.from(document.querySelectorAll('.leaflet-tile'));
              const loaded = tiles.filter(t => t.classList.contains('leaflet-tile-loaded')).length;
              return {total: tiles.length, loaded: loaded};
            }
            """
        )
        if info["total"]:
            worst_ratio = min(worst_ratio, info["loaded"] / info["total"])
        page.wait_for_timeout(30)

    assert worst_ratio > 0.5, (
        f"expected most tiles to stay visible throughout a zoom burst, but the loaded ratio "
        f"dropped to {worst_ratio:.2f} at some point -- tiles are being dropped/reloaded on "
        f"every frame instead of only when a new zoom level is actually crossed"
    )


def test_route_line_is_reprojected_every_frame_instead_of_css_stretched(page):
    # No route is on the map by default, so drive one on via the "paste a
    # URL" flow -- the reprojection behavior under test applies to any vector
    # layer, not something GPX-specific.
    sample_route = {
        "type": "Feature",
        "properties": {},
        "geometry": {
            "type": "LineString",
            "coordinates": [[12.5, 63.0], [12.52, 63.01], [12.55, 63.02], [12.58, 63.03]],
        },
    }
    page.route(
        re.compile(r"/strava/status$"),
        lambda route: route.fulfill(json={"connected": True, "available": True, "tiles_gated": True}),
    )
    page.route(re.compile(r"/strava/activities$"), lambda route: route.fulfill(json={"activities": []}))
    page.route(re.compile(r"/strava/activity\?"), lambda route: route.fulfill(json=sample_route))
    page.on("dialog", lambda dialog: dialog.accept("12345"))

    page.goto(f"{BASE_URL}/")
    page.wait_for_timeout(300)

    page.click(".strava-button")
    page.wait_for_timeout(200)
    page.click(".strava-paste-link")
    page.wait_for_timeout(500)

    page.evaluate("map.setZoom(map.getZoom(), {animate: false})")
    page.wait_for_timeout(500)
    page.mouse.move(640, 400)

    # Left to Leaflet's default zoom preview, the route's <svg> gets a CSS
    # scale() transform while zooming, stretching the stroke into a fat, blurry
    # line. Our smooth-zoom handler re-projects the geometry every frame
    # instead, keeping the transform pinned at scale 1 throughout.
    scales = []
    for _ in range(15):
        page.mouse.wheel(0, -120)
        transform = page.evaluate(
            "document.querySelector('.leaflet-overlay-pane svg')?.style.transform"
        )
        if transform:
            match = re.search(r"scale\(([\d.]+)\)", transform)
            if match:
                scales.append(float(match.group(1)))
        page.wait_for_timeout(30)

    assert scales, "expected to find the route overlay's <svg> transform during the zoom burst"
    non_identity = [s for s in scales if abs(s - 1) > 0.01]
    assert not non_identity, (
        f"expected the route overlay's svg transform to stay at scale 1 (redrawn every frame at "
        f"the true zoom) instead of being CSS-stretched, but saw scales: {scales}"
    )


def test_tiles_dont_flash_grey_when_a_zoom_gesture_comes_to_rest(page):
    page.goto(f"{BASE_URL}/")
    page.wait_for_timeout(300)

    page.evaluate("map.setZoom(10, {animate: false})")
    page.wait_for_timeout(500)
    page.mouse.move(640, 400)

    # Drive a short zoom burst, then sample densely across the settle window
    # (past the handler's 200ms end-of-gesture debounce). A full view reset at
    # settle time would tear down and rebuild every tile from scratch -- a
    # grey flash -- even though nothing needed reloading.
    for _ in range(10):
        page.mouse.wheel(0, -120)
        page.wait_for_timeout(30)

    samples = []
    for _ in range(20):
        info = page.evaluate(
            """
            () => {
              const tiles = Array.from(document.querySelectorAll('.leaflet-tile'));
              const loaded = tiles.filter(t => t.classList.contains('leaflet-tile-loaded')).length;
              return {total: tiles.length, loaded: loaded};
            }
            """
        )
        samples.append(info)
        page.wait_for_timeout(20)

    baseline = max(s["total"] for s in samples)
    worst_total = min(s["total"] for s in samples)
    worst_ratio = min((s["loaded"] / s["total"] if s["total"] else 1) for s in samples)

    assert worst_total > baseline * 0.5, (
        f"expected the attached tile count to stay roughly stable through the settle window, "
        f"but it dropped from a baseline of {baseline} to {worst_total} -- tiles are being torn "
        f"down and rebuilt from scratch right as the gesture comes to rest"
    )
    assert worst_ratio > 0.5, (
        f"expected most tiles to stay visible through the settle window, but the loaded ratio "
        f"dropped to {worst_ratio:.2f}"
    )


def test_out_of_range_tile_returns_no_content_not_a_gateway_error(page):
    # z16 is past the topowebb-ccby layer's max native zoom (15). The frontend's
    # maxNativeZoom clamp means this never happens in normal use; a direct hit
    # should still say "no such tile" rather than claiming the proxy is broken.
    response = page.request.get(f"{BASE_URL}{OUT_OF_RANGE_TILE_PATH}")
    assert response.status == 204, (
        f"expected 204 for an out-of-range tile, got {response.status}"
    )


def test_in_range_tile_is_served(page):
    response = page.request.get(f"{BASE_URL}/tiles/8/137/70.png")
    assert response.status == 200
    assert response.headers["content-type"] == "image/png"


@pytest.mark.gated
@requires_gated_server
def test_tiles_are_refused_without_a_strava_session(page):
    response = page.request.get(f"{BASE_URL}/tiles/8/137/70.png")
    assert response.status == 403


@pytest.mark.gated
@requires_gated_server
def test_landing_page_explains_the_gate_instead_of_showing_a_broken_map(page):
    page.goto(f"{BASE_URL}/")
    page.wait_for_timeout(500)
    assert page.locator(".tile-gate-overlay").is_visible()
    assert page.locator(".leaflet-tile").count() == 0  # layer not added at all
