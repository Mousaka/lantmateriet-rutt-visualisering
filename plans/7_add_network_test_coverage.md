# Plan: Test the network-calling paths in `strava_client`

**Source:** code_review.md — "Test coverage gaps"

## Problem

`test_strava_client.py` (84 lines) covers the pure functions well — `_simplify`,
`_decode_polyline`, `add_months`, `parse_activity_id`, `_polyline_intersects_bounds`. It has **zero**
coverage of anything that makes an HTTP call:

- `exchange_code_for_tokens` — the OAuth code exchange
- `refresh_access_token` — including refresh-token rotation
- `_authorized_get` — **the refresh-once-and-retry-on-401 logic**
- `fetch_activity_route`, `fetch_recent_activities`, `fetch_activities_in_area`

## Why it matters

`_authorized_get`'s 401 path (`strava_client.py:210-216`) is the trickiest behavior in the codebase
and is currently verified only by hand. It is also the piece with the nastiest failure mode: Strava
invalidates the old refresh token on every use, so a bug in this path does not degrade gracefully — it
locks an athlete out until they re-consent. The review calls this out as central to the multi-user
token design.

Several other plans also modify these exact functions (`3_add_http_timeouts` wraps `Timeout` into
`ValueError`, `4_atomic_token_store_writes` changes the save path, `5_harden_activity_detail_error_handling`
adds a status check). Right now nothing would catch a regression in any of them.

## Approach

Use `requests-mock` (pytest fixture `requests_mock`) rather than hand-rolled monkeypatching — it
intercepts at the transport adapter, so the real `requests` request-building code still runs and
assertions about sent headers and bodies are meaningful.

Add to `requirements-dev.txt`: `requests-mock~=1.12`.

1. **Isolate the token store.** Every one of these functions reads or writes `TOKENS_PATH`. Never let
   tests touch the real `.strava_tokens.json` — a test run must not clobber a live token. Use a
   fixture that repoints the module constant at a tmp file:

   ```python
   @pytest.fixture
   def token_store(tmp_path, monkeypatch):
       """Point strava_client at a throwaway token file.

       Mandatory isolation: the module-level TOKENS_PATH otherwise points at the
       real .strava_tokens.json and a test would overwrite live credentials.
       """
       path = tmp_path / "tokens.json"
       monkeypatch.setattr(strava_client, "TOKENS_PATH", str(path))
       # 4_atomic_token_store_writes adds LOCK_PATH -- repoint it too if present
       if hasattr(strava_client, "LOCK_PATH"):
           monkeypatch.setattr(strava_client, "LOCK_PATH", str(path) + ".lock")

       def seed(athlete_id, **tokens):
           path.write_text(json.dumps({str(athlete_id): {
               "access_token": "at-old", "refresh_token": "rt-old", "expires_at": 0, **tokens,
           }}))
       return seed, path
   ```

   Also `monkeypatch.setattr(strava_client, "CLIENT_ID", "test-id")` / `CLIENT_SECRET` — they are read
   at import time from the environment and will be `None` in a clean test run.

2. **The 401-retry test — the priority.** Assert all four things that can independently break:

   ```python
   def test_authorized_get_refreshes_once_and_retries_on_401(requests_mock, token_store):
       seed, path = token_store
       seed(42)

       # First API call 401s, the retry (after refresh) succeeds.
       requests_mock.get(
           f"{strava_client.API_BASE}/athlete/activities",
           [{"status_code": 401, "json": {}}, {"status_code": 200, "json": [{"id": 1}]}],
       )
       requests_mock.post(strava_client.TOKEN_URL, json={
           "access_token": "at-new", "refresh_token": "rt-new", "expires_at": 9999999999,
       })

       resp = strava_client._authorized_get(42, "/athlete/activities")

       assert resp.status_code == 200
       # (a) exactly one refresh -- not zero, not a loop
       assert len([r for r in requests_mock.request_history if r.method == "POST"]) == 1
       # (b) the retry used the NEW token, not the stale one
       assert requests_mock.request_history[-1].headers["Authorization"] == "Bearer at-new"
       # (c) rotation persisted -- Strava invalidates rt-old, so keeping it locks the athlete out
       stored = json.loads(path.read_text())["42"]
       assert stored["refresh_token"] == "rt-new"
       assert stored["access_token"] == "at-new"
   ```

   Assertion (c) is the one that protects against the lockout failure mode, and is the reason to write
   this test at all.

