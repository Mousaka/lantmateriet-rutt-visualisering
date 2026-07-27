# Plan: Add Subresource Integrity to the Leaflet CDN tags

**Source:** code_review.md — Security finding #6 (second bullet)

## Problem

`static/index.html:7,15` load Leaflet from `unpkg.com` with a pinned version but no `integrity`
attribute:

```html
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
```

A version pin proves *which package* was requested, not *what bytes came back*.

## Why it matters

This page holds an authenticated session. `map.js` fetches `/strava/activity`,
`/strava/activities` and `/strava/activities_in_area` with the session cookie attached, so arbitrary
JS injected into the page can read the visitor's private Strava activity data and exfiltrate it. A
compromised or hijacked CDN — or a mis-resolved DNS answer for `unpkg.com` — is the whole attack.

SRI turns that into a hard failure: the browser refuses to execute a script whose hash does not
match.

## Approach

1. Get the real hashes. Do **not** copy them from a blog post or from memory — compute them from the
   bytes the page actually loads:

   ```bash
   for f in leaflet.js leaflet.css; do
     printf '%s: sha384-' "$f"
     curl -sS "https://unpkg.com/leaflet@1.9.4/dist/$f" | openssl dgst -sha384 -binary | openssl base64 -A
     echo
   done
   ```

   Cross-check against a second source before trusting them — `https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.js`
   serves the same release, so identical hashes from two independent CDNs is decent evidence the
   bytes are the genuine ones. (If they differ, stop and investigate rather than picking one.)

2. Apply both attributes. `crossorigin="anonymous"` is **required**, not optional — without it the
   browser makes a non-CORS request, cannot read the response to hash it, and blocks the resource:

   ```html
   <link rel="stylesheet"
         href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
         integrity="sha384-<css-hash>"
         crossorigin="anonymous" />
   ...
   <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
           integrity="sha384-<js-hash>"
           crossorigin="anonymous"></script>
   ```

3. Add a short comment above them noting that the hashes are tied to `1.9.4` and must be recomputed
   on any version bump — a silent blank map is the failure mode otherwise, and it is not obvious.

## Alternative worth considering

Vendoring `leaflet.js` and `leaflet.css` into `static/vendor/` removes the CDN from the trust chain
*and* the availability chain (the app currently does not work offline, or if unpkg is down). It costs
~150KB in the repo and a manual step to upgrade.

Recommendation: **SRI now** — it is a two-line change that closes the security gap this finding is
about. Vendoring is a separate, larger decision about offline capability and is not needed to fix
this. Worth revisiting if the app is ever deployed somewhere with restricted outbound access — note
that the sandbox's default-deny network policy means `unpkg.com` must be explicitly allowed there
already.

## Files touched

- `static/index.html`

## Verification

1. Load the page — the map must render, with no console message about a blocked resource.
2. Confirm SRI is actually being enforced (a typo in the hash is otherwise indistinguishable from
   success only in the failing direction, so test the failing direction):

   ```bash
   # temporarily corrupt one character of the js hash, reload
   # expect a console error: "Failed to find a valid digest in the 'integrity' attribute"
   # and a blank/broken map -- then restore the correct hash
   ```

3. `python3 -m pytest test_webapp_tiles.py -q --browser chromium` — every test in that file depends
   on Leaflet loading (`map.getZoom()` etc.), so a wrong hash fails the whole file loudly. This is
   the cheapest regression guard and needs no new test.

## Clarifications needed

None. SRI-over-vendoring is a judgment call defaulted above with rationale.
