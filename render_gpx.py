import os
import requests
from requests.auth import HTTPBasicAuth
import gpxpy
import matplotlib.pyplot as plt
import geopandas as gpd
from shapely.geometry import LineString
import contextily as ctx

from lantmateriet_tiles import get_tile_url

ZOOM = 15

# Report every missing var at once rather than os.environ[...]'s fail-on-first,
# so a fresh setup with neither variable set takes one restart, not two, to
# discover both. See webapp.py's _require_env for the fuller version of this.
_missing = [n for n in ("LANTMATERIET_USERNAME", "LANTMATERIET_PASSWORD") if not os.environ.get(n)]
if _missing:
    raise RuntimeError("Missing required environment variable(s): " + ", ".join(_missing))

username = os.environ["LANTMATERIET_USERNAME"]
password = os.environ["LANTMATERIET_PASSWORD"]

# Persist tiles across runs so re-rendering doesn't re-download what's cached.
ctx.set_cache_dir(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".tile_cache"))

# Inject Basic auth for all Lantmäteriet requests (avoids @-in-email URL encoding issues)
_original_get = requests.get
def _authed_get(url, **kwargs):
    if 'lantmateriet.se' in url:
        kwargs.setdefault('auth', HTTPBasicAuth(username, password))
    # setdefault, not clobber -- contextily's own _fetch_tile call already
    # passes a timeout kwarg through, and that value should win.
    kwargs.setdefault('timeout', (3.05, 30))
    return _original_get(url, **kwargs)
requests.get = _authed_get

lm_url = get_tile_url(username, password)
print(f"Tile URL: {lm_url}")

with open('Helags__Lunndörren.gpx', 'r') as gpx_file:
    gpx = gpxpy.parse(gpx_file)

points = []
for track in gpx.tracks:
    for segment in track.segments:
        for point in segment.points:
            points.append((point.longitude, point.latitude))

route_line = LineString(points)

gdf = gpd.GeoDataFrame(index=[0], crs="EPSG:4326", geometry=[route_line])
gdf = gdf.to_crs(epsg=3857)

minx, miny, maxx, maxy = gdf.total_bounds

horiz_margin = (maxx - minx) * 0.20
vert_margin = (maxy - miny) * 0.20
minx -= horiz_margin
maxx += horiz_margin
miny -= vert_margin
maxy += vert_margin

TARGET_LONG_EDGE_PX = 7200
DPI = 300

aspect = (maxy - miny) / (maxx - minx)
if aspect <= 1:
    fig_width = TARGET_LONG_EDGE_PX / DPI
    fig_height = fig_width * aspect
else:
    fig_height = TARGET_LONG_EDGE_PX / DPI
    fig_width = fig_height / aspect

fig, ax = plt.subplots(figsize=(fig_width, fig_height))
ax.set_xlim(minx, maxx)
ax.set_ylim(miny, maxy)

gdf.plot(ax=ax, linewidth=3, color='red', zorder=2)

# Pre-count tiles so we can show N/total progress
import mercantile
from pyproj import Transformer
_t = Transformer.from_crs("EPSG:3857", "EPSG:4326", always_xy=True)
_west, _south = _t.transform(minx, miny)
_east, _north = _t.transform(maxx, maxy)
_total = sum(1 for _ in mercantile.tiles(_west, _south, _east, _north, zooms=ZOOM))

import contextily.tile as _ct
_orig_fetch = _ct._fetch_tile
_count = [0]
def _fetch_with_progress(url, wait, max_retries, headers, timeout=None):
    _count[0] += 1
    print(f"\rFetching tile {_count[0]}/{_total}...", end="", flush=True)
    return _orig_fetch(url, wait, max_retries, headers, timeout=timeout)
_ct._fetch_tile = _fetch_with_progress

ctx.add_basemap(ax, source=lm_url, crs=gdf.crs, zoom=ZOOM)
print(f"\nDone fetching {_count[0]} tiles.")
ax.set_axis_off()

plt.savefig('gpx_kartsegment.png', bbox_inches='tight', dpi=DPI, pil_kwargs={'optimize': True})
print("Kartan har renderats och sparats som gpx_kartsegment.png")

from PIL import Image
Image.open('gpx_kartsegment.png').save('gpx_kartsegment.webp', lossless=True, quality=100, method=6)
print("Kartan har ocksa sparats som gpx_kartsegment.webp")
