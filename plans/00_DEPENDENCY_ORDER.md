# Dependency order

14 plans, derived from `code_review.md`. The numeric prefix is the wave — **same number means safely
parallel**, higher number means it must wait for every lower number to finish.

Two independent constraints produced this order:

1. **Real dependencies** — plan B cannot be correct until plan A has landed.
2. **File-conflict avoidance** — two plans in the same wave never edit the same source file, so
   parallel sub-agents cannot clobber each other. (`README.md` is the one exception; see the rule at
   the bottom.)

## Waves

| Wave | Plan | Files owned | Why here |
|---|---|---|---|
| 1 | `1_pin_dependencies` | `requirements*.txt` | Foundation: waves 7, 8, 9 add dependencies and need a manifest to add them to |
| 1 | `1_remove_dead_test_import` | `test_webapp_tiles.py` | One-line cleanup; lands before waves 4/8 touch this file |
| 1 | `1_add_subresource_integrity` | `static/index.html` | Fully independent of everything else |
| 2 | `2_secure_credential_file_permissions` | `secure_files.py`, `webapp.py`, `strava_client.py` | Highest-severity finding. Establishes the `0o600` invariant that wave 4's atomic write must preserve |
| 3 | `3_add_http_timeouts` | `webapp.py`, `strava_client.py`, `lantmateriet_tiles.py`, `render_gpx.py` | Must precede wave 9 — making the server concurrent *before* fixing timeouts trades one blocked queue for an unbounded pile of hung threads |
| 4 | `4_atomic_token_store_writes` | `strava_client.py`, `.gitignore` | Needs wave 2's mode invariant (`os.replace` carries the temp file's permissions onto the destination) |
| 4 | `4_fix_out_of_range_tile_status` | `webapp.py`, `test_webapp_tiles.py` | Restructures the same tile block wave 3 wrapped in try/except; must build on it, not race it |
| 5 | `5_harden_activity_detail_error_handling` | `strava_client.py` | After wave 4 vacates `strava_client.py` |
| 6 | `6_consistent_config_fail_fast` | `webapp.py`, `strava_client.py`, `static/map.js`, `render_gpx.py` | Touches four files at once, so it gets a wave to itself. Introduces `strava_client.ENABLED` and the startup-validation hook that waves 7 and 8 both build on |
| 7 | `7_pin_oauth_redirect_uri` | `webapp.py` | Adds its validation to wave 6's startup checks. Now higher-stakes than the review implied: OAuth is the front door, so a wrong `redirect_uri` means nobody sees a map |
| 7 | `7_add_network_test_coverage` | `test_strava_client.py`, `requirements-dev.txt` | Tests behavior introduced by waves 3 and 5 — writing it earlier would test code that does not exist yet |
| 7 | `7_parameterize_render_gpx` | `render_gpx.py` | Lowest priority (enabling work, not a current defect). After waves 3 and 6, which both edit this file |
| 8 | `8_gate_tile_proxy_access` | `webapp.py`, `static/map.js`, `test_webapp_tiles.py`, `requirements.txt` | Needs `strava_client.ENABLED` from wave 6 for its fall-open rule, wave 4's settled tile route, and wave 1's manifest for `flask-limiter` |
| 9 | `9_serve_with_production_wsgi` | `webapp.py`, `requirements.txt` | Last: it changes how the app is started and how everything above is exercised. Depends on waves 1, 3, 4 |

## The critical path

```
1_pin_dependencies
  └─ 2_secure_credential_file_permissions
       └─ 3_add_http_timeouts
            ├─ 4_atomic_token_store_writes
            └─ 4_fix_out_of_range_tile_status
                 └─ 5_harden_activity_detail_error_handling
                      └─ 6_consistent_config_fail_fast
                           └─ 7_pin_oauth_redirect_uri
                              7_add_network_test_coverage
                              7_parameterize_render_gpx
                                └─ 8_gate_tile_proxy_access
                                     └─ 9_serve_with_production_wsgi
```

Nine sequential steps for 14 plans. Waves 1, 4 and 7 carry the parallelism.

## What the product decisions changed

The confirmed answers moved two plans:

- **Tiles are gated behind a Strava login** (not a shared password). That makes the gate depend on
  `strava_client.ENABLED` from `6_consistent_config_fail_fast`, so it moved from wave 5 to **wave 8**.
  It also grew a substantial frontend piece — the tile layer must not load until connected, with an
  explanatory overlay in its place — which is now the largest part of that plan.
- **Strava stays optional** (server starts with the feature disabled). Combined with the above, an
  unconfigured server could satisfy no gate at all, so the gate **falls open when
  `ENABLED` is false**. That coupling is documented in both plans; it is the one place where the two
  answers pull against each other.
- `9_serve_with_production_wsgi` shifted from 8 to 9 as a result.

Localhost-only deployment settled three things that would otherwise have been guesses:
`SESSION_COOKIE_SECURE=False`, no `ProxyFix`, and rate limiting keyed on `request.remote_addr`.

## Severity vs. order

Order is driven by dependencies, not severity, so the two do not match. Severity ranking from the
review, for reference if you want to stop partway:

1. `2_secure_credential_file_permissions` — the review's most serious finding (leaked signing key →
   forge a session → read any athlete's private Strava data)
2. `8_gate_tile_proxy_access` — unauthenticated credential/quota abuse
3. `3_add_http_timeouts` + `9_serve_with_production_wsgi` — availability; each is much weaker without
   the other
4. `4_atomic_token_store_writes` — data loss that locks an athlete out permanently
5. Everything else — correctness, diagnosability, hygiene

Note the tension: the second-most-severe finding is now in wave 8, because the chosen gate depends on
config work in wave 6. If you want it sooner, waves 5-7 are all independent of the gate and could be
deferred *after* it — but then `ENABLED` has to be introduced by the gate plan itself.

**Stopping after wave 4 closes every security finding except the tile gate.**

## Rule for parallel execution: `README.md`

Eight of the 14 plans add a `README.md` section, so README cannot partition by wave without
serializing almost everything. The sections are disjoint, so the conflict is mechanical, not
semantic. Rule for any sub-agent: **re-read `README.md` immediately before editing it, and use a
targeted section edit — never a whole-file rewrite.**

No other file is shared within a wave.
