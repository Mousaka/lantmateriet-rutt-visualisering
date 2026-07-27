# Plan: Pin the OAuth `redirect_uri` to configuration instead of the Host header

**Source:** code_review.md — Security finding #6 (first bullet)

## Problem

`webapp.py:70` builds the OAuth redirect target from the incoming request:

```python
redirect_uri = request.url_root.rstrip("/") + "/strava/callback"
```

`request.url_root` derives from the `Host` header, which the client controls. An attacker who can
get a victim to start the flow with an attacker-supplied `Host` header influences where Strava is
asked to send the authorization code.

## Why it matters

**Low exploitability today, and it is worth being precise about why** rather than overstating it:

- Strava enforces an "Authorization Callback Domain" configured on the API application. A
  `redirect_uri` on any other domain is rejected by Strava before the user ever sees a consent
  screen, so this is not currently an open redirect.
- The CSRF `state` handling (`webapp.py:66-91`) is correct — random per session, compared once,
  popped on use — so the classic code-injection variant is also covered.

What remains is a defense-in-depth gap plus a real operational footgun: the app's OAuth behavior
silently depends on how a proxy sets `Host`/`X-Forwarded-Host`. Put the app behind a reverse proxy,
or reach it by IP instead of hostname, and the redirect URI changes shape without anything in the
code changing — which manifests as an OAuth failure with no obvious cause. Pinning it removes both
the (small) security dependency and the (likely) debugging session.

## Approach

1. Read the base URL from configuration, defaulting to the current dev address:

   ```python
   # Pinned rather than derived from request.url_root (i.e. the client-supplied
   # Host header) so the OAuth redirect target cannot vary per request, and so
   # it stays correct behind a reverse proxy.
   PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://localhost:5000").rstrip("/")
   ```

   `http://localhost:5000` is the right default: it matches what the README tells you to open, and it
   matches the `localhost` value the README instructs you to set as Strava's Authorization Callback
   Domain.

2. Use it in `/strava/connect`:

   ```python
   redirect_uri = f"{PUBLIC_BASE_URL}/strava/callback"
   ```

3. Validate it at startup, alongside the other config checks from `6_consistent_config_fail_fast`.
   A malformed value here fails at OAuth time, which is exactly the late failure this plan exists to
   remove:

   ```python
   parsed = urlsplit(PUBLIC_BASE_URL)
   if parsed.scheme not in ("http", "https") or not parsed.netloc:
       raise RuntimeError(f"PUBLIC_BASE_URL must be an absolute http(s) URL, got {PUBLIC_BASE_URL!r}")
   ```

4. Document the coupling in `README.md`: `PUBLIC_BASE_URL`'s host must match the Strava app's
   Authorization Callback Domain, or Strava rejects the flow. This is the single most common cause of
   OAuth setup failure and is worth stating explicitly next to the existing callback-domain note.
   Include the sandbox case — with `sbx ports --publish 8080:5000`, the browser reaches the app at
   `http://localhost:8080`, so `PUBLIC_BASE_URL=http://localhost:8080` even though the server listens
   on 5000. That mismatch is a real trap the current `request.url_root` behavior accidentally papers
   over, so calling it out matters.

5. Do **not** add `werkzeug.middleware.proxy_fix.ProxyFix` as part of this. It is the standard answer
   for "app behind a proxy", but it makes the app trust `X-Forwarded-*` headers, which is a *worse*
   position than today when there is no proxy in front — clients could then forge them. Pinning the
   URL solves this plan's problem without that trade. If a reverse proxy is introduced later,
   `ProxyFix` with an explicit trusted-hop count is the right addition then.

## Optional extra hardening (consider, do not assume)

Flask can reject unexpected `Host` headers outright via `SERVER_NAME`, but that setting also changes
URL generation and routing in ways that break `sbx ports` port-mapped access. Not recommended here —
`PUBLIC_BASE_URL` gets the benefit without the side effects.

## Files touched

- `webapp.py` (`PUBLIC_BASE_URL`, `/strava/connect`, startup validation)
- `README.md` (document the var and its coupling to Strava's callback domain)

## Verification

```bash
# default
LANTMATERIET_USERNAME=u LANTMATERIET_PASSWORD=p python3 webapp.py &
curl -si http://localhost:5000/strava/connect | grep -i location
# -> redirect_uri=http%3A%2F%2Flocalhost%3A5000%2Fstrava%2Fcallback

# a forged Host header must not change it
curl -si -H 'Host: evil.example.com' http://localhost:5000/strava/connect | grep -i location
# -> still localhost:5000

# explicit override is honored
PUBLIC_BASE_URL=http://localhost:8080 python3 webapp.py &
curl -si http://localhost:5000/strava/connect | grep -i location   # -> localhost:8080

# malformed value fails at startup
PUBLIC_BASE_URL=notaurl python3 webapp.py    # -> RuntimeError
```

Then run the real OAuth flow once end to end — this changes the exact string Strava must match, so a
successful round-trip is the only proof that matters.

## Clarifications needed

None. `http://localhost:5000` as the default is the recommended choice and matches the README's
existing instructions; override via `PUBLIC_BASE_URL` for any other deployment.
