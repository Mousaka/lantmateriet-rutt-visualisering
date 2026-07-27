# Plan: Gate the `/tiles` proxy behind a Strava login

**Source:** code_review.md — Security finding #1
**Product decision (confirmed):** tiles require a connected Strava session. Runs on
localhost / `sbx ports` only.

## Problem

`webapp.py:47` has no access control of any kind:

```python
@app.route("/tiles/<int:z>/<int:x>/<int:y>.png")
def tile(z, x, y):
```

Anyone with the URL can fetch tiles directly, without loading the page. Concretely:

- Someone can point their own Leaflet map, or a plain `<img>`, at this server from an unrelated
  website. Browsers do not apply CORS to image loads, so nothing prevents cross-origin embedding —
  this server silently becomes their basemap, on these Lantmäteriet credentials.
- There is no rate limiting, so one script can walk every tile at every zoom for all of Sweden.
- There is no per-IP or per-session accounting anywhere, so none of the above is even visible after
  the fact.

## Decision and its consequences

**Chosen: require `session["strava_athlete_id"]` for `/tiles`.** This is the strictest of the three
options considered and it does close the hole completely — no shared secret to leak or rotate, and
every tile request is attributable to an athlete ID the server already trusts.

Two consequences follow directly and are designed for below rather than discovered later:

1. **OAuth becomes the app's front door.** Anyone who just wants to look at a map must first complete
   a Strava consent screen. The map is the primary feature and it is now behind an add-on's login, so
   the landing experience has to *explain* that instead of showing a broken grey map. See "Frontend
   work" — this is the largest part of the plan.
2. **It collides with the decision that Strava is optional.** `6_consistent_config_fail_fast`
   establishes that a server with no `STRAVA_CLIENT_ID`/`SECRET` starts fine with the feature
   disabled. If tiles required a Strava session unconditionally, such a server would serve *nobody* a
   map, with no possible path forward — the gate could never be satisfied. Resolved below.

### Assumption (stated, not asked)

The gate reads as **"require a Strava login where Strava is available."** When
`strava_client.ENABLED` is false the tile gate falls open, because a gate nobody can pass is a broken
app, not a secure one. A startup banner states which mode is active. If you would rather an
unconfigured server refuse to serve tiles at all, that is a one-line change — but then also switch
`6_consistent_config_fail_fast` to "refuse to boot", so the failure is loud at startup instead of a
blank map.

## Approach

1. **The gate itself**, as a `before_request` hook so it cannot be forgotten on a future route:

   ```python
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
   ```

   `is_connected(...)`, not a bare `session.get(...)` truth check — a cookie naming an athlete whose
   tokens have since been removed from the store must not pass.

   `/`, `/map.js` and `/strava/*` stay ungated: the visitor has to be able to reach the page and the
   Connect button in order to authenticate at all. The Strava data endpoints already enforce their
   own per-athlete check (`webapp.py:110`, `:126`, `:139`).

2. **Harden the session cookie**, since it is now the sole tile credential and is currently
   unconfigured:

   ```python
   app.config.update(
       SESSION_COOKIE_HTTPONLY=True,     # JS can't read it; limits XSS damage
       SESSION_COOKIE_SAMESITE="Lax",    # Lax, not Strict: /strava/callback is a cross-site
                                         # top-level GET and needs the cookie to survive it,
                                         # or the OAuth state check at webapp.py:89-91 breaks
       SESSION_COOKIE_SECURE=False,      # localhost / sbx ports only -- True would break login
                                         # entirely over http. Revisit if TLS is ever added.
   )
   app.permanent_session_lifetime = timedelta(days=30)
   ```

   Set `session.permanent = True` in `/strava/callback` after binding the athlete ID, so visitors do
   not re-authenticate on every browser restart.

   The `SameSite=Lax` reasoning is load-bearing — `Strict` silently breaks the OAuth callback.
   `SESSION_COOKIE_SECURE=False` is correct for the confirmed localhost/`sbx ports` deployment and is
   the one line to change first if this ever moves behind TLS.

3. **Rate limiting, still worth adding.** The gate stops strangers; it does not stop a logged-in
   visitor's runaway script from walking every tile in Sweden on your credentials.

   ```python
   # requirements.txt: flask-limiter~=3.8
   from flask_limiter import Limiter
   from flask_limiter.util import get_remote_address

   # Default memory:// storage is per-process. Correct here because waitress
   # serves with threads in one process (9_serve_with_production_wsgi); it would
   # silently divide the limit if that ever became multiple worker processes.
   limiter = Limiter(get_remote_address, app=app, default_limits=[], storage_uri="memory://")

   @app.route("/tiles/<int:z>/<int:x>/<int:y>.png")
   @limiter.limit("240/minute")   # a fast pan is ~8 tiles; 240/min leaves ample headroom
   def tile(z, x, y):
   ```

   `get_remote_address` reads `request.remote_addr`, which is correct for the confirmed deployment
   (no proxy in front). Do **not** add `ProxyFix` — with nothing in front, trusting
   `X-Forwarded-For` would let clients spoof their own rate-limit identity, which is worse than
   today. Add a comment saying so.

