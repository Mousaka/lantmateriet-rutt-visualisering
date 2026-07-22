# lantmatariet-gpx

Renders a GPX route on a Lantmäteriet topographic map and saves it as a PNG.

## Setup

```bash
python -m venv .venv
pip install gpxpy requests geopandas contextily matplotlib
```

## Running

Activate the virtual environment first, then run the script:

```bash
source .venv/bin/activate
python render_gpx.py
```

Output is saved as `gpx_kartsegment.png`.

## Interactive web viewer

`webapp.py` serves a pannable/zoomable map (Leaflet) of the same Lantmäteriet topo basemap, with
the GPX route drawn as an overlay. It proxies tile requests server-side so the Lantmäteriet
credentials never reach the browser.

```bash
pip install flask
LANTMATERIET_USERNAME=... LANTMATERIET_PASSWORD=... python webapp.py
```

Then open http://localhost:5000/ in a browser. Fetched tiles are cached on disk under
`.tile_cache/proxy/`.

### Exposing the server from inside a Claude Code sandbox

The server binds to `host="::"` so it accepts connections on both IPv4 and IPv6, which is required
for `sbx ports --publish` to work correctly (see comment in `webapp.py`). To reach it from your
host browser, publish the port from the host:

```bash
sbx ports <sandbox-name> --publish 8080:5000/tcp
```

Then open http://localhost:8080/ on the host. Substitute `<sandbox-name>` with `$SANDBOX_VM_ID`
(run `echo $SANDBOX_VM_ID` inside the sandbox to find it).

## Strava integration

A "Strava" button in the map's top-right corner lets you connect the app to your Strava account and
then draw one of your activities on the map (in Strava orange, alongside the GPX route in red).

You'll need a Strava API application (create one at https://www.strava.com/settings/api) with its
**Authorization Callback Domain** set to `localhost`, plus these env vars:

```bash
STRAVA_CLIENT_ID=...
STRAVA_CLIENT_SECRET=...
python webapp.py
```

`STRAVA_CLIENT_ID` isn't sensitive (it's part of the public OAuth authorize URL sent to the browser).
`STRAVA_CLIENT_SECRET` is sensitive and is only ever used server-side to exchange/refresh tokens.

If you already have an access token and refresh token for your app (e.g. from testing against the
API directly), you can also set `STRAVA_ACCESS_TOKEN` / `STRAVA_REFRESH_TOKEN` to seed the token
store on first run — otherwise, just click the Strava button and go through the normal OAuth consent
flow. Either way, tokens are persisted to `.strava_tokens.json` (gitignored) and refreshed
automatically as they expire.

### Setting up Strava secrets in a Claude Code sandbox

Same `sbx secret set-custom` pattern as the Lantmäteriet credentials above, since
`STRAVA_CLIENT_SECRET`/`STRAVA_ACCESS_TOKEN`/`STRAVA_REFRESH_TOKEN` are all sensitive and both the
OAuth token endpoint and the activity API live on `www.strava.com`:

```bash
sbx secret set-custom claude-lantmatariet-gpx --host www.strava.com --env STRAVA_CLIENT_SECRET --value "$(op read 'op://...')"
sbx secret set-custom claude-lantmatariet-gpx --host www.strava.com --env STRAVA_ACCESS_TOKEN --value "$(op read 'op://...')"
sbx secret set-custom claude-lantmatariet-gpx --host www.strava.com --env STRAVA_REFRESH_TOKEN --value "$(op read 'op://...')"
sbx policy allow network www.strava.com
```

`STRAVA_CLIENT_ID` isn't sensitive, so it can just be exported directly:

```bash
echo 'export STRAVA_CLIENT_ID="..."' >> /etc/sandbox-persistent.sh
```

If the sandbox already existed before the secrets above were created, apply the same manual
`/etc/sandbox-persistent.sh` placeholder fix described in "If the sandbox already existed" below.

## Tests

Tests use `pytest` with `pytest-playwright` to drive a real browser against the running server.

```bash
python3 -m pip install --break-system-packages pytest pytest-playwright
python3 -m playwright install --with-deps chromium
```

Start the server in one terminal (`LANTMATERIET_USERNAME=... LANTMATERIET_PASSWORD=... python webapp.py`),
then in another terminal:

