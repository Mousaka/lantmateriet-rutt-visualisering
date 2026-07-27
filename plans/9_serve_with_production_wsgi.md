# Plan: Serve concurrent requests properly instead of the single-threaded dev server

**Source:** code_review.md — Security finding #4

## Problem

`webapp.py:172` runs Werkzeug's development server with default settings:

```python
app.run(host="::", port=5000, debug=False)
```

`app.run()` does not pass `threaded=True`, so the dev server handles **one request at a time**.

## Why it matters

A single map pan fires 6-8 concurrent tile requests. With one request in flight at a time, every
visitor's requests queue behind every other visitor's. Combined with the missing timeouts
(`3_add_http_timeouts`), one stalled upstream fetch head-of-line-blocks the entire app for everyone,
indefinitely.

`debug=False` is already the right call — the Werkzeug debugger exposes an interactive console that
is arbitrary remote code execution. But Werkzeug's own documentation is explicit that the dev server
is not for anything beyond local single-user testing, and that is precisely what this app has
outgrown now that it is shared.

Note the ordering dependency: fixing concurrency **without** fixing timeouts first makes things
subtly worse, not better — instead of one blocked queue you get an unbounded pile of threads stuck on
hung sockets. That is why this plan runs last.

## Approach

**Recommended: `waitress`.** Rationale over the alternatives:

- **`waitress`** — pure Python, works identically on macOS (the host) and Linux (the sandbox), no
  compilation, no config file, one dependency. Handles the threading, connection limits and slow
  clients properly.
- **`gunicorn`** — the more conventional production answer, but it is POSIX-fork based and does not
  support Windows; more importantly, multiple *worker processes* actively conflict with this app's
  design in two places worth knowing about:
  - `flask-limiter`'s default `memory://` store is per-process, so per-IP rate limits from
    `8_gate_tile_proxy_access` would be divided by the worker count.
  - `lantmateriet_tiles.get_tile_url()` runs at import (`webapp.py:38`), so every worker makes its own
    startup GetCapabilities request.

  Both are solvable (`--workers 1 --threads N`, or a Redis limiter store), but that is configuration
  to get right for no benefit here. Threads, not processes, is the correct shape for a
  network-IO-bound tile proxy.
- **`threaded=True` on the dev server** — a one-word change and a genuine improvement, but it keeps
  the debugger-adjacent codebase in the serving path and gives no connection limits or slow-client
  protection. Good enough as an interim step if `waitress` cannot be installed; not the destination.

Implementation:

1. Add `waitress~=3.0` to `requirements.txt`.

2. Replace the `__main__` block:

   ```python
   if __name__ == "__main__":
       from waitress import serve

       # host="::" so a "localhost"-resolving client trying ::1 first (Happy
       # Eyeballs) doesn't get connection-reset -- Linux dual-stack sockets
       # accept IPv4 on a "::" listener too, which is what sbx ports needs.
       #
       # waitress rather than app.run(): the dev server is single-request-at-a-
       # time by default, so one slow upstream tile fetch blocks every visitor.
       # threads=8 comfortably covers the 6-8 tile requests a single pan fires.
       serve(app, listen="[::]:5000", threads=8)
   ```

   `listen="[::]:5000"` — note the **brackets**. `waitress` uses `listen` (a host:port string), not
   `host=`/`port=`, and an unbracketed `::` is parsed wrong. This is the single most likely thing to
   get wrong here, and the dual-stack bind matters: without it, `sbx ports --publish` gives IPv6
   clients a connection reset.

   Verify dual-stack actually still works after the switch rather than assuming — `waitress` binds
   differently from Werkzeug and may set `IPV6_V6ONLY` on some platforms. If it does, the fallback is
   `listen="[::]:5000 0.0.0.0:5000"` (waitress accepts multiple space-separated listeners). Check
   with the `ss` command in Verification below.

3. Keep `app.run()` available for actual development, behind a flag, so hot-reload is not lost:

   ```python
   # FLASK_DEV=1 for auto-reload while editing. Never in a shared deployment:
   # use_reloader also implies the app runs in a subprocess, and it's easy to
   # slip debug=True in alongside it -- Werkzeug's debugger is remote code
   # execution.
   if os.environ.get("FLASK_DEV") == "1":
       app.run(host="::", port=5000, debug=False, use_reloader=True, threaded=True)
   else:
       serve(app, listen="[::]:5000", threads=8)
   ```

4. **Confirm thread-safety of the shared state**, since this is the change that first makes
   concurrency real. Audit each piece of module-level mutable state:

   - `tile_url_template`, `auth` (`webapp.py:36-38`) — set once at import, read-only after. Safe.
   - `.tile_cache/proxy/` writes (`webapp.py:58-60`) — **not** currently atomic. Two threads
     requesting the same uncached tile both write the same path; a reader in
     `send_file` can see a partial file. Low-severity (a corrupt PNG, self-healing on the next
     request) but the fix is the same temp-file-plus-`os.replace` pattern
     `4_atomic_token_store_writes` establishes. Apply it here too — it is three lines and this plan is
     what makes the race reachable.
   - `.strava_tokens.json` — covered by `4_atomic_token_store_writes`'s lock. This plan is the reason
     that one matters; verify it landed first.
   - Flask `session` — per-request, no shared state. Safe.

5. Update `README.md`: the run command stays `python3 webapp.py`, but note it now serves via waitress,
   that `FLASK_DEV=1` gives the auto-reloading dev server, and that `threads=8` is the knob if tile
   loading feels serialized.

## Files touched

- `webapp.py` (`__main__` block, atomic tile-cache write)
- `requirements.txt` (`waitress`)
- `README.md`

## Verification

```bash
python3 webapp.py &
# dual-stack bind is intact (the sbx ports requirement)
ss -ltnp | grep 5000        # expect *:5000 or [::]:5000, not 0.0.0.0:5000 alone
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:5000/    # 200 over IPv4
curl -s -o /dev/null -w '%{http_code}\n' 'http://[::1]:5000/'      # 200 over IPv6

# concurrency: 20 parallel uncached tile requests should not serialize
time seq 100 200 | xargs -P 20 -I{} curl -s -o /dev/null http://localhost:5000/tiles/10/540/{}.png

# the whole browser suite must still pass against the new server
python3 -m pytest test_webapp_tiles.py -q --browser chromium
```

Head-of-line-blocking check — the actual point of the plan. Point one tile at a blackholed address
(`http://10.255.255.1/...`), request it, and confirm a *different* tile still serves immediately
instead of waiting for the first to time out.

Also re-run the Strava OAuth flow end to end: this replaces the WSGI server underneath session
handling.

## Clarifications resolved

**Q: Where does this actually run, and is it reachable from outside your machine?**
→ **Localhost / `sbx ports` only.** Confirmed. So everything above stands as written:

- `waitress` on port 5000 with `listen="[::]:5000"`, the `__main__` block stays the deployment path.
- **No `ProxyFix`.** There is nothing in front of the app, so trusting `X-Forwarded-*` would let
  clients forge their own address — strictly worse than today. `8_gate_tile_proxy_access` keys its
  rate limit on `request.remote_addr` for the same reason.
- `SESSION_COOKIE_SECURE=False` (set in `8_gate_tile_proxy_access`) — the app is reached over plain
  http on localhost, where `True` would break login entirely.

Recorded for a future move behind TLS, since these three decisions are the ones that would flip:
`ProxyFix` with an explicit trusted-hop count, `SESSION_COOKIE_SECURE=True`, and a `flask-limiter`
key derived from `X-Forwarded-For`. None of them should be added speculatively now.
