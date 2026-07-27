# Plan: Return a correct status for out-of-range tiles instead of 502

**Source:** code_review.md — "Confirmed open bug"

## Problem

`webapp.py:55-56` collapses every non-200 upstream response into `abort(502)`:

```python
resp = requests.get(upstream_url, auth=auth)
if resp.status_code != 200:
    abort(502)
```

Lantmäteriet's `topowebb-ccby` layer has no tiles past z15, so `/tiles/16/35081/17931.png` returns
non-200 upstream and the proxy reports 502. `test_webapp_tiles.py:230-234` currently *asserts* the
502 — it pins the bug rather than a fix.

502 means "I am a broken gateway." The truthful statement is "that tile does not exist upstream."
The distinction matters for debugging: right now a genuine credential failure (401 from
Lantmäteriet), a real upstream outage, and an ordinary out-of-range tile are indistinguishable in
both the response and the (nonexistent) logs.

## Why it matters

Low user impact by design — `static/map.js:83` sets `maxNativeZoom: 15`, so Leaflet upscales z15
tiles instead of requesting z16+, and normal use never hits this. It matters because:

- The proxy lies about *why* a request failed, which will cost debugging time later.
- The test suite currently encodes the bug as expected behavior, so any future fix looks like a
  regression.
- If `maxNativeZoom` is ever changed, or another client (a script, `render_gpx.py`, a second
  frontend) talks to the proxy without that clamp, the misleading status is what they get.

## Approach

Distinguish the three upstream cases rather than flattening them.

```python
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

    try:
        resp = requests.get(upstream_url, auth=auth, timeout=TILE_TIMEOUT)
    except requests.exceptions.RequestException:
        abort(504)                      # from 3_add_http_timeouts

    if resp.status_code == 404:
        return Response(status=204)     # upstream says this tile doesn't exist
    if resp.status_code in (401, 403):
        # Credential problem, not a tile problem -- must not be cached or
        # mistaken for a missing tile.
        abort(500)
    if resp.status_code != 200:
        abort(502)                      # genuinely a bad upstream response
    ...
```

Add near the other module constants:

```python
# Mirrors static/map.js's maxNativeZoom -- the topowebb-ccby layer's deepest
# level. Kept in sync by hand; the frontend clamp is what prevents these
# requests in normal use, this is the direct-hit backstop.
MIN_TILE_ZOOM = 0
MAX_NATIVE_ZOOM = 15
```

**Why 204 over 404** (recommended default): Leaflet's `TileLayer` fires `tileerror` for any error
status and leaves the tile slot showing the upscaled parent — visually correct either way. But 204
"No Content" is a *success* status, so it does not show up as a red error line in the browser
console or in server error logs, which matches reality: an out-of-range tile request is expected
client behavior, not an error worth alerting on. 404 would be defensible and more literal; it just
generates console noise for a non-problem. Either way the important part is that it is no longer 502.

Then **fix the test** — it must assert the fix, not the bug:

```python
def test_out_of_range_tile_returns_no_content_not_a_gateway_error(page):
    # z16 is past the topowebb-ccby layer's max native zoom (15). The frontend's
    # maxNativeZoom clamp means this never happens in normal use; a direct hit
    # should still say "no such tile" rather than claiming the proxy is broken.
    response = page.request.get(f"{BASE_URL}{OUT_OF_RANGE_TILE_PATH}")
    assert response.status == 204, (
        f"expected 204 for an out-of-range tile, got {response.status}"
    )
```

Rename the constant `FAILING_TILE_PATH` → `OUT_OF_RANGE_TILE_PATH` and update its comment, since it
no longer describes a failure. Also add an in-range positive case so the two paths are covered
together:

```python
def test_in_range_tile_is_served(page):
    response = page.request.get(f"{BASE_URL}/tiles/8/137/70.png")
    assert response.status == 200
    assert response.headers["content-type"] == "image/png"
```

Note for whoever runs this: `8_gate_tile_proxy_access` lands *after* this plan and will put `/tiles`
behind a Strava session. Its rule is that the test server runs with `STRAVA_CLIENT_ID`/`SECRET` unset
so the gate falls open — write these two tests plainly now, and they keep working under that rule.

## Files touched

- `webapp.py` (`tile` route, new zoom constants)
- `test_webapp_tiles.py` (rename constant, invert the assertion, add positive case)

## Verification

```bash
# server running
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:5000/tiles/16/35081/17931.png   # 204
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:5000/tiles/8/137/70.png         # 200
python3 -m pytest test_webapp_tiles.py -q --browser chromium
```

Also confirm the z16 case no longer hits the network at all (it should short-circuit before
`requests.get`) — watch the server's stdout, or temporarily add a print.

## Clarifications resolved

**Q: For a tile that does not exist upstream, should the proxy return 204 (No Content) or 404?**
→ **204**, taken as the recommended default rather than escalated, since it is a small call with no
user-visible difference: Leaflet leaves the upscaled parent tile in place either way. 204 is a
success status, so an expected out-of-range request produces no console error and no server error-log
line. Switching to 404 later is a one-line change in `webapp.py` plus the assertion in the test.

The part that mattered — that it is no longer **502**, which claims the proxy is broken — holds under
either choice.