3. **A persistent-401 test.** If the refreshed token also 401s, the function must return the 401 and
   **not** refresh again — an unbounded refresh loop would burn through rotations:

   ```python
   def test_authorized_get_does_not_refresh_twice_when_the_new_token_also_401s(...):
       # both GETs 401
       assert resp.status_code == 401
       assert len([r for r in requests_mock.request_history if r.method == "POST"]) == 1
   ```

4. **Token exchange and refresh:**

   - `exchange_code_for_tokens` returns the athlete ID *and* writes all three token fields keyed by
     that ID; assert the POST body carried `client_id`/`client_secret`/`code`/`grant_type`.
   - `refresh_access_token` sends `grant_type=refresh_token` with the **stored** refresh token, and
     persists the returned (rotated) one.
   - Both raise on a non-2xx (`raise_for_status`) — assert with `pytest.raises(requests.HTTPError)`.
   - `refresh_access_token` / `get_valid_access_token` raise `ValueError("Strava is not connected
     yet")` for an unknown athlete.

5. **The endpoint wrappers**, in rough priority order:

   - `fetch_activity_route`: happy path returns a GeoJSON Feature with simplified coordinates and
     populated properties; 404 → `ValueError` "not found"; 401/403 → `ValueError` "Not authorized";
     empty `latlng` → `ValueError` "no GPS data"; and the case `5_harden_activity_detail_error_handling`
     fixes — streams 200 but detail fetch 429 → `ValueError`, **not** a Feature with zeroed fields.
   - `fetch_recent_activities`: 429 → `ValueError` with the rate-limit message; happy path maps
     `sport_type` in preference to `type` and rounds `distance_km`.
   - `fetch_activities_in_area`: pagination stops on a short page; stops at `AREA_SEARCH_MAX_PAGES`;
     activities with no `summary_polyline` are skipped; out-of-bounds polylines are excluded; results
     sort newest-first. This is the most logic-dense function and the cheapest to get wrong.

6. **Timeout translation** (pairs with `3_add_http_timeouts`):

   ```python
   def test_authorized_get_turns_a_timeout_into_a_user_facing_valueerror(requests_mock, token_store):
       requests_mock.get(..., exc=requests.exceptions.ConnectTimeout)
       with pytest.raises(ValueError, match="did not respond in time"):
           strava_client._authorized_get(42, "/athlete/activities")
   ```

   Assert `ValueError`, not `Timeout` — the point is that the webapp's `except ValueError` handlers
   turn it into a clean 400 instead of a 500.

7. **Keep these in `test_strava_client.py`.** It currently needs no browser; `test_webapp_tiles.py` is
   the Playwright file. Do not mix them — running the pure + mocked unit tests must stay possible
   without a running server or a browser:

   ```bash
   python3 -m pytest test_strava_client.py -q      # no server, no chromium needed
   ```

## Files touched

- `test_strava_client.py` (new fixtures and tests; existing tests untouched)
- `requirements-dev.txt` (`requests-mock`)
- `README.md` (note that `test_strava_client.py` runs standalone, unlike the Playwright file)

## Verification

```bash
python3 -m pytest test_strava_client.py -q
# and prove the tests can fail: temporarily break the retry in _authorized_get
# (e.g. reuse the old access_token on the retry) and confirm the 401 test goes red
```

A test that cannot fail is not coverage — do the mutation check on at least the 401-retry test before
considering this done.

Also confirm no test wrote to the real store:

```bash
git status --porcelain .strava_tokens.json    # must be empty (and the file is gitignored anyway)
```

## Clarifications needed

None.
