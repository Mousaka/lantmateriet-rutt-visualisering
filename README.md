# lantmateriet-gpx

Renders a GPX route on a Lantmäteriet topographic map and saves it as a PNG.

See [`ubiquitous_language.md`](ubiquitous_language.md) for definitions of the domain terms
(tile gate, athlete ID, WMTS, etc.) used throughout this README and the codebase.

## Setup

```bash
python -m venv .venv
pip install -r requirements.txt
```

## Running

Activate the virtual environment first, then run the script, passing the GPX file to render:

```bash
source .venv/bin/activate
python render_gpx.py Helags__Lunndörren.gpx
```

Output defaults to the input's name with a `.png` extension (e.g. `Helags__Lunndörren.png`), plus a
lossless `.webp` copy alongside it. Use `-o` to pick a different output path, `-z` to change the
WMTS zoom level, or `--no-webp` to skip the (slow, on a large image) WebP re-encode. See
`python render_gpx.py --help` for the full list of options.

## Interactive web viewer

`webapp.py` serves a pannable/zoomable map (Leaflet) of the same Lantmäteriet topo basemap, with
the GPX route drawn as an overlay. It proxies tile requests server-side so the Lantmäteriet
credentials never reach the browser.

```bash
pip install -r requirements.txt
LANTMATERIET_USERNAME=... LANTMATERIET_PASSWORD=... python webapp.py
```

Then open http://localhost:5001/ in a browser. Fetched tiles are cached on disk under
`.tile_cache/proxy/`.

(Server listens on 5001 by default, *not* 5000: on macOS, AirPlay Receiver squats on 5000, which
either blocks the bind outright or causes confusing conflicts. The port lives in `webapp.py`'s
`__main__` block if you need to move it.)

`python webapp.py` serves through `waitress` (a production-grade WSGI server), not Flask's own dev
server — the dev server handles one request at a time by default, and a single map pan fires 6-8
concurrent tile requests, so every visitor would queue behind every other visitor. `threads=8` is
the knob in `webapp.py`'s `__main__` block if tile loading ever feels serialized again. For actual
development, `FLASK_DEV=1 python webapp.py` switches to Flask's auto-reloading dev server instead —
convenient for editing, but never use it for anything actually shared, since its debugger is
arbitrary remote code execution.

Since the app is shared with other people, `/tiles` requires a connected Strava session whenever
Strava is configured (see "Strava integration" below) — otherwise anyone with the URL could walk
every tile in Sweden on these Lantmäteriet credentials with no rate limit and no visibility into who
was doing it. A first-time visitor sees an overlay explaining this with a Connect button, instead of
a blank map. If Strava isn't configured at all, the gate falls open and tiles are served to everyone,
since a gate nobody can pass is a broken app, not a secure one — the server prints which mode is
active on startup. Uncached tile fetches are logged to stderr (athlete ID, remote address, z/x/y,
upstream status), and `/tiles` is rate-limited per IP (240 requests/minute) regardless of login state.

### Exposing the server from inside a Claude Code sandbox

