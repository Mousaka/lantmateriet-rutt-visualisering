# Plan: Restrict permissions on `.flask_secret_key` and `.strava_tokens.json`

**Source:** code_review.md — Security finding #2 (*the most serious finding in the review*)

## Problem

Two files holding live credentials are written with a bare `open(path, "w")`, so they land at
`0o666 & ~umask` — typically `0o644`, world-readable:

- `webapp.py:25-26` writes `.flask_secret_key` (the Flask session-signing key).
- `strava_client.py:133-134` writes `.strava_tokens.json` (**every** visitor's Strava access and
  refresh tokens, in plaintext, in one file).

## Why it matters

The secret key is the worse of the two, and the escalation chain is short:

1. Any local read of `.flask_secret_key` gives an attacker the session-signing key.
2. With it they can forge a cookie containing `strava_athlete_id: <any id>`.
3. Strava athlete IDs are small, public, roughly sequential integers — no guessing needed.
4. `webapp.py:109`/`:126`/`:139` trust that ID directly and hand back *that athlete's* private
   activity data using the tokens the server already holds.

So a file-read escalates to impersonation of any athlete who ever connected. The token file is the
second half of the same blast radius: one read exposes every visitor's tokens at once, not just the
operator's.

The current on-disk files are *already* world-readable, so fixing the write path alone is not
enough — see step 3.

## Approach

1. Add a small shared helper rather than duplicating the mode dance in two modules. Put it in a new
   `secure_files.py` so both `webapp.py` and `strava_client.py` can use it without either importing
   the other (`webapp.py` already imports `strava_client`, not the reverse — keep it that way):

   ```python
   import os

   def open_private(path, mode="w"):
       """Open `path` for writing with 0o600 from the moment it exists.

       os.open with the mode argument sets permissions at creation time, so the
       file is never briefly world-readable the way chmod-after-write leaves it.
       O_TRUNC because callers rewrite the whole file.
       """
       fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
       return os.fdopen(fd, mode)
   ```

   Prefer `os.open(..., 0o600)` over `open()` + `os.chmod()`: the latter leaves a window where the
   file exists with permissive bits, and on a shared host that window is enough.

   Note `os.open`'s mode is masked by the process umask, and it does **not** re-tighten an existing
   file's mode. So also `os.chmod(path, 0o600)` after writing — belt and braces, and it repairs a
   file that already exists with bad bits.

2. Use it at both write sites:

   ```python
   # webapp.py
   with open_private(SECRET_KEY_PATH) as f:
       f.write(key)
   os.chmod(SECRET_KEY_PATH, 0o600)
   ```

   ```python
   # strava_client.py
   with open_private(TOKENS_PATH) as f:
       json.dump(all_tokens, f)
   os.chmod(TOKENS_PATH, 0o600)
   ```

   `4_atomic_token_store_writes` later replaces the `strava_client.py` write with a temp-file +
   `os.replace` sequence — it must create the *temp* file with `open_private` too, since `os.replace`
   preserves the source file's mode. Leave a comment in `_save_tokens_for_athlete` saying so.

3. Repair the existing files, and rotate the secret key. On startup, `_get_or_create_secret_key`
   currently returns an existing key unchanged; add a mode check so long-running installs get fixed
   without manual intervention:

   ```python
   def _get_or_create_secret_key():
       if os.path.exists(SECRET_KEY_PATH):
           os.chmod(SECRET_KEY_PATH, 0o600)   # repair installs created before this was enforced
           with open(SECRET_KEY_PATH, "r") as f:
               return f.read().strip()
       ...
   ```

   Apply the same one-liner in `_load_all_tokens`, guarded by the existing `os.path.exists` check.

   Separately, **rotate** the current `.flask_secret_key` by hand once, since it has been sitting
   world-readable and must be treated as leaked:

   ```bash
   rm .flask_secret_key    # regenerated on next start
   ```

   Cost is that every existing session cookie becomes invalid and visitors re-click "Connect to
   Strava" — cheap, and correct given the file may have been read. Stored tokens in
   `.strava_tokens.json` survive rotation (they're keyed by athlete ID, not by session), so
   reconnecting is a single OAuth round-trip with `approval_prompt=auto` and no re-consent screen.

4. Add a `README.md` note under the Strava section: both dotfiles are secrets, are gitignored, are
   kept `0o600`, and `.flask_secret_key` should be deleted (rotated) if the host is ever suspected
   compromised.

## What this plan does *not* fix

Encryption at rest for `.strava_tokens.json` is out of scope. `0o600` plus a trusted single-operator
host is the proportionate control here; a keyring or an encrypted store only moves the problem to
where the encryption key lives, which for an always-on server is the same disk. Worth revisiting
only if the app ever runs somewhere with untrusted co-tenants.

## Files touched

- `secure_files.py` (new)
- `webapp.py` (`_get_or_create_secret_key`)
- `strava_client.py` (`_save_tokens_for_athlete`, `_load_all_tokens`)
- `README.md` (secrets note)

## Verification

```bash
rm -f .flask_secret_key .strava_tokens.json
LANTMATERIET_USERNAME=... LANTMATERIET_PASSWORD=... python3 webapp.py &
stat -c '%a %n' .flask_secret_key          # -> 600 .flask_secret_key
# connect a Strava account through the UI, then:
stat -c '%a %n' .strava_tokens.json        # -> 600 .strava_tokens.json

# repair path: make one permissive, restart, confirm it is tightened
chmod 644 .flask_secret_key && stat -c '%a' .flask_secret_key   # 644
# restart the server
stat -c '%a' .flask_secret_key                                   # 600
```

On macOS use `stat -f '%Lp %N'` instead of `stat -c`.

## Clarifications needed

None. Rotating the current key (accepting that everyone reconnects once) is the recommended default
and is assumed above; skip step 3's `rm` if losing active sessions is unacceptable right now, but
then treat the old key as known-compromised.