```bash
python3 -m pytest test_webapp_tiles.py -v --browser chromium
```

The tests hit `http://localhost:5000` directly, so the server must already be running — they don't
start it themselves.

## Developer environment with Claude Code (sbx)

### Python environment inside the sandbox

The `.venv` checked in above is created by and for the host Mac (Homebrew Python) — its interpreter
symlinks point at host paths and won't resolve inside the Linux sandbox, so don't try to activate or
recreate it there (recreating it would also overwrite the host's copy, since sandboxes run in direct
mode against the same working directory).

A venv isn't actually needed inside the sandbox at all — it's already an isolated, disposable
environment, so it's simplest to install straight onto system Python, bypassing Debian's
externally-managed-environment guard:

```bash
python3 -m pip install --break-system-packages gpxpy requests geopandas contextily matplotlib
python3 render_gpx.py
```

The script reads credentials from environment variables (`LANTMATERIET_USERNAME` / `LANTMATERIET_PASSWORD`), but plain `sbx secret set` does **not** expose a literal env var inside the sandbox — it only works for services `sbx` has built-in network-layer support for (e.g. `github`). For a custom service like Lantmäteriet, use `sbx secret set-custom` instead: it sets the env var in the sandbox to a placeholder, and the proxy swaps in the real value only on outbound requests to the given `--host`, so the real credential never enters the sandbox.

Run these on your host, injecting the values from 1Password:

```bash
sbx secret set-custom claude-lantmatariet-gpx --host maps.lantmateriet.se --env LANTMATERIET_USERNAME --value "$(op read 'op://Employee/cjs3l4vfi5uvrfjmf5ap74jko4/username')"
sbx secret set-custom claude-lantmatariet-gpx --host maps.lantmateriet.se --env LANTMATERIET_PASSWORD --value "$(op read 'op://Employee/cjs3l4vfi5uvrfjmf5ap74jko4/password')"
```

If unsure of your sandbox name, run `echo $SANDBOX_VM_ID` inside the sandbox.

`sbx secret set-custom` is an experimental `sbx` feature and its flags may change between releases.

You'll also need to allow outbound access to the API domain, since it's blocked by default:

```bash
sbx policy allow network maps.lantmateriet.se
```

### If the sandbox already existed before you ran `sbx secret set-custom`

`sbx secret set-custom` only auto-injects the placeholder env var into sandboxes created **after**
the secret exists. For a sandbox that was already running, the command's own output tells you the
generated placeholder and says you may need to set it yourself, e.g.:

```
Saved custom secret placeholder "sbx-cs-5PHTUjm5ElN0DeGL" for target "maps.lantmateriet.se" env "LANTMATERIET_USERNAME" ...
You may need to update environment variable LANTMATERIET_USERNAME inside existing sandboxes to "sbx-cs-5PHTUjm5ElN0DeGL" (the placeholder value).
```

Restarting the sandbox does **not** apply this retroactively — you have to set the placeholder
yourself. Placeholders aren't sensitive (that's the point of the mechanism), so it's fine to write
them directly. Inside the sandbox, append them to `/etc/sandbox-persistent.sh` (sourced before every
command) using the exact placeholder strings printed by `sbx secret set-custom`:

```bash
cat >> /etc/sandbox-persistent.sh <<'EOF'
export LANTMATERIET_USERNAME="sbx-cs-5PHTUjm5ElN0DeGL"
export LANTMATERIET_PASSWORD="sbx-cs-8MvRV1H0J2Qz65xN"
EOF
```

### Verifying the setup

Before running the full script, sanity-check that the proxy is actually swapping the placeholder for
the real credential — including inside a base64-encoded `Authorization: Basic` header, not just a
literal bearer token:

```bash
curl -sS -i --max-time 15 -u "${LANTMATERIET_USERNAME}:${LANTMATERIET_PASSWORD}" \
  "https://maps.lantmateriet.se/open/topowebb-ccby/v1/wmts?request=GetCapabilities&version=1.0.0&service=wmts"
```

A `200 OK` with WMTS capabilities XML confirms it worked. A `403` with `Blocked by network policy`
means the `sbx policy allow network` step above hasn't been done (or hasn't propagated yet).
