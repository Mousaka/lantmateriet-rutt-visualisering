# Code Review — lantmatariet-gpx

## Scope

Read every tracked file: `webapp.py`, `strava_client.py`, `lantmateriet_tiles.py`, `render_gpx.py`,
`static/index.html`, `static/map.js`, `test_strava_client.py`, `test_webapp_tiles.py`, `README.md`,
`.gitignore`. `.venv` is untracked (it ships its own self-ignoring `.gitignore`, not a gap in yours).
Ran `pyflakes` for unused-code detection.

The webapp is intended to be shared with other people (not just used solo), so the security findings
below are weighted accordingly — a few things that would be minor for a solo-use tool become real
issues for a multi-tenant one.

---

## Security / Auth findings

### 1. Unauthenticated `/tiles` proxy

`webapp.py:47` has zero access control. Since the app is shared with others, anyone who has (or finds)
the URL can hit `/tiles/<z>/<x>/<y>.png` directly — no need to even load the page. Concretely:

- Someone can point their *own* Leaflet map's tile layer (or a plain `<img>`) at the server from an
  entirely different website. Browsers don't apply CORS to image loads, so nothing stops cross-origin
  embedding — the server would transparently serve as their basemap, burning Lantmäteriet
  credentials/quota with zero visibility into who's doing it (no per-IP/per-session accounting anywhere
  in the code).
- There's no rate limiting, so one script could walk every tile at every zoom for all of Sweden through
  these credentials.
- This is separate from the Strava flow, which is fine (see #2) — this is purely "your server + your
  credentials, no gate at all."

If keeping it open is a deliberate choice (Lantmäteriet's topowebb-ccby is CC0/free), that's legitimate —
but right now it's open by omission, not by decision. Cheap mitigations: a shared app-level token/cookie
gate in front of `/tiles`, or at least basic per-IP rate limiting.

### 2. Strava's per-user isolation is well-designed — but the token store becomes a shared blast radius

The session-cookie-holds-athlete-id / server-holds-tokens-per-athlete-id split (`webapp.py:97-104`,
`strava_client.py:130-138`) is the right shape for multi-user: no cross-user data leaks through the API
layer, since each session can only ever see its own bound athlete ID. However, now that it's genuinely
multi-tenant:

- `.strava_tokens.json` (`strava_client.py:10`) holds **every visitor's** access/refresh tokens together
  in one plaintext file, written with default `open(path, "w")` permissions (typically world-readable).
  One local file-read on the host now exposes every user's Strava tokens, not just one person's.
- `.flask_secret_key` (`webapp.py:14`) has the same permission gap, and it's higher severity: whoever can
  read it can *forge* a session cookie with an arbitrary `strava_athlete_id`. Strava athlete IDs are small
  sequential-ish public numbers, so an attacker doesn't even need to guess hard — they could forge a
  cookie claiming to be athlete `12345678` and the server would happily use *that athlete's* stored
  tokens to fetch and return their real activity data. This chain (leak secret key → impersonate any
  athlete → read their private Strava data) is the most serious finding in the review.

Fix for both: `os.chmod(path, 0o600)` right after writing (or `os.open` with the mode set up front).
Worth doing regardless of the tile-proxy decision.

### 3. Concurrent writes to `.strava_tokens.json` can lose data

`_save_tokens_for_athlete` (`strava_client.py:130`) does read-whole-file → mutate one key → write-whole-file,
with no locking and no atomic replace (no temp-file+rename). With multiple simultaneous users, two
overlapping token refreshes can race: the second write clobbers the first, silently reverting one
athlete's token to a stale value (or, if a refresh token has already been rotated upstream, potentially
locking that athlete out until they reconnect). Worth an `os.replace`-based atomic write at minimum; a
file lock if you want to be thorough. Low-probability for solo use — will actually happen with multiple
concurrent users.

### 4. Flask dev server is single-threaded by default, and now serves real concurrent users

`app.run(host="::", port=5000, debug=False)` (`webapp.py:172`) doesn't pass `threaded=True`, so Werkzeug's
dev server handles one request at a time by default. Combined with finding #5 (no timeouts) and the fact
that a single map pan fires 6-8 concurrent tile requests, one slow/stuck upstream fetch head-of-line-blocks
*every other visitor's* requests. `debug=False` was the right call (avoids the Werkzeug debugger's
arbitrary-code-exec risk), but the "don't use the dev server for anything but local single-user testing"
warning is exactly what's being outgrown here. Worth at least `threaded=True`; ideally a real WSGI server
(waitress/gunicorn) if this is going to have real concurrent visitors.

### 5. No timeout on any outbound HTTP call, anywhere

`webapp.py:54`, `lantmateriet_tiles.py:11`, and every `requests.get`/`requests.post` in `strava_client.py`
(token exchange, refresh, all API calls) omit `timeout=`. A `requests` call without a timeout can hang
forever if Lantmäteriet or Strava stalls. Combined with #4, one hung upstream request can wedge the whole
server for everyone. Add a `timeout=` to all of these.

