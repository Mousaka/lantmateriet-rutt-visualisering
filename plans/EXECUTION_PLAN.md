# Execution plan

How to run the 14 plans in `plans/`. One task per plan. **Every task is executed by a fresh
sub-agent** — no agent carries context between plans, so each task below is self-contained and states
everything its agent needs.

Read `00_DEPENDENCY_ORDER.md` first for *why* the order is what it is.

## Rules for every task

1. **One fresh sub-agent per plan.** Never reuse an agent across plans. A plan's entire brief is its
   `.md` file plus the standing rules below.
2. **Same wave = launch together** in a single message with multiple tool calls, so they run
   concurrently. Different wave = strictly sequential; wave N+1 does not start until every task in
   wave N has reported success.
3. **Never edit a file another agent in the same wave owns.** The waves are constructed so this cannot
   happen — the "Files" column below is each agent's exclusive territory for the duration of its wave.
   If an agent finds it needs a file outside its list, it must stop and report rather than edit it.
4. **`README.md` is shared.** Any agent editing it must re-read it immediately before the edit and use
   a targeted section edit — never a whole-file rewrite.
5. **Verify before reporting done.** Each plan has a Verification section; run it. An agent that
   cannot verify reports what it could not check rather than claiming success.
6. **One commit per plan**, message referencing the plan file (e.g. `Restrict permissions on
   credential files (plans/2_...)`). Do not push; do not open a PR unless asked.
7. **Deviations are reported, not absorbed.** If the plan turns out to be wrong about the code, the
   agent implements what is actually correct and says clearly what it changed and why.
8. **Do not implement other plans opportunistically.** Several plans touch adjacent lines and
   explicitly say "coordinate with plan X" — that means *leave it alone*, not *do it too*.

## Standing brief

Prepend to every sub-agent prompt:

> You are implementing exactly one plan from a reviewed batch. Read
> `/Users/kristian/prog/map-proj/lantmatariet-gpx/plans/<PLAN_FILE>` and implement it.
>
> Context you need: this is a Flask app (`webapp.py`) proxying Lantmäteriet WMTS tiles to a Leaflet
> frontend (`static/map.js`), plus a per-athlete Strava OAuth integration (`strava_client.py`), and a
> standalone matplotlib renderer (`render_gpx.py`). It is shared with other people, so multi-user
> correctness matters. The plan was derived from `code_review.md`, which is worth reading for context
> on the finding.
>
> Constraints:
> - Edit ONLY these files: <FILES>. If you need to touch anything else, stop and report why.
> - `README.md`, if in your list, is shared with other agents: re-read it immediately before editing
>   and make a targeted section edit, never a whole-file rewrite.
> - Match the existing code style. The codebase comments the *why*, not the *what* — follow that.
>   Do not add docstrings or comments that restate the code.
> - Run the plan's Verification section. Report actual output, including failures.
> - Commit your work with one commit. Do not push.
> - Do not implement any other plan, even if you notice the problem it addresses.
>
> Report back: what you changed, verification results, and anything in the plan that was wrong about
> the actual code.

## Wave 1 — three agents in parallel

| Task | Plan | Files |
|---|---|---|
| 1a | `1_pin_dependencies.md` | `requirements.txt`, `requirements-dev.txt`, `README.md` |
| 1b | `1_remove_dead_test_import.md` | `test_webapp_tiles.py` |
| 1c | `1_add_subresource_integrity.md` | `static/index.html` |

Task 1c needs network access to `unpkg.com` and `cdnjs.cloudflare.com` to compute and cross-check the
SRI hashes. If the sandbox network policy blocks them, it must report that rather than inventing
hashes — a wrong hash produces a blank map.

Task 1a is the gate for waves 7-9. If it cannot resolve a working dependency set, stop the whole
batch and report.

## Wave 2 — one agent

| Task | Plan | Files |
|---|---|---|
| 2a | `2_secure_credential_file_permissions.md` | `secure_files.py` (new), `webapp.py`, `strava_client.py`, `README.md` |

Alone in its wave because it touches both main modules. Highest-severity finding in the review.

This agent also **rotates `.flask_secret_key`** (deletes it so it regenerates), which invalidates
every existing session cookie. Expected and intended — the old key was world-readable and must be
treated as leaked. Stored Strava tokens survive; visitors reconnect with one OAuth round-trip.

## Wave 3 — one agent

| Task | Plan | Files |
|---|---|---|
| 3a | `3_add_http_timeouts.md` | `webapp.py`, `strava_client.py`, `lantmateriet_tiles.py`, `render_gpx.py` |

Alone: it edits four files, including both that wave 4 needs. Must land before wave 9 — a concurrent
server without timeouts is worse than a serial one.

## Wave 4 — two agents in parallel

| Task | Plan | Files |
|---|---|---|
| 4a | `4_atomic_token_store_writes.md` | `strava_client.py`, `.gitignore` |
| 4b | `4_fix_out_of_range_tile_status.md` | `webapp.py`, `test_webapp_tiles.py` |

