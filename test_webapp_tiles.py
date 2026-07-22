"""Covers zoom behavior past Lantmäteriet's max native zoom (15) for the topowebb layer."""

import re

import pytest

BASE_URL = "http://localhost:5000"

# Known failing tile, reported directly against the proxy.
FAILING_TILE_PATH = "/tiles/16/35081/17931.png"

MAX_NATIVE_ZOOM = 15


def test_deep_zoom_still_zooms_but_requests_no_tiles_past_native_max(page):
    tile_requests = []

    def on_request(request):
        match = re.search(r"/tiles/(\d+)/(\d+)/(\d+)\.png", request.url)
        if match:
            tile_requests.append(int(match.group(1)))

    page.on("request", on_request)

    with page.expect_response(re.compile(r"/route\.geojson$")):
        page.goto(f"{BASE_URL}/")

    # map.js calls fitBounds() once the GPX overlay loads, which changes the
    # zoom level asynchronously; let that settle first so it doesn't clobber
    # the setZoom() below.
    page.wait_for_timeout(1000)

    # Zoom in well past MAX_NATIVE_ZOOM. `map` is the top-level const from
    # map.js, reachable here since it's a classic (non-module) script sharing
    # the page's global lexical scope.
    page.evaluate("map.setZoom(18)")
    page.wait_for_timeout(3000)

    assert page.evaluate("map.getZoom()") == 18, "the map should still zoom in past the native max"

    over_max = [z for z in tile_requests if z > MAX_NATIVE_ZOOM]
    assert not over_max, (
        f"expected no tile requests past zoom {MAX_NATIVE_ZOOM}, but saw requests for zooms: {over_max}"
    )


def test_reported_failing_tile_directly(page):
    response = page.request.get(f"{BASE_URL}{FAILING_TILE_PATH}")
    assert response.status == 502, (
        f"expected {FAILING_TILE_PATH} to reproduce the reported 502, got {response.status}"
    )