### 6. Minor, low-exploitability hardening items

Not blockers, but worth knowing:

- `redirect_uri` in `/strava/connect` (`webapp.py:70`) is built from `request.url_root`, which derives
  from the incoming `Host` header. Strava's own "Authorization Callback Domain" restriction should reject
  a mismatched domain regardless, so this is defense-in-depth rather than exploitable today — but pinning
  it to a configured value instead of trusting the request would be cleaner.
- `static/index.html` loads Leaflet from `unpkg.com` with a pinned version but no Subresource Integrity
  hash. A compromised CDN could inject arbitrary JS into a page that holds an authenticated session.
  Adding `integrity="sha384-..."` to the `<script>`/`<link>` tags is a cheap fix.
- Everywhere user-controlled text reaches the DOM (activity name/type/date in `static/map.js:166-183`)
  goes through `escapeHtml` first — this is done correctly and consistently; no XSS gaps found there.

---

## Confirmed open bug

`test_webapp_tiles.py::test_reported_failing_tile_directly` (`test_webapp_tiles.py:230`) currently
*asserts* that a z16 tile request returns 502 — i.e., it pins the bug rather than a fix. This is a real
bug to fix later: the likely fix is in `webapp.py:47-62` — when the upstream Lantmäteriet fetch
fails/404s for an out-of-range tile, `abort(502)` is probably the wrong signal (502 usually means "your
proxy is broken," not "this tile doesn't exist upstream"). A 204 (no content) or a distinguishing 404
would let the frontend's `maxNativeZoom` clamp (which already prevents this in normal use) degrade more
gracefully for the direct-hit case this test targets. Flagging as a known TODO rather than a prescribed
fix, since the desired client-facing behavior isn't decided yet.

---

## Code quality / correctness (non-security)

- **`fetch_activity_route`** (`strava_client.py:244`) fetches the activity detail via
  `_authorized_get(...).json()` without checking the status code or calling `raise_for_status()`. If that
  second call gets rate-limited (429) or otherwise errors, the result is a route with all detail fields
  silently `None` instead of a clear error — inconsistent with every other call site in the file, which
  does check status.
- **Inconsistent fail-fast behavior for missing config.** `webapp.py:34-35` uses
  `os.environ["LANTMATERIET_USERNAME"]` (raises immediately, clear `KeyError` at startup).
  `strava_client.py:16-17` uses `os.environ.get("STRAVA_CLIENT_ID")` (silently `None`), so a missing
  Strava env var doesn't fail until someone actually clicks the Strava button and gets an opaque failure
  deep in an HTTP call. Worth making these consistent.
- **No dependency pinning anywhere** — no `requirements.txt`/`pyproject.toml`, just a `pip install` list
  in the README. For a project with this many moving parts (gpxpy, contextily, geopandas, flask,
  playwright), an unpinned upstream release could silently break things later.
- **`test_webapp_tiles.py` imports `pytest` but never uses it** (confirmed by pyflakes) — dead import,
  safe to delete.

## render_gpx.py

Since this is planned to become a first-class feature (reducing the Strava dependency), the current
hardcoded filename (`'Helags__Lunndörren.gpx'`, `render_gpx.py:31`) and lack of any CLI parameterization
are fine as-is for "one personal script," but will need to become a parameter (filename, output path)
once it's wired into the webapp as a general feature — flagging so it's on the radar for that work rather
than treating it as a defect now. The `requests.get` monkey-patch (`render_gpx.py:21-26`) and the
`contextily.tile._fetch_tile` monkey-patch (`render_gpx.py:80-86`) are both reasonable, well-commented
workarounds for library limitations (contextily doesn't expose an auth hook, and there's no public
progress callback) — a bit fragile against upstream internal changes, but appropriately scoped to this
script only.

## Test coverage gaps

`test_strava_client.py` covers all the pure functions well (`_simplify`, `_decode_polyline`,
`add_months`, `parse_activity_id`, bounds checks). It has no coverage at all for the network-calling
functions — `exchange_code_for_tokens`, `refresh_access_token`, and especially `_authorized_get`'s
retry-on-401 logic, which is the trickiest piece of behavior in the file and currently only exercised by
hand. Worth adding `requests`-mocked tests for at least the 401-retry path, given how central it is to the
multi-user token design.

## What looked solid

- OAuth CSRF state handling (`webapp.py:66-91`) is correctly implemented: random per-session state,
  checked once, popped on use.
- Refresh-token rotation is handled correctly (`strava_client.py:168-186` saves the *new* refresh token
  Strava returns, since Strava invalidates the old one).
- `map.js`'s smooth-zoom/tile-resync logic is intricate but well-explained with WHY comments, and no dead
  code or unused handlers turned up there.
- Path/tile parameters in `/tiles/<int:z>/<int:x>/<int:y>.png` are safe from path traversal — Flask's
  `int` converter rejects anything non-numeric before the route handler sees it.
