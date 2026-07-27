# Plan: Validate all required configuration at startup

**Source:** code_review.md — "Code quality / correctness" → *Inconsistent fail-fast behavior for missing config*

## Problem

Two modules read required environment variables two different ways:

```python
# webapp.py:34-35 -- crashes immediately with a clear KeyError
username = os.environ["LANTMATERIET_USERNAME"]
password = os.environ["LANTMATERIET_PASSWORD"]
```

```python
# strava_client.py:16-17 -- silently None
CLIENT_ID = os.environ.get("STRAVA_CLIENT_ID")
CLIENT_SECRET = os.environ.get("STRAVA_CLIENT_SECRET")
```

With the Strava vars unset, the app starts fine, serves the map fine, shows the Strava button fine,
and then fails deep inside an HTTP call the first time someone clicks it. `CLIENT_ID: None` gets
formatted into the authorize URL at `webapp.py:72` as the literal string `None`, so the user lands on
a Strava error page; `CLIENT_SECRET: None` produces an opaque 400 from Strava's token endpoint at
`strava_client.py:143`.

The README's own troubleshooting section is evidence of the cost: it documents at length how to
diagnose a `/strava/callback` 500 caused by a `client_secret` that never reached Strava. A startup
check would have made that a one-line message.

## Why it matters

Pure diagnosability, no security impact. But the current asymmetry is actively misleading — one
module says "config is mandatory" and the other says "config is optional", and neither is quite
right: the Strava vars *are* mandatory if you want the Strava feature and genuinely optional if you
do not.

That distinction is the actual design question, and it should be resolved explicitly rather than by
accident of which `os.environ` accessor someone typed.

## Approach

Make the Strava integration **explicitly optional, validated at startup when enabled** — rather than
either silently broken or hard-required. Reasons: the map is the primary feature and works standalone
(`render_gpx.py` needs no Strava at all); forcing Strava credentials on someone who only wants the
basemap would be a regression. But "enabled but misconfigured" must fail loudly and early.

1. Add an explicit capability flag in `strava_client.py`:

   ```python
   CLIENT_ID = os.environ.get("STRAVA_CLIENT_ID")
   CLIENT_SECRET = os.environ.get("STRAVA_CLIENT_SECRET")

   # The Strava integration is optional -- the map works standalone. But
   # half-configured is always a mistake, so treat one-of-two as fatal rather
   # than limping to an opaque failure on the first button click.
   ENABLED = bool(CLIENT_ID and CLIENT_SECRET)


   def check_config():
       """Raise if Strava is partially configured. Called once at startup."""
       if CLIENT_ID and not CLIENT_SECRET:
           raise RuntimeError("STRAVA_CLIENT_ID is set but STRAVA_CLIENT_SECRET is missing")
       if CLIENT_SECRET and not CLIENT_ID:
           raise RuntimeError("STRAVA_CLIENT_SECRET is set but STRAVA_CLIENT_ID is missing")
   ```

2. In `webapp.py`, replace the raw `os.environ[...]` with a check that reports *all* missing
   Lantmäteriet vars at once and names them, then call `strava_client.check_config()`:

   ```python
   def _require_env(*names):
       """Read required env vars, reporting every missing one at once.

       os.environ[...] raises on the first one, so a fresh setup with neither
       variable set takes two restarts to discover both.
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
   ```

   Use `not os.environ.get(n)` rather than `n not in os.environ` so an empty-string value (a very
   common outcome of `export FOO=$UNSET_VAR`, and of the sandbox placeholder mechanism misfiring) is
   also caught.

3. Reflect `ENABLED` in behavior instead of letting it fail downstream:

   - `/strava/status` returns `{"connected": False, "available": False}` when
     `not strava_client.ENABLED`.
   - `/strava/connect` returns a 503 with a clear message rather than redirecting to a broken Strava
     URL.
   - `static/map.js:462,546` already fetch `/strava/status`; have the Strava button hide itself (or
     show a disabled tooltip "Strava is not configured on this server") when `available` is false.
     Check the current shape of that code before editing — `map.js` reads `status.connected` in two
     places and both need to tolerate the new field.

4. Apply the same treatment in `render_gpx.py:14-15`, which has the identical raw-`os.environ` pattern
   and the same two variables. It can import `_require_env` if it is moved somewhere shared, but a
   duplicated three-line check is also fine for a standalone script — do not create a shared config
   module just for this. Coordinate with `7_parameterize_render_gpx`, which restructures that file.

5. `ENABLED` is consumed by `8_gate_tile_proxy_access` to decide whether the tile gate is active, so
   treat it as a public part of this module's interface rather than an internal flag. Note in a
   comment that a false value has two effects (no Strava UI, **and** an open tile gate) so nobody
   later "simplifies" it into a purely cosmetic flag.

## Files touched

- `webapp.py` (`_require_env`, startup checks, `/strava/status`, `/strava/connect`)
- `strava_client.py` (`ENABLED`, `check_config`)
- `static/map.js` (handle `available: false`)
- `render_gpx.py` (same env check)
- `README.md` (state which vars are required vs optional)

## Verification

```bash
# both Lantmäteriet vars missing -> one message naming both
env -u LANTMATERIET_USERNAME -u LANTMATERIET_PASSWORD python3 webapp.py
# -> RuntimeError: Missing required environment variable(s): LANTMATERIET_USERNAME, LANTMATERIET_PASSWORD

# empty string counts as missing
LANTMATERIET_USERNAME= LANTMATERIET_PASSWORD=x python3 webapp.py   # still errors

# half-configured Strava -> fatal at startup, not on click
LANTMATERIET_USERNAME=u LANTMATERIET_PASSWORD=p STRAVA_CLIENT_ID=123 python3 webapp.py
# -> RuntimeError: STRAVA_CLIENT_ID is set but STRAVA_CLIENT_SECRET is missing

# no Strava at all -> starts, map works, button hidden
env -u STRAVA_CLIENT_ID -u STRAVA_CLIENT_SECRET LANTMATERIET_USERNAME=u LANTMATERIET_PASSWORD=p python3 webapp.py
curl -s http://localhost:5000/strava/status    # {"available": false, "connected": false}
```

## Clarifications resolved

**Q: Should the app refuse to start without Strava credentials, or run with the feature disabled?**
→ **Run with it disabled**, hiding the Strava button; *half*-configured stays fatal at startup.
Confirmed, so the approach above stands as written.

Consequence to be aware of, given that `8_gate_tile_proxy_access` gates tiles behind a Strava login:
`ENABLED` now decides two things, not one — whether the Strava feature appears, **and** whether the
tile gate is active. An unconfigured server therefore shows an ungated map with no Strava button
(which is the pre-existing behavior, and the reason the gate falls open). That coupling is
deliberate; `8_gate_tile_proxy_access` documents it. Make `ENABLED` and `check_config()` clean and
well-commented here, because that plan builds directly on them.
