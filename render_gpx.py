import argparse
import contextlib
import os
import sys

import requests
from requests.auth import HTTPBasicAuth
import gpxpy
import gpxpy.gpx
import matplotlib.pyplot as plt
import geopandas as gpd
from shapely.geometry import LineString
import contextily as ctx
import mercantile
from pyproj import Transformer
from PIL import Image

from lantmateriet_tiles import get_tile_url

DEFAULT_ZOOM = 15
DEFAULT_LONG_EDGE_PX = 7200
DEFAULT_DPI = 300
DEFAULT_MARGIN_FRACTION = 0.20

# topowebb-ccby's deepest WMTS level -- mirrors MAX_NATIVE_ZOOM in webapp.py
# (see 4_fix_out_of_range_tile_status). Duplicated as a literal rather than
# imported to avoid coupling this standalone script to the webapp module.
MIN_ZOOM = 0
MAX_ZOOM = 15

# A wrong bounding box (e.g. a GPX with a stray far-away point) would otherwise
# silently hammer Lantmäteriet for thousands of tiles before anyone notices.
MAX_TILE_COUNT = 2000

# Persist tiles across runs so re-rendering doesn't re-download what's cached.
ctx.set_cache_dir(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".tile_cache"))


def _require_credentials():
    # Report every missing var at once rather than os.environ[...]'s fail-on-first,
    # so a fresh setup with neither variable set takes one restart, not two, to
    # discover both. See webapp.py's _require_env for the fuller version of this.
    # Checked lazily from render_gpx() rather than at import time (as webapp.py
    # does) -- this module is a one-shot CLI with an argparse --help path, and
    # module-level os.environ access would raise before argparse gets a chance
    # to run.
    missing = [n for n in ("LANTMATERIET_USERNAME", "LANTMATERIET_PASSWORD") if not os.environ.get(n)]
    if missing:
        raise RuntimeError("Missing required environment variable(s): " + ", ".join(missing))
    return os.environ["LANTMATERIET_USERNAME"], os.environ["LANTMATERIET_PASSWORD"]


@contextlib.contextmanager
def _authed_requests(username, password):
    # Inject Basic auth for all Lantmäteriet requests (avoids @-in-email URL
    # encoding issues). Function-scoped and restored in `finally` -- patching
    # requests.get process-wide is fine for a script that exits immediately,
    # but this is called from a function a webapp might reuse, and leaving it
    # patched would silently attach these credentials to every outbound
    # request in the process that happens to mention lantmateriet.se.
    original_get = requests.get

    def _authed_get(url, **kwargs):
        if "lantmateriet.se" in url:
            kwargs.setdefault("auth", HTTPBasicAuth(username, password))
        # setdefault, not clobber -- contextily's own _fetch_tile call already
        # passes a timeout kwarg through, and that value should win.
        kwargs.setdefault("timeout", (3.05, 30))
        return original_get(url, **kwargs)

    requests.get = _authed_get
    try:
        yield
    finally:
        requests.get = original_get


