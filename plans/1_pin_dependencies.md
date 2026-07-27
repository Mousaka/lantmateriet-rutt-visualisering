# Plan: Pin dependencies in a real manifest

**Source:** code_review.md — "Code quality / correctness" → *No dependency pinning anywhere*

## Problem

There is no `requirements.txt` or `pyproject.toml`. The only install instructions are three
different `pip install` lists scattered through `README.md`:

- `pip install gpxpy requests geopandas contextily matplotlib` (render_gpx.py)
- `pip install flask` (webapp.py)
- `pip install pytest pytest-playwright` (tests)

Nothing records which versions actually work. `contextily` and `geopandas` in particular pin
transitively against `pyproj`/`shapely`/`matplotlib` and break across majors, and
`render_gpx.py` monkey-patches `contextily.tile._fetch_tile` — a private function whose signature
can change in any release without notice.

## Why it matters

- A fresh clone six months from now installs different versions and may not run at all.
- The `contextily` private-API monkey-patch (`render_gpx.py:79-86`) is *silently* version-coupled;
  a pin is the only thing that makes that coupling explicit.
- Several later plans add new dependencies (`waitress`, `requests-mock`, possibly `flask-limiter`).
  They need a manifest to add them to, which is why this plan runs first.

## Approach

1. Capture what currently works. In the environment where the app runs today:

   ```bash
   python3 -m pip freeze > /tmp/freeze.txt
   ```

   Do **not** commit the raw freeze — it contains OS-level noise. Use it as the source of truth for
   versions of the direct dependencies only.

2. Create `requirements.txt` with direct dependencies pinned to compatible-release ranges, split by
   purpose with comments:

   ```
   # Web app
   flask~=3.0
   requests~=2.32

   # Static PNG rendering (render_gpx.py)
   gpxpy~=1.6
   geopandas~=1.0
   contextily~=1.6      # render_gpx.py patches contextily.tile._fetch_tile (private API) -- verify on upgrade
   matplotlib~=3.9
   shapely~=2.0
   mercantile~=1.2
   pyproj~=3.6
   pillow~=11.0
   ```

   Substitute the actual observed majors/minors from step 1 rather than trusting the numbers above.
   Note `mercantile`, `pyproj` and `pillow` are imported directly by `render_gpx.py` (lines 72-74,
   95) even though the README never mentions them — that gap is part of this fix.

3. Create `requirements-dev.txt`:

   ```
   -r requirements.txt
   pytest~=8.3
   pytest-playwright~=0.5
   pyflakes~=3.2
   ```

4. Replace the three ad-hoc `pip install` lines in `README.md` with:

   ```bash
   pip install -r requirements.txt        # app + rendering
   pip install -r requirements-dev.txt    # plus tests and linting
   python3 -m playwright install --with-deps chromium
   ```

   Keep the sandbox-specific `--break-system-packages` note, just pointed at the requirements files.

5. Add `~=` (compatible release), not `==`. Rationale: this is a personal project with no lockfile
   discipline or CI; `==` pins would go stale and force manual bumps for every patch security fix,
   while `~=` still blocks the breaking-major case that actually threatens the monkey-patches. If a
   lockfile is wanted later, `pip-compile` on top of these ranges is the natural next step.

## Files touched

- `requirements.txt` (new)
- `requirements-dev.txt` (new)
- `README.md` (install sections)

## Verification

```bash
python3 -m pip install -r requirements-dev.txt   # resolves with no conflicts
python3 -c "import flask, gpxpy, geopandas, contextily, mercantile, pyproj, PIL"
python3 -m pytest test_strava_client.py -q       # pure-function tests still pass
```

## Clarifications needed

None. `~=` ranges over `==` pins is a judgment call defaulted above with its rationale; reverse it
if reproducibility matters more than upgrade ergonomics.