4. **Request accounting.** Finding #1 notes there is no visibility into who is using the proxy. Log
   one line per *uncached* upstream fetch — athlete ID, remote address, z/x/y, upstream status.
   `print` to stderr is consistent with the existing `webapp.py:39`, or wire up `app.logger`. Skip
   cache hits or the log is 90% noise. Without this, none of the above can be evaluated later.

## Frontend work

This is the part that decides whether the choice feels deliberate or broken. Currently `map.js:80`
adds the tile layer unconditionally at page load, so a gated visitor gets a full-screen grey void
plus 20-odd 403s in the console.

- On load, `map.js` already calls `/strava/status` (`:462`, `:546`). Extend that response to
  `{connected, available, tiles_gated}` and **do not add the tile layer** until `connected` is true
  (or `tiles_gated` is false).
- Show a centered overlay card in its place: a one-line explanation ("This map requires a connected
  Strava account") and a prominent Connect button reusing the existing `.strava-button` flow. Without
  this the app looks broken to a first-time visitor, which is the main cost of this option.
- After the OAuth round-trip returns to `/`, add the tile layer and dismiss the overlay. The existing
  status fetch on load already covers this — no polling needed.
- Handle the expiry case: if a tile 403s *after* the layer was added (session lapsed mid-session), a
  `tileerror` handler should re-check `/strava/status` **once** and re-show the overlay, rather than
  leaving a silently decaying map. Guard against re-checking per failed tile — a pan fires eight.
- When `available` is false (Strava unconfigured, gate open), behave exactly as today: no overlay, no
  Strava button, tiles load. This is the mode `6_consistent_config_fail_fast` introduces.

## Test impact

All seven tests in `test_webapp_tiles.py` load the page and assert on tile behavior
(`.leaflet-tile` counts, `map.getZoom()`), so with the gate active and no session they all fail.

**Run the test server with `STRAVA_CLIENT_ID`/`SECRET` unset** so `ENABLED` is false and the gate
falls open. The existing tests then pass unchanged and stay focused on map behavior rather than
carrying auth setup. Document this in the README test section — it is a non-obvious prerequisite, and
the whole file failing with no explanation is the alternative.

`test_route_line_is_reprojected_every_frame_instead_of_css_stretched` (`:132`) already stubs
`/strava/status` via `page.route`, so extend its stub with the new fields.

Then add two tests for the gate itself, against a server started **with** Strava configured:

```python
def test_tiles_are_refused_without_a_strava_session(page):
    response = page.request.get(f"{BASE_URL}/tiles/8/137/70.png")
    assert response.status == 403

def test_landing_page_explains_the_gate_instead_of_showing_a_broken_map(page):
    page.goto(f"{BASE_URL}/")
    page.wait_for_timeout(500)
    assert page.locator(".tile-gate-overlay").is_visible()
    assert page.locator(".leaflet-tile").count() == 0   # layer not added at all
```

These need the opposite server configuration from the rest of the file, so mark them
`@pytest.mark.gated` and skip unless an env flag is set. Note `import pytest` was removed by
`1_remove_dead_test_import` and needs to come back here — fine, it will now actually be used.

## Files touched

- `webapp.py` (before_request gate, cookie config, rate limit, tile logging, `/strava/status` fields)
- `static/map.js` (deferred tile layer, gate overlay, `tileerror` recovery)
- `static/index.html` (overlay markup + styles, if not built in JS)
- `requirements.txt` (`flask-limiter`)
- `test_webapp_tiles.py` (gate tests, extended status stub)
- `README.md` (document the gate; note the unset-Strava-vars prerequisite for tests)

## Verification

```bash
# gated: Strava configured, no session
STRAVA_CLIENT_ID=x STRAVA_CLIENT_SECRET=y LANTMATERIET_USERNAME=u LANTMATERIET_PASSWORD=p python3 webapp.py &
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:5000/tiles/8/137/70.png   # 403
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:5000/                     # 200 (overlay page)
curl -s http://localhost:5000/strava/status    # {"available":true,"connected":false,"tiles_gated":true}

# then connect a real Strava account in a browser and confirm tiles load

# fall-open: Strava unconfigured
env -u STRAVA_CLIENT_ID -u STRAVA_CLIENT_SECRET LANTMATERIET_USERNAME=u LANTMATERIET_PASSWORD=p python3 webapp.py &
# startup banner states the tile gate is open
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:5000/tiles/8/137/70.png   # 200

# rate limit trips (with a valid session cookie in /tmp/c)
for i in $(seq 1 300); do curl -sb /tmp/c -o /dev/null http://localhost:5000/tiles/10/540/$i.png; done   # 429s appear

python3 -m pytest test_webapp_tiles.py -q --browser chromium   # server started WITHOUT Strava vars
```

Then run the full OAuth flow end to end in a real browser. This plan changes `before_request`, the
session cookie flags and the frontend's load sequence — all three sit directly in that path, and it
is now the only way to see a map.

## Clarifications resolved

- ~~Open vs gated?~~ → **Strava login required**, falling open when Strava is unconfigured.
- ~~`SESSION_COOKIE_SECURE`?~~ → **False**; localhost / `sbx ports` only, no TLS in front.
