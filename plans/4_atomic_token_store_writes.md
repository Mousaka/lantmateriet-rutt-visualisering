# Plan: Make `.strava_tokens.json` writes atomic and serialized

**Source:** code_review.md — Security finding #3

## Problem

`strava_client._save_tokens_for_athlete` (`strava_client.py:130-134`) is a read-modify-write with no
locking and no atomic replace:

```python
def _save_tokens_for_athlete(athlete_id, tokens):
    all_tokens = _load_all_tokens()          # read whole file
    all_tokens[str(athlete_id)] = tokens     # mutate one key
    with open(TOKENS_PATH, "w") as f:        # rewrite whole file, in place
        json.dump(all_tokens, f)
```

Two distinct failure modes:

1. **Lost update.** Athlete A and athlete B both refresh at the same time. Both read the same
   snapshot, both write their own key into it, last writer wins — the other athlete's entry reverts
   to the pre-refresh value.
2. **Torn file.** `open(path, "w")` truncates immediately. A crash, or a reader arriving mid-write,
   sees a truncated file. `_load_all_tokens` does a bare `json.load`, so a `JSONDecodeError`
   propagates out of `is_connected` → uncaught 500 on **every** route for **every** user until the
   file is repaired by hand.

## Why it matters

Failure mode 1 is not merely a stale-value annoyance. Strava rotates the refresh token on every use
and invalidates the old one (correctly handled at `strava_client.py:181-185`). So if a write is lost,
the file keeps a refresh token that Strava has *already invalidated* — that athlete is permanently
locked out and must re-run the whole OAuth consent flow. There is no self-healing path.

Failure mode 2 turns a single unlucky moment into a total outage, because `_load_all_tokens` is on
the hot path of every authenticated route.

Both are near-impossible solo and genuinely likely with concurrent visitors, which is the situation
the app is now in.

## Approach

1. **Atomic replace.** Write a temp file in the same directory (same filesystem, so `os.replace` is
   a true atomic rename), then swap:

   ```python
   import tempfile

   def _write_all_tokens(all_tokens):
       """Atomically replace TOKENS_PATH.

       Temp file in the same directory so os.replace is a same-filesystem
       rename (atomic); a cross-device rename would fall back to a copy and
       lose the atomicity that is the whole point. os.replace preserves the
       temp file's mode, so it must be created 0o600 -- see secure_files.
       """
       fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(TOKENS_PATH), prefix=".strava_tokens.", suffix=".tmp")
       try:
           with os.fdopen(fd, "w") as f:
               json.dump(all_tokens, f)
               f.flush()
               os.fsync(f.fileno())     # durability: rename of unflushed data can survive as an empty file
           os.chmod(tmp_path, 0o600)
           os.replace(tmp_path, TOKENS_PATH)
       except BaseException:
           # Leave no stray .tmp files behind on failure, including on KeyboardInterrupt.
           if os.path.exists(tmp_path):
               os.unlink(tmp_path)
           raise
   ```

   `tempfile.mkstemp` already creates at `0o600`, but the explicit `os.chmod` documents the intent
   and survives someone swapping the temp mechanism later. This depends on
   `2_secure_credential_file_permissions` having established that invariant — `os.replace` carries
   the *temp* file's mode onto the destination, so the permissions fix would be silently undone here
   if the temp file were created permissively.

   Prefix the temp file with `.strava_tokens.` so `.gitignore`'s existing `.strava_tokens.json` entry
   does not cover it — add `.strava_tokens.*.tmp` to `.gitignore` explicitly.

2. **Serialize the read-modify-write.** An atomic write alone fixes the torn file but *not* the lost
   update — two atomic writes still clobber each other. Take an exclusive `fcntl.flock` around the
   whole read-modify-write:

   ```python
   import fcntl
   from contextlib import contextmanager

   LOCK_PATH = TOKENS_PATH + ".lock"

   @contextmanager
   def _token_store_lock():
       """Serialize read-modify-write cycles on the token store.

       A separate lock file, not TOKENS_PATH itself: the atomic-replace in
       _write_all_tokens swaps the inode out from under any lock held on the
       data file, so a lock on TOKENS_PATH would protect nothing after the
       first write.
       """
       with open(LOCK_PATH, "a") as lock:
           fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
           try:
               yield
           finally:
               fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
   ```

   The separate-lock-file detail is the easy thing to get wrong here, hence the comment.

   `fcntl` is POSIX-only — fine for macOS and Linux, which is everything this project targets. If
   Windows support is ever needed, `portalocker` is the drop-in; note it in a comment rather than
   adding the dependency now.

3. **Wire it up:**

   ```python
   def _save_tokens_for_athlete(athlete_id, tokens):
       with _token_store_lock():
           all_tokens = _load_all_tokens()
           all_tokens[str(athlete_id)] = tokens
           _write_all_tokens(all_tokens)
   ```

   Readers (`_load_all_tokens` via `is_connected` / `get_valid_access_token`) do **not** need the
   lock — with atomic replace, a reader either sees the whole old file or the whole new one, never a
   torn one. Leaving reads lock-free keeps the hot path cheap. Add a comment saying so, since the
   asymmetry looks like an oversight otherwise.

4. **Harden `_load_all_tokens` anyway.** Defense in depth against a file already corrupted by the
   old code path, or hand-edited:

   ```python
   def _load_all_tokens():
       if not os.path.exists(TOKENS_PATH):
           return {}
       os.chmod(TOKENS_PATH, 0o600)   # repair pre-hardening installs
       try:
           with open(TOKENS_PATH, "r") as f:
               return json.load(f)
       except json.JSONDecodeError:
           # A corrupt store must not 500 every route. Treat as "nobody is
           # connected" -- visitors re-authorize, which is recoverable, unlike
           # a hard failure on every request.
           return {}
       ```

   Consider logging that case loudly (`print` to stderr is consistent with the app's existing
   `print` at `webapp.py:39`) so it does not fail silently.

5. **Note the remaining race.** Two *concurrent refreshes for the same athlete* still both hit
   Strava's token endpoint; the second one presents a refresh token the first just rotated away, and
   Strava rejects it. The lock makes the file consistent, not the upstream calls idempotent. This is
   acceptable and rare (`_authorized_get` only refreshes on a 401, and the caller retries), but write
   it down as a comment so nobody assumes the lock covers more than it does. The fix, if it ever
   bites, is to re-read the store inside the lock and skip the refresh if another worker already
   rotated it — out of scope here.

## Files touched

- `strava_client.py`
- `.gitignore` (temp/lock file patterns)

## Verification

```bash
python3 -m pytest test_strava_client.py -q
```

Concurrency check — hammer the writer from many threads and confirm nothing is lost:

```python
# scratch script
import threading, json, strava_client
def w(i):
    for _ in range(50):
        strava_client._save_tokens_for_athlete(i, {"access_token": f"a{i}", "refresh_token": f"r{i}", "expires_at": 0})
ts = [threading.Thread(target=w, args=(i,)) for i in range(10)]
[t.start() for t in ts]; [t.join() for t in ts]
d = json.load(open(strava_client.TOKENS_PATH))
assert len(d) == 10, d                      # no lost athletes
assert all(d[str(i)]["access_token"] == f"a{i}" for i in range(10))
```

Run the same loop under `kill -9` mid-flight a few times and confirm the file is always valid JSON
and no `.tmp` files accumulate.

## Clarifications needed

None.
