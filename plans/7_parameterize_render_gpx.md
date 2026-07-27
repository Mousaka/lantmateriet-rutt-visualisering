# Plan: Give `render_gpx.py` a CLI instead of hardcoded paths

**Source:** code_review.md — "render_gpx.py"

## Problem

`render_gpx.py` is a straight-line script with everything hardcoded:

- Input: `'Helags__Lunndörren.gpx'` (`render_gpx.py:31`)
- Outputs: `'gpx_kartsegment.png'` and `'gpx_kartsegment.webp'` (`:92`, `:96`)
- `ZOOM = 15`, `TARGET_LONG_EDGE_PX = 7200`, `DPI = 300`, 20% margin — all module constants
- All work at import time, so nothing is importable or testable

The review is explicit that this is *fine as-is* for a personal one-off script and is flagged only
because rendering is planned to become a first-class webapp feature, reducing the Strava dependency.

## Why it matters

It is not a defect today — treat it as enabling work, and keep the scope honest. The specific thing
blocking the webapp feature is that there is no callable function: every path, parameter and side
effect is baked into module-level statements, so the webapp cannot reuse any of it without a
subprocess.

## Approach

**Scope: add a CLI and extract a callable function. Do not wire it into the webapp** — that is a
separate feature with its own product questions (see clarifications).

1. **Extract a function**, leaving behavior identical:

   ```python
   def render_gpx(
       gpx_path,
       output_path=None,
       zoom=DEFAULT_ZOOM,
       long_edge_px=DEFAULT_LONG_EDGE_PX,
       dpi=DEFAULT_DPI,
       margin_fraction=DEFAULT_MARGIN_FRACTION,
       line_color="red",
       line_width=3,
       also_webp=True,
       progress=None,
   ):
       """Render `gpx_path` over a Lantmäteriet topo basemap. Returns written paths."""
   ```

   Default `output_path` to the input's stem: `Helags__Lunndörren.gpx` → `Helags__Lunndörren.png`.
   Better than today's fixed `gpx_kartsegment.png`, which silently overwrites the previous render
   whenever you switch files — a real (if minor) data-loss bug that parameterization fixes for free.

2. **`argparse` CLI** under `if __name__ == "__main__":`

   ```
   usage: render_gpx.py [-h] [-o OUTPUT] [-z ZOOM] [--long-edge PX] [--dpi DPI]
                        [--margin FRACTION] [--no-webp] gpx
   ```

   Keep every current default identical so an existing invocation behaves the same apart from the
   output filename. Note the `--no-webp` flag: the lossless WebP re-encode at `:96` with `method=6`
   is slow on a 7200px image, and is pure overhead when you only want the PNG.

3. **Validate inputs before doing 30 seconds of tile fetching:**

   - `gpx_path` exists and parses — `gpxpy.parse` raises `GPXException` on malformed XML; catch it and
     exit with a clear message rather than a traceback.
   - **The GPX contains at least one point.** `LineString(points)` on an empty or single-point list
     raises deep inside `shapely` with an unhelpful message. `gpx.tracks` also misses routes and
     waypoints — a GPX with only `<rte>` elements yields zero points today and fails confusingly.
     Consider also walking `gpx.routes`; at minimum, say clearly that no track points were found.
   - `zoom` in a sane range (say 0-15, matching the layer's max native zoom — see
     `4_fix_out_of_range_tile_status`, which establishes `MAX_NATIVE_ZOOM = 15`). Fetching z18 here
     just downloads nothing useful, slowly.
   - Warn before very large fetches. `mercantile.tiles` is already counted at `:77` for the progress
     display — move that count *before* `add_basemap` and refuse (or prompt) above a threshold like
     2000 tiles. Currently a wrong bounding box silently hammers Lantmäteriet for thousands of tiles.

4. **Keep the two monkey-patches**, and keep them commented. The review judged both reasonable:
   - `requests.get` wrapper (`:21-26`) — contextily exposes no auth hook.
   - `contextily.tile._fetch_tile` (`:80-86`) — no public progress callback.

   Two changes: make them function-scoped rather than module-level global mutation, and **restore the
   originals in a `finally`**. Patching `requests.get` process-wide is acceptable in a script that
   exits immediately; it is not acceptable in a function the webapp might one day call, since it would
   silently attach Lantmäteriet Basic-auth credentials to *every* outbound request in the process that
   happens to have `lantmateriet.se` in its URL. Use a `contextlib.contextmanager` for both.

   The `progress=` parameter replaces the bare `print` at `:84` so a caller can supply its own sink
   (or none) — this is what makes the function usable from a web request later.

5. **Env-var check**: `render_gpx.py:14-15` shares the raw-`os.environ` pattern addressed by
   `6_consistent_config_fail_fast`. Apply the same clear-message check here.

6. **Do not** add a `test_render_gpx.py` that renders a real map — it needs credentials and network
   and takes tens of seconds. If tests are wanted, test the pure parts: default output-path
   derivation, argument validation, bounds/margin computation, and the GPX-with-no-points error. Those
   need no network and are worth having.

## Files touched

- `render_gpx.py` (restructure; behavior-preserving apart from the default output filename)
- `README.md` (usage with arguments)

## Verification

```bash
# same output as before, new default name
python3 render_gpx.py Helags__Lunndörren.gpx
# -> Helags__Lunndörren.png (+ .webp); visually identical to the committed gpx_kartsegment.png

python3 render_gpx.py Helags__Lunndörren.gpx -o /tmp/out.png -z 12 --no-webp
python3 render_gpx.py missing.gpx            # clear error, no traceback, no network
python3 render_gpx.py -z 99 Helags__Lunndörren.gpx   # rejected before fetching
python3 -m pyflakes render_gpx.py
```

Diff the new render against the old one to confirm the refactor changed nothing visually:

```bash
python3 -c "
from PIL import Image, ImageChops
a, b = Image.open('gpx_kartsegment.png'), Image.open('Helags__Lunndörren.png')
print(ImageChops.difference(a.convert('RGB'), b.convert('RGB')).getbbox())  # None == identical
"
```

## Clarifications resolved

**Q1: Is this CLI work wanted now, or should it wait until the webapp render feature is being built?**
→ **Do it now.** Confirmed, so this plan is in scope for the current batch. It remains the
lowest-priority item (wave 7) — every other plan fixes something wrong today, this one enables
something for later — so it is the first thing to drop if the batch needs trimming.

## Open question for later (not blocking this plan)

**Q2: how should GPX rendering surface in the web app — upload a file and get a PNG back, or draw the
GPX as an interactive Leaflet overlay like Strava routes?**

Recommended: **the interactive overlay**, with the static PNG render kept as a separate
"export/download" action. The overlay is a much smaller change (`map.js` already draws GeoJSON
LineStrings for Strava routes — a GPX becomes the same shape after parsing), needs no matplotlib or
tile fetching server-side, and is instant. The 7200px PNG is a print/share artifact, which is a
different job. Answering this is not needed to start the CLI work.
