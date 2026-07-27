# Plan: Add timeouts to every outbound HTTP call

**Source:** code_review.md — Security finding #5

## Problem

Not one `requests` call in the codebase passes `timeout=`. `requests` has **no default timeout**, so
any of these can block forever if the upstream accepts the connection and then stalls:

| Site | Call |
|---|---|
| `webapp.py:54` | `requests.get(upstream_url, auth=auth)` — tile fetch |
| `lantmateriet_tiles.py:11` | `requests.get(caps_url, auth=...)` — WMTS GetCapabilities, at startup |
| `strava_client.py:143` | `requests.post(TOKEN_URL, ...)` — code exchange |
| `strava_client.py:173` | `requests.post(TOKEN_URL, ...)` — refresh |
| `strava_client.py:204` | `requests.get(...)` — API call |
| `strava_client.py:212` | `requests.get(...)` — API retry after refresh |
| `render_gpx.py:22-25` | `_authed_get` wrapper (also reaches `contextily`'s fetches) |

## Why it matters

Combined with finding #4 (single-threaded dev server), one hung upstream fetch wedges the entire
server for every visitor — not just the request that hung. A single map pan fires 6-8 tile requests,
so the failure mode is "the whole app freezes indefinitely because Lantmäteriet dropped one packet",
with no recovery short of a restart. Even with `threaded=True` it leaks a thread per hung request
until the process dies.

`lantmateriet_tiles.py` is the sneakiest one: it runs at import time (`webapp.py:38`), so a stalled
GetCapabilities means the server never finishes starting and never says why.

## Approach

1. Define the timeouts in one place per module rather than sprinkling literals. Use the
   `(connect, read)` tuple form — connect failures should be fast, reads need more headroom:

   ```python
   # webapp.py
   # (connect, read). Tiles are small; a slow one is better dropped than
   # queued, since the browser will re-request on the next pan.
   TILE_TIMEOUT = (3.05, 10)
   ```

   ```python
   # strava_client.py
   # (connect, read). Strava's activity-list endpoint is genuinely slow for
   # large date windows, hence the roomier read budget.
   STRAVA_TIMEOUT = (3.05, 20)
   ```

   ```python
   # lantmateriet_tiles.py
   CAPABILITIES_TIMEOUT = (3.05, 15)
   ```

   The `3.05` connect value is the `requests` documentation's own recommendation — slightly over a
   multiple of 3, so it doesn't align with TCP's SYN retransmission window.

2. Pass it at all seven sites. In `strava_client._authorized_get`, both the initial call and the
   post-refresh retry need it — the retry is the easiest one to miss.

3. Translate timeouts into sane responses rather than 500s:

   - `webapp.py` tile route: catch `requests.exceptions.RequestException` (the base class, which
     covers `Timeout` and `ConnectionError`) and `abort(504)`. A gateway timeout is the honest
     signal, and Leaflet treats any error status the same way — it leaves the previous tile up.

     ```python
     try:
         resp = requests.get(upstream_url, auth=auth, timeout=TILE_TIMEOUT)
     except requests.exceptions.RequestException:
         abort(504)
     ```

     Coordinate with `4_fix_out_of_range_tile_status`, which restructures this same block — whichever
     lands second keeps both behaviors (504 on transport failure, 204/404 on a legitimate upstream
     miss).

   - `strava_client` API paths already surface `ValueError` as a clean 400 via the webapp's
     `except ValueError` handlers. Wrap the timeout into that channel so the frontend shows a
     message instead of a generic failure:

     ```python
     try:
         resp = requests.get(..., timeout=STRAVA_TIMEOUT)
     except requests.exceptions.Timeout:
         raise ValueError("Strava did not respond in time -- please try again")
     ```

     Put this in `_authorized_get` only, so every caller inherits it.

   - `lantmateriet_tiles.get_tile_url`: let the exception propagate. Failing loudly at startup with a
     `requests.exceptions.Timeout` traceback is the correct behavior — the app cannot serve tiles
     without a resolved template, so a crash beats a half-alive server.

4. `render_gpx.py`'s `_authed_get` wrapper should `kwargs.setdefault('timeout', (3.05, 30))` so
   `contextily`'s tile fetches inherit it. Note that `contextily.tile._fetch_tile` already accepts a
   `timeout` kwarg (visible in the monkey-patch signature at `render_gpx.py:82`) and passes it
   through, so `setdefault` is the right call — it won't clobber a value contextily supplies itself.

## Files touched

- `webapp.py`
- `strava_client.py`
- `lantmateriet_tiles.py`
- `render_gpx.py`

## Verification

```bash
# no bare requests calls remain
grep -nE 'requests\.(get|post)\(' *.py | grep -v timeout
# expect: only render_gpx.py's _original_get definition/wrapper lines

python3 -m pyflakes *.py
python3 -m pytest test_strava_client.py -q
```

Behavioral check — point the app at a black hole and confirm it returns 504 instead of hanging:

```bash
# in a python shell with webapp imported, monkeypatch tile_url_template to
# http://10.255.255.1/{z}/{x}/{y}.png (a non-routable address that blackholes SYNs)
# then request a tile and time it: should fail at ~3s with 504, not hang.
```

`7_add_network_test_coverage` should add a `requests-mock`-based regression test asserting
`_authorized_get` raises `ValueError` (not `Timeout`) on a stalled response.

## Clarifications needed

None. The specific timeout values are judgment calls, defaulted above with rationale; they are one
constant per module if any turn out too tight in practice.