@contextlib.contextmanager
def _tile_fetch_progress(total, progress):
    # contextily exposes no public progress callback, so patch its internal
    # fetch function to report through `progress` instead. Also function-
    # scoped and restored in `finally`, for the same reason as above.
    import contextily.tile as ct

    original_fetch = ct._fetch_tile
    count = [0]

    def _fetch_with_progress(url, wait, max_retries, headers, timeout=None):
        count[0] += 1
        if progress is not None:
            progress(count[0], total)
        return original_fetch(url, wait, max_retries, headers, timeout=timeout)

    ct._fetch_tile = _fetch_with_progress
    try:
        yield count
    finally:
        ct._fetch_tile = original_fetch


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
    if not (MIN_ZOOM <= zoom <= MAX_ZOOM):
        raise ValueError(f"zoom must be between {MIN_ZOOM} and {MAX_ZOOM}, got {zoom}")

    if output_path is None:
        output_path = os.path.splitext(gpx_path)[0] + ".png"

    with open(gpx_path, "r") as gpx_file:
        try:
            gpx = gpxpy.parse(gpx_file)
        except gpxpy.gpx.GPXException as e:
            raise ValueError(f"{gpx_path} is not a valid GPX file: {e}") from e

    points = []
    for track in gpx.tracks:
        for segment in track.segments:
            for point in segment.points:
                points.append((point.longitude, point.latitude))
    # gpx.tracks alone misses GPX files that only contain <rte> elements.
    for route in gpx.routes:
        for point in route.points:
            points.append((point.longitude, point.latitude))

    if len(points) < 2:
        raise ValueError(f"{gpx_path} has no usable track or route points to draw a line from")

    route_line = LineString(points)

    gdf = gpd.GeoDataFrame(index=[0], crs="EPSG:4326", geometry=[route_line])
    gdf = gdf.to_crs(epsg=3857)

    minx, miny, maxx, maxy = gdf.total_bounds

    horiz_margin = (maxx - minx) * margin_fraction
    vert_margin = (maxy - miny) * margin_fraction
    minx -= horiz_margin
    maxx += horiz_margin
    miny -= vert_margin
    maxy += vert_margin

    # Count tiles before touching the network -- a wrong bounding box should
    # fail fast instead of silently fetching thousands of tiles.
    transformer = Transformer.from_crs("EPSG:3857", "EPSG:4326", always_xy=True)
    west, south = transformer.transform(minx, miny)
    east, north = transformer.transform(maxx, maxy)
    tile_count = sum(1 for _ in mercantile.tiles(west, south, east, north, zooms=zoom))
    if tile_count > MAX_TILE_COUNT:
        raise ValueError(
            f"This bounding box at zoom {zoom} would fetch {tile_count} tiles "
            f"(limit {MAX_TILE_COUNT}). Check the GPX for stray far-away points, "
            "or pass a lower zoom."
        )

    # Resolved here, right before the first network call -- any earlier and a
    # missing-credential failure would leave the matplotlib figure below open.
    username, password = _require_credentials()

    aspect = (maxy - miny) / (maxx - minx)
    if aspect <= 1:
        fig_width = long_edge_px / dpi
        fig_height = fig_width * aspect
    else:
        fig_height = long_edge_px / dpi
        fig_width = fig_height / aspect

    fig, ax = plt.subplots(figsize=(fig_width, fig_height))
    ax.set_xlim(minx, maxx)
    ax.set_ylim(miny, maxy)

    gdf.plot(ax=ax, linewidth=line_width, color=line_color, zorder=2)

    lm_url = get_tile_url(username, password)

    with _authed_requests(username, password), _tile_fetch_progress(tile_count, progress):
        ctx.add_basemap(ax, source=lm_url, crs=gdf.crs, zoom=zoom)
    ax.set_axis_off()

    plt.savefig(output_path, bbox_inches="tight", dpi=dpi, pil_kwargs={"optimize": True})
    plt.close(fig)

    written = [output_path]
    if also_webp:
        webp_path = os.path.splitext(output_path)[0] + ".webp"
        Image.open(output_path).save(webp_path, lossless=True, quality=100, method=6)
        written.append(webp_path)

    return written


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Render a GPX route over a Lantmäteriet topo basemap.")
    parser.add_argument("gpx", help="Path to the .gpx file to render")
    parser.add_argument("-o", "--output", help="Output PNG path (default: <gpx>.png)")
    parser.add_argument(
        "-z", "--zoom", type=int, default=DEFAULT_ZOOM,
        help=f"WMTS zoom level, {MIN_ZOOM}-{MAX_ZOOM} (default: {DEFAULT_ZOOM})",
    )
    parser.add_argument(
        "--long-edge", type=int, default=DEFAULT_LONG_EDGE_PX, dest="long_edge",
        help=f"Target pixel size of the image's longer edge (default: {DEFAULT_LONG_EDGE_PX})",
    )
    parser.add_argument("--dpi", type=int, default=DEFAULT_DPI, help=f"Output DPI (default: {DEFAULT_DPI})")
    parser.add_argument(
        "--margin", type=float, default=DEFAULT_MARGIN_FRACTION, dest="margin_fraction",
        help=f"Fractional margin added around the route bounds (default: {DEFAULT_MARGIN_FRACTION})",
    )
    parser.add_argument(
        "--no-webp", action="store_true",
        help="Skip the lossless WebP re-encode (slow on a large image, pure overhead if unwanted)",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)

    def progress(count, total):
        print(f"\rFetching tile {count}/{total}...", end="", flush=True)

    try:
        written = render_gpx(
            args.gpx,
            output_path=args.output,
            zoom=args.zoom,
            long_edge_px=args.long_edge,
            dpi=args.dpi,
            margin_fraction=args.margin_fraction,
            also_webp=not args.no_webp,
            progress=progress,
        )
    except (OSError, ValueError, gpxpy.gpx.GPXException) as e:
        print(f"\nError: {e}", file=sys.stderr)
        sys.exit(1)

    print()
    for path in written:
        print(f"Saved {path}")


if __name__ == "__main__":
    main()
