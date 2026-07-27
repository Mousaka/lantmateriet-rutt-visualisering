# Plan: Check the status of the activity-detail fetch in `fetch_activity_route`

**Source:** code_review.md — "Code quality / correctness" → first bullet

## Problem

`strava_client.py:244` chains `.json()` straight onto `_authorized_get` with no status check:

```python
details = _authorized_get(athlete_id, f"/activities/{activity_id}").json()
```

`_authorized_get`'s own docstring says *"Returns the raw Response -- callers own status-code
interpretation"* (`strava_client.py:201`). Every other call site honors that contract: the streams
call ten lines above checks 404/401/403 then `raise_for_status()` (`:228-232`);
`fetch_recent_activities` checks 429 then `raise_for_status()` (`:269-271`);
`fetch_activities_in_area` does the same (`:313-315`). This one site does not.

## Why it matters

The failure is silent, and the shape of the code hides it. On an error response Strava returns a JSON
error body like `{"message": "Rate Limit Exceeded", "errors": [...]}` — a valid dict. So `.json()`
succeeds, and every subsequent `details.get(...)` returns its default:

```python
"name": None,
"type": None,
"distance_km": 0.0,
"moving_time_s": 0,
"elevation_gain_m": 0,
"start_date_local": None,
```

The route still draws — the geometry came from the *first* call, which did succeed — but the popup
shows a nameless activity with 0 km, 0 elevation and no date. The user sees a plausible-looking
result that is quietly wrong, with nothing in the response or logs indicating why. Rate limiting
(429) is the realistic trigger: this function makes two API calls per activity, so it hits Strava's
limits twice as fast as the list endpoints, and Strava's 15-minute window is easy to exhaust while
clicking through activities.

An error is strictly better than fabricated zeroes here.

## Approach

Mirror the pattern the rest of the file already uses. Keep the streams response as the source of the
geometry, and treat detail-fetch failures as a real error:

```python
    # The streams endpoint only carries raw latlng samples, so fetch the
    # activity's summary fields (name/date/distance/etc.) separately.
    details_resp = _authorized_get(athlete_id, f"/activities/{activity_id}")
    if details_resp.status_code == 429:
        raise ValueError("Strava rate limit reached -- please wait a few minutes and try again")
    details_resp.raise_for_status()
    details = details_resp.json()
```

Notes on the choices:

- **429 first, with the same wording** used at `:270` and `:314`. Consistency matters more than
  cleverness here, and the webapp already turns `ValueError` into a clean 400 with the message shown
  to the user (`webapp.py:117-118`, and `map.js` surfaces `error`). Sharing the literal string across
  three sites is a small duplication; pulling it into a module constant
  (`RATE_LIMIT_MESSAGE = "Strava rate limit reached -- ..."`) is a reasonable tidy-up if you touch
  all three, but do not refactor the other two call sites as a side effect of this fix.
- **`raise_for_status()` for everything else**, matching the streams call. It surfaces as a 500 rather
  than a 400, which is honest — an unexpected status from Strava on a detail fetch for an activity
  whose streams we just read successfully is not a user error.
- **Do not** add 404/401/403 handling here. Those cases are already caught by the streams call at
  `:228-231`, which runs first for the same activity ID — duplicating them would be dead code.

Consider whether a degraded-but-drawn result is preferable to an error. It is not, recommended:
fail. The properties block is not decorative — `distance_km` and `start_date_local` are what the user
reads off the popup. Showing `0.0 km` for a 40 km hike is worse than showing "rate limited, try
again", because the first is indistinguishable from truth.

## Files touched

- `strava_client.py` (`fetch_activity_route`)

## Verification

```bash
python3 -m pytest test_strava_client.py -q
python3 -m pyflakes strava_client.py
```

Manual: connect Strava, draw an activity, confirm the popup still shows name/distance/elevation/date
correctly (the happy path must not regress).

Targeted regression test — this belongs with `7_add_network_test_coverage`, which introduces
`requests-mock`; if that plan has landed first, add it here directly:

```python
def test_fetch_activity_route_raises_when_detail_fetch_is_rate_limited(requests_mock):
    # streams succeeds, detail fetch 429s -- must raise, not return zeroed fields
    ...
    with pytest.raises(ValueError, match="rate limit"):
        strava_client.fetch_activity_route(athlete_id, "123")
```

## Clarifications needed

None. "Fail loudly rather than return zeroed metadata" is the recommended default and is assumed
above.