The server binds an explicit IPv6 *and* IPv4 wildcard listener on port 5001 (see the
`waitress.serve(...)` call in `webapp.py`'s `__main__` block), which is required for `sbx ports
--publish` to work correctly. To reach it from your host browser, publish the port from the host,
mapping host port 8080 to the sandbox's 5001:

```bash
sbx ports <sandbox-name> --publish 8080:5001/tcp
```

Then open http://localhost:8080/ on the host. Substitute `<sandbox-name>` with `$SANDBOX_VM_ID`
(run `echo $SANDBOX_VM_ID` inside the sandbox to find it).

If you publish a different host port instead, set `PUBLIC_BASE_URL` to match — see "Strava
integration" below; the two must agree or the OAuth callback lands on the wrong address.

## Strava integration

A "Strava" button in the map's top-right corner lets each visitor connect *their own* Strava account
and then draw one of their activities on the map (in Strava orange, alongside the GPX route in red).

Each browser session goes through the real OAuth consent flow and gets its own Strava athlete ID,
stored in a signed session cookie; the server keeps a separate access/refresh token pair per athlete
ID in `.strava_tokens.json` (gitignored). Two different people using the app in two different
browsers each authorize and see only their own activities — nobody can pull another user's private
activity just by guessing an ID.

`.strava_tokens.json` and `.flask_secret_key` (the session-cookie signing key) are both gitignored
secrets kept at `0o600` on disk — the app tightens their permissions itself on every start, so a
world-readable file left by an older version gets repaired automatically. Whoever holds
`.flask_secret_key` can forge a session cookie claiming any athlete ID, so if the host is ever
suspected compromised, delete it (`rm .flask_secret_key`) to force a fresh key on next start; every
visitor's session cookie becomes invalid and they just reconnect, but their stored Strava tokens in
`.strava_tokens.json` are unaffected since those are keyed by athlete ID, not by session.

You'll need a Strava API application (create one at https://www.strava.com/settings/api) with its
**Authorization Callback Domain** set to `localhost`, plus these env vars:

```bash
STRAVA_CLIENT_ID=...
STRAVA_CLIENT_SECRET=...
python webapp.py
```

`STRAVA_CLIENT_ID` isn't sensitive (it's part of the public OAuth authorize URL sent to the browser).
`STRAVA_CLIENT_SECRET` is sensitive and is only ever used server-side to exchange/refresh tokens.

Unlike `LANTMATERIET_USERNAME`/`LANTMATERIET_PASSWORD` (required — the server won't start without
them), both Strava vars are optional: leave both unset and the map still works, just with the Strava
button hidden *and the tile gate open* (see "Interactive web viewer" above) — an unconfigured server
has no way for anyone to log in, so it serves tiles to everyone instead of to no one. Setting only one
of the two is always a mistake, though, so the server refuses to start in that case rather than fail
on the first click.

`PUBLIC_BASE_URL` (default `http://localhost:8080`, matching the host port published via `sbx
ports`, not the 5001 the server itself listens on) is the base URL the server puts in the OAuth
`redirect_uri` it sends to Strava — pinned to this config value rather than read from the request's
`Host` header, so it can't be influenced by a client and stays correct behind a reverse proxy. Its
host must match the Authorization Callback Domain above, or Strava rejects the flow before the
consent screen even loads; a mismatch here is the single most common cause of OAuth setup failure.
Override it whenever the browser reaches the app under a different host/port than the default — which
includes plain local runs, where the browser hits the listener directly and
`PUBLIC_BASE_URL=http://localhost:5001` is required. Same story behind a reverse proxy, or in a
sandbox published with `sbx ports --publish 9000:5001`, where the browser sees
`http://localhost:9000` even though the server itself listens on 5001, so
`PUBLIC_BASE_URL=http://localhost:9000` is required.

### Setting up Strava secrets in a Claude Code sandbox

Same `sbx secret set-custom` pattern as the Lantmäteriet credentials above, since
`STRAVA_CLIENT_SECRET` is sensitive and both the OAuth token endpoint and the activity API live on
`www.strava.com`:

```bash
sbx secret set-custom claude-lantmateriet-gpx --host www.strava.com --env STRAVA_CLIENT_SECRET --value "$(op read 'op://...')"
sbx policy allow network www.strava.com
```

`STRAVA_CLIENT_ID` isn't sensitive, so it can just be exported directly:

```bash
echo 'export STRAVA_CLIENT_ID="..."' >> /etc/sandbox-persistent.sh
```

If the sandbox already existed before the secrets above were created, apply the same manual
`/etc/sandbox-persistent.sh` placeholder fix described in "If the sandbox already existed" below.

**Gotcha:** unlike the Lantmäteriet credentials (sent as an HTTP Basic Auth header), Strava's OAuth
token endpoint takes `client_id`/`client_secret` as POST body fields. In practice, the sandbox proxy
does not substitute the real value for a placeholder that only appears in a request body — even
though `sbx secret set-custom` is documented to support exactly this case ("the secret rides in a
request body"). Confirmed by sending a deliberately-bogus `refresh_token` alongside the placeholder
`client_secret`: Strava still rejected the *application* (not the token), proving the real secret
never reached it. If `/strava/callback` 500s inside a sandbox with a real `client_secret` set via
`sbx secret set-custom`, this is almost certainly why — the fix is to export the real
`STRAVA_CLIENT_SECRET` value directly in `/etc/sandbox-persistent.sh` (bypassing the placeholder
mechanism) for testing, rather than assuming the credential itself is wrong.

## Tests

Tests use `pytest` with `pytest-playwright` to drive a real browser against the running server.

```bash
python3 -m pip install --break-system-packages -r requirements-dev.txt
python3 -m playwright install --with-deps chromium
```

Start the server in one terminal **with `STRAVA_CLIENT_ID`/`STRAVA_CLIENT_SECRET` left unset**
(`LANTMATERIET_USERNAME=... LANTMATERIET_PASSWORD=... python webapp.py`), so the tile gate falls
open and the map-behavior tests below don't need to carry auth setup. If Strava vars happen to be
set in your shell, unset them for this server (`env -u STRAVA_CLIENT_ID -u STRAVA_CLIENT_SECRET
...`) — otherwise every test in this file fails with no obvious explanation, since they all load the
page and assert on tile behavior without a Strava session. Then in another terminal:

```bash
python3 -m pytest test_webapp_tiles.py -v --browser chromium
```

The tests hit `http://localhost:5001` directly (override with `TEST_BASE_URL`), so the server must
already be running — they don't start it themselves.

Two tests (marked `@pytest.mark.gated`) cover the tile gate itself and need the *opposite* server
configuration — `STRAVA_CLIENT_ID`/`STRAVA_CLIENT_SECRET` set, and no session. They're skipped by
default; run them against a separately-started, Strava-configured server with:

```bash
RUN_GATED_TILE_TESTS=1 python3 -m pytest test_webapp_tiles.py -v --browser chromium -k gated
```

`test_strava_client.py`, by contrast, needs neither a running server nor a browser — it covers
`strava_client.py`'s pure functions plus its network-calling paths (`requests-mock`'d), so it runs
standalone:

```bash
python3 -m pytest test_strava_client.py -q
```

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
python3 -m pip install --break-system-packages -r requirements.txt
python3 render_gpx.py
```

The script reads credentials from environment variables (`LANTMATERIET_USERNAME` / `LANTMATERIET_PASSWORD`), but plain `sbx secret set` does **not** expose a literal env var inside the sandbox — it only works for services `sbx` has built-in network-layer support for (e.g. `github`). For a custom service like Lantmäteriet, use `sbx secret set-custom` instead: it sets the env var in the sandbox to a placeholder, and the proxy swaps in the real value only on outbound requests to the given `--host`, so the real credential never enters the sandbox.

Run these on your host, injecting the values from 1Password:

```bash
sbx secret set-custom claude-lantmateriet-gpx --host maps.lantmateriet.se --env LANTMATERIET_USERNAME --value "$(op read 'op://Employee/cjs3l4vfi5uvrfjmf5ap74jko4/username')"
sbx secret set-custom claude-lantmateriet-gpx --host maps.lantmateriet.se --env LANTMATERIET_PASSWORD --value "$(op read 'op://Employee/cjs3l4vfi5uvrfjmf5ap74jko4/password')"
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

## License

[PolyForm Noncommercial License 1.0.0](LICENSE.md) — free to use, modify, and share for
noncommercial purposes; commercial use requires a separate license from the author.