Disjoint file sets. 4a must preserve wave 2's `0o600` invariant — `os.replace` carries the temp
file's mode onto the destination, so a permissive temp file would silently undo the permissions fix.
Call this out in 4a's prompt explicitly.

4b needs a running server for its `curl`/Playwright checks.

## Wave 5 — one agent

| Task | Plan | Files |
|---|---|---|
| 5a | `5_harden_activity_detail_error_handling.md` | `strava_client.py` |

Small, but sequenced here because wave 4 owns `strava_client.py`.

## Wave 6 — one agent

| Task | Plan | Files |
|---|---|---|
| 6a | `6_consistent_config_fail_fast.md` | `webapp.py`, `strava_client.py`, `static/map.js`, `render_gpx.py`, `README.md` |

Alone: four source files. Introduces `strava_client.ENABLED`, which wave 8's gate depends on — its
prompt must say that `ENABLED` is a public part of the module interface, not an internal flag, because
a false value both hides the Strava UI and opens the tile gate.

## Wave 7 — three agents in parallel

| Task | Plan | Files |
|---|---|---|
| 7a | `7_pin_oauth_redirect_uri.md` | `webapp.py`, `README.md` |
| 7b | `7_add_network_test_coverage.md` | `test_strava_client.py`, `requirements-dev.txt`, `README.md` |
| 7c | `7_parameterize_render_gpx.md` | `render_gpx.py`, `README.md` |

All three touch `README.md` — rule 4 applies and their prompts must repeat it.

7b must **not** let tests touch the real `.strava_tokens.json`; the plan's fixture repoints
`TOKENS_PATH` at a tmp file. Emphasize this: a careless test run overwrites live credentials.

7b should also do the mutation check the plan asks for (break the retry, confirm the test goes red).
A test that cannot fail is not coverage.

## Wave 8 — one agent

| Task | Plan | Files |
|---|---|---|
| 8a | `8_gate_tile_proxy_access.md` | `webapp.py`, `static/map.js`, `static/index.html`, `test_webapp_tiles.py`, `requirements.txt`, `README.md` |

The largest task in the batch, and the one most likely to need a second pass. It is not just a
`before_request` check — because tiles now require a Strava login, the frontend must stop loading the
tile layer until connected and show an explanatory overlay instead. A first-time visitor currently
gets a grey void and 20 console 403s; fixing that is most of the work.

Its prompt must state the fall-open rule plainly: **when `strava_client.ENABLED` is false the gate is
inactive.** Without that, an unconfigured server serves nobody a map with no path forward.

Consider giving this one a UX review pass (a second fresh agent, read-only, checking the
not-connected and session-expired states in a real browser) before moving to wave 9.

## Wave 9 — one agent

| Task | Plan | Files |
|---|---|---|
| 9a | `9_serve_with_production_wsgi.md` | `webapp.py`, `requirements.txt`, `README.md` |

Last. Two things its prompt must call out:

- `listen="[::]:5000"` with **brackets** — waitress takes a `listen` string, not `host`/`port`, and an
  unbracketed `::` parses wrong. The dual-stack bind is required for `sbx ports --publish`; verify
  with `ss -ltnp | grep 5000` rather than assuming, since waitress may set `IPV6_V6ONLY` where
  Werkzeug did not.
- It must apply the atomic-write pattern to the **tile cache** too (`webapp.py:58-60`). This is the
  change that first makes that race reachable.

## After wave 9

Run the full suite against the final state, and re-run the Strava OAuth flow end to end in a real
browser. Waves 2, 6, 7a, 8 and 9 all modify something in that path, and it is now the only way to see
a map at all.

```bash
# server started WITHOUT STRAVA_CLIENT_ID/SECRET so the tile gate falls open
python3 -m pytest test_strava_client.py -q                      # no server, no browser needed
python3 -m pytest test_webapp_tiles.py -q --browser chromium
python3 -m pyflakes *.py
```

Then a fresh review agent over the accumulated diff (`git diff <batch-start>..HEAD`) — the batch
changes auth, concurrency and file permissions across nine sequential steps, and no single agent saw
all of it.

## Total

14 plans across 9 waves; 14 implementation sub-agents, plus 2 optional review agents (UX after wave 8,
diff review after wave 9).

## Trimming, if the batch is too large

Highest value per unit of risk, in order:

1. **Waves 1-4** — closes every security finding except the tile gate. Natural stopping point.
2. **+ wave 8** (needs 6 for `ENABLED`) — closes the last security finding.
3. **+ waves 3 & 9 together** — the availability fix; each is much weaker alone.
4. **Waves 5, 7** — correctness, diagnosability, test coverage.

`7_parameterize_render_gpx` is the first thing to cut: it is the only plan that fixes nothing
currently wrong.
