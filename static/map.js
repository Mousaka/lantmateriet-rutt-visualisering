const MIN_ZOOM = 0;
const MAX_ZOOM = 18;

// Zoom change per unit of wheel delta for slow, steady scrolling; fast
// flicks multiply this by an acceleration factor (see ACCEL_GAIN).
const BASE_SENSITIVITY = 0.005;
// How strongly wheel speed (delta px per ms) amplifies zoom rate.
const ACCEL_GAIN = 1.6;

// Trackpad pinch (and ctrl+wheel) reports as a 'wheel' event with ctrlKey
// set, but its deltaY is on a much smaller scale than an equivalent
// two-finger scroll -- browsers encode it as a rate of scale change, not
// distance. Scale it up here so pinch feels as responsive as scroll under
// the same constants.
const PINCH_DELTA_MULTIPLIER = 8;

// Vector layers needing per-frame re-projection during a smooth zoom gesture
// (see the 'zoom' handler in trackZoomSyncedLayer) instead of Leaflet's
// CSS-transform preview.
const zoomSyncedLayers = new Set();

// Captured from the first vector layer added (see trackZoomSyncedLayer) so
// the smooth zoom handler can resync it every frame.
let sharedRenderer = null;
let zoomResyncRegistered = false;

// Registers a layer for per-frame re-projection during a smooth zoom, and on
// first call wires up the resync handler that pins the shared SVG renderer's
// transform at scale 1.
//
// Must register right after the first layer's addTo() so this listener runs
// after (and undoes) the renderer's own 'zoom' listener -- Leaflet fires
// listeners in registration order. Done lazily here so it works regardless of
// which vector layer is added first.
function trackZoomSyncedLayer(layer) {
  zoomSyncedLayers.add(layer);
  if (zoomResyncRegistered) return;

  layer.eachLayer((l) => {
    if (l._renderer) sharedRenderer = l._renderer;
  });

  // 'zoom' fires per-frame from any zoom driver, including Leaflet's built-in
  // touch-pinch handler, so hooking here covers pinch too. Redrawing a vector
  // path is cheap (re-project a few hundred points, no network) -- dense
  // layers like a 1Hz Strava stream are decimated server-side first (see
  // strava_client._simplify).
  map.on('zoom', () => {
    // Resync the renderer's zoom/center to *now* so its container transform
    // collapses to scale 1 -- otherwise a leftover CSS scale would double up
    // with the paths we just re-projected at the true zoom. All vector layers
    // share this one renderer, so resyncing it once covers all of them.
    sharedRenderer._update();
    sharedRenderer._updateTransform(sharedRenderer._center, sharedRenderer._zoom);

    zoomSyncedLayers.forEach((l) => {
      l.eachLayer((sub) => {
        if (sub._project) sub._project();
        if (sub._update) sub._update();
      });
    });
  });

  zoomResyncRegistered = true;
}

const map = L.map('map', {
  minZoom: MIN_ZOOM,
  maxZoom: MAX_ZOOM,
  zoomSnap: 0, // allow fractional zoom so tiles can be CSS-scaled between integer levels
  zoomDelta: 1, // +/- buttons and keyboard zoom still step by a whole level
  scrollWheelZoom: false, // replaced by L.Map.SmoothWheelZoom below
  // Leaflet's SVG renderer only pre-renders vector paths within ~10% of the
  // viewport beyond what's visible, so panning past that buffer before the
  // next redraw briefly clips the route. A bigger padding here pre-renders
  // further out so ordinary panning stays inside the buffer.
  renderer: L.svg({ padding: 2 }),
}).setView([62.5, 15.0], 5); // default view covering all of Sweden

// Tiles require a Strava login when the gate is active (see webapp.py's
// require_tile_access), so the layer is added lazily rather than here --
// adding it unconditionally would just fire a burst of 403s at a gated,
// unauthenticated visitor. See applyStravaStatus/addTileLayerIfNeeded below.
let tileLayer = null;

function addTileLayerIfNeeded() {
  if (tileLayer) return;
  tileLayer = L.tileLayer('/tiles/{z}/{x}/{y}.png', {
    minZoom: MIN_ZOOM,
    maxZoom: MAX_ZOOM,
    maxNativeZoom: 15, // no tiles past z15; Leaflet upscales them instead of requesting z>15.
    attribution: 'Lantmäteriet, CC0',
  }).addTo(map);
  tileLayer.on('tileerror', onTileError);
}

// Strava button (top-right): connect to Strava, or (once connected) expand a
// list of the last 10 activities -- click one to draw its route alongside the
// GPX track. "Paste a URL instead" covers activities outside the last 10.
//
// selectedActivities maps each shown activity's id (stringified, since ids
// come from both JSON numbers and free-text paste input) to its drawn layer,
// so multiple activities can be shown at once and a repeat click removes just
// that one.
let selectedActivities = new Map();
let activitiesCache = null; // null = not yet fetched, or last fetch failed
let panelExpanded = false;

// Photo thumbnails follow the same single-at-a-time rule as the info popup
// itself (Leaflet auto-closes a route's popup when another route's popup
// opens): only the route whose popup is currently open shows its photos.
// Photos are still fetched lazily (on first popupopen) and cached per
// activity so toggling the same route's popup again doesn't re-fetch.
// activityId(string) -> photo array, or absent if never fetched / a previous
// attempt failed and is eligible for retry.
let activityPhotosCache = new Map();
let currentPhotoLayer = null; // the one L.LayerGroup currently on the map, if any
let currentPhotoRouteKey = null; // which activity currentPhotoLayer belongs to
const PHOTO_MARKER_SIZE = 40; // px

// IDs from the most recent "Area activities" search, so "Clear" undoes only
// those matches, not anything selected another way.
let lastAreaMatchIds = [];
let areaPanelExpanded = false;

const STRAVA_COLOR = '#FC4C02';
const STRAVA_HOVER_COLOR = '#FF8A3D';
const STRAVA_LINE_WEIGHT = 3;
// Leaflet hit-tests the rendered stroke, so a route at STRAVA_LINE_WEIGHT
// alone is hard to click precisely. Each route draws as two overlaid
// polylines: the visible one, plus a near-invisible one padded this many px
// per side that handles hover/click (see addStravaRoute).
const STRAVA_CLICK_PADDING = 12;

// A Leaflet popup stops its own wheel/touchstart from reaching the map (see
// DivOverlay._initLayout), so scrolling or pinching over a popup would do
// nothing instead of zooming. Forward those events to the map's zoom handler
// directly. Guarded so the same reused popup container isn't wired twice.
map.on('popupopen', (e) => {
  const container = e.popup._container;
  if (container._zoomForwardBound) return;
  container._zoomForwardBound = true;

  // Leaflet blocks wheel at the popup's content node but touchstart at the
  // outer container, so wheel needs wiring at both levels.
  const forwardWheel = (we) => map.smoothWheelZoom._onWheel(we);
  L.DomEvent.on(container, 'wheel', forwardWheel);
  L.DomEvent.on(e.popup._contentNode, 'wheel', forwardWheel);
  L.DomEvent.on(container, 'touchstart', (te) => map.touchZoom._onTouchStart(te));
});

// start_date_local is local time but suffixed like UTC, so parsing it as a
// full Date would let the browser shift it a day near midnight. Build the
// Date from just the Y/M/D components to avoid that.
function formatActivityDate(startDateLocal) {
  if (!startDateLocal) return 'Unknown date';
  const [year, month, day] = startDateLocal.split('T')[0].split('-').map(Number);
  return new Date(year, month - 1, day).toLocaleDateString(undefined, {
    year: 'numeric', month: 'short', day: 'numeric',
  });
}

function formatDuration(totalSeconds) {
  if (totalSeconds == null) return 'Unknown';
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.round((totalSeconds % 3600) / 60);
  return hours > 0 ? `${hours}h ${minutes}m` : `${minutes}m`;
}

// Adds (or subtracts) whole calendar months, clamping the day for a shorter
// target month (e.g. Mar 31 - 1 month -> Feb 28/29) -- mirrors
// strava_client.add_months so the date input's default matches what the
// backend searches. Works in UTC throughout.
function addMonthsClamped(date, months) {
  const year = date.getUTCFullYear();
  const month = date.getUTCMonth() + months;
  const day = date.getUTCDate();
  const daysInTargetMonth = new Date(Date.UTC(year, month + 1, 0)).getUTCDate();
  return new Date(Date.UTC(year, month, Math.min(day, daysInTargetMonth)));
}

function escapeHtml(str) {
  const div = document.createElement('div');
  div.textContent = str == null ? '' : str;
  return div.innerHTML;
}

function buildActivityPopupHtml(props) {
  const name = escapeHtml(props.name || 'Untitled activity');
  const type = escapeHtml(props.type || 'Activity');
  const date = escapeHtml(formatActivityDate(props.start_date_local));
  const distance = props.distance_km != null ? `${props.distance_km} km` : 'Unknown';
  const duration = formatDuration(props.moving_time_s);
  const elevation = props.elevation_gain_m != null ? `${props.elevation_gain_m} m` : 'Unknown';
  // A plain https link -- Strava's site supports iOS/Android Universal
  // Links, so a direct tap opens the Strava app if it's installed and the
  // web page otherwise, with no JS involved. A custom-scheme + JS fallback
  // was tried and reverted: Apple gives no success/failure signal for a
  // custom-scheme navigation, so the fallback timer can't reliably tell
  // "app opened" from "app not installed" and ends up opening both.
  const stravaLink = props.id != null
    ? `<div style="margin-top: 4px;"><a href="https://www.strava.com/activities/${encodeURIComponent(props.id)}" target="_blank" rel="noopener noreferrer">View on Strava</a></div>`
    : '';

  return `
    <div style="font-family: sans-serif; font-size: 12px; min-width: 150px;">
      <div style="font-weight: bold; margin-bottom: 4px;">${name}</div>
      <div style="color: #666; margin-bottom: 4px;">${date} · ${type}</div>
      <div>Distance: ${distance}</div>
      <div>Duration: ${duration}</div>
      <div>Elevation gain: ${elevation}</div>
      ${stravaLink}
    </div>
  `;
}

let stravaControlEl = null; // whole control (button + both panels) -- hidden entirely if Strava isn't configured server-side
let stravaPanelEl = null;
let stravaStatusEl = null;
let stravaListEl = null;

let areaButtonEl = null;
let areaPanelEl = null;
let areaFindButtonEl = null;
let areaClearButtonEl = null;
let areaDateInputEl = null;
let areaStatusEl = null;

// Refits to the union of every shown route, so adding another day's activity
// zooms out to keep the whole trip in frame instead of just the latest leg.
function fitToSelectedRoutes() {
  const bounds = L.latLngBounds([]);
  selectedActivities.forEach((layer) => bounds.extend(layer.getBounds()));
  if (bounds.isValid()) map.fitBounds(bounds, { padding: [30, 30] });
}

// fit=false lets a batch of additions (e.g. an area search) skip auto-fit per
// item -- concurrent fitBounds calls would otherwise race and settle on
// whichever route loaded last. Caller fits once after the whole batch is in.
function addStravaRoute(activityId, geojson, { fit = true } = {}) {
  const latlngs = geojson.geometry.coordinates.map(([lon, lat]) => [lat, lon]);

  // Border shown only while this route's popup is open, to set the selected
  // route apart from one merely hovered.
  const selectedOutline = L.polyline(latlngs, {
    color: '#fff',
    weight: STRAVA_LINE_WEIGHT + 3,
    opacity: 0,
    interactive: false,
  });

  const visibleLine = L.polyline(latlngs, {
    color: STRAVA_COLOR,
    weight: STRAVA_LINE_WEIGHT,
    interactive: false,
  });

  // Opacity kept just above zero -- some browsers stop hit-testing a fully
  // transparent stroke.
  const hitLine = L.polyline(latlngs, {
    color: STRAVA_COLOR,
    weight: STRAVA_LINE_WEIGHT + STRAVA_CLICK_PADDING * 2,
    opacity: 0.01,
  });
  hitLine.on('mouseover', () => visibleLine.setStyle({ color: STRAVA_HOVER_COLOR }));
  hitLine.on('mouseout', () => visibleLine.setStyle({ color: STRAVA_COLOR }));
  hitLine.on('popupopen', () => {
    selectedOutline.setStyle({ opacity: 1 });
    showActivityPhotos(activityId, geojson.properties || {});
  });
  hitLine.on('popupclose', () => {
    selectedOutline.setStyle({ opacity: 0 });
    hidePhotosForRoute(activityId);
  });
  hitLine.bindPopup(buildActivityPopupHtml(geojson.properties || {}));
  // A click anywhere in the padding opens the popup at the exact clicked
  // pixel, pointing its tip off to the side when the click landed off the
  // visible line. Snap it to the closest point on the line instead.
  hitLine.on('click', (e) => {
    const closest = hitLine.closestLayerPoint(map.latLngToLayerPoint(e.latlng));
    if (closest) hitLine.getPopup().setLatLng(map.layerPointToLatLng(closest));
  });

  const layer = L.featureGroup([selectedOutline, visibleLine, hitLine]).addTo(map);
  trackZoomSyncedLayer(layer);
  selectedActivities.set(String(activityId), layer);
  syncActivitiesUrlParam();
  if (fit) fitToSelectedRoutes();
}

function removeStravaRoute(activityId) {
  const key = String(activityId);
  const layer = selectedActivities.get(key);
  if (!layer) return;

  zoomSyncedLayers.delete(layer);
  map.removeLayer(layer);
  selectedActivities.delete(key);

  activityPhotosCache.delete(key);
  hidePhotosForRoute(activityId);

  syncActivitiesUrlParam();
  fitToSelectedRoutes();
}

// Keeps the `activities` URL query param mirroring selectedActivities' keys,
// so reloading the page (see loadActivitiesFromUrl below) redraws the same
// set. addStravaRoute/removeStravaRoute are the only places selectedActivities
// is mutated, so syncing here covers every path that adds or removes a route
// (top-10 click, paste, area search, area clear).
function syncActivitiesUrlParam() {
  const url = new URL(window.location.href);
  const ids = [...selectedActivities.keys()];
  if (ids.length > 0) {
    url.searchParams.set('activities', ids.join(','));
  } else {
    url.searchParams.delete('activities');
  }
  window.history.replaceState(null, '', url);
}

// Re-renders the activity list from cache so checkmarks reflect current
// selection -- a no-op if the list hasn't loaded yet.
function refreshActivityListSelection() {
  if (activitiesCache !== null) renderActivityList(activitiesCache);
}

// ISO start_date_local strings sort correctly as plain strings, so no date
// parsing is needed here.
function sortActivitiesByDateDesc(activities) {
  return [...activities].sort((a, b) => (b.start_date_local || '').localeCompare(a.start_date_local || ''));
}

// Folds newly-found activities into the cache (deduping by id -- an area
// search can rediscover a top-10 activity) and re-sorts by date.
function mergeIntoActivitiesCache(newActivities) {
  const byId = new Map((activitiesCache || []).map((a) => [String(a.id), a]));
  newActivities.forEach((a) => byId.set(String(a.id), a));
  activitiesCache = sortActivitiesByDateDesc([...byId.values()]);
}

async function fetchAndAddRoute(input, { fit = true, silent = false } = {}) {
  const resp = await fetch(`/strava/activity?input=${encodeURIComponent(input)}`);
  const body = await resp.json();
  if (!resp.ok) {
    if (!silent) alert(body.error || 'Failed to load that Strava activity.');
    return;
  }

  const activityId = body.properties.id;
  if (selectedActivities.has(String(activityId))) return; // already shown

  addStravaRoute(activityId, body, { fit });
  refreshActivityListSelection();
}

// Shows this route's photo thumbnails, fetching them first if not already
// cached. Only one route's thumbnails are ever on the map at once -- opening
// this route's popup always tears down whatever the previously-open popup's
// route was showing (see the popupopen/popupclose wiring in addStravaRoute).
async function showActivityPhotos(activityId, routeProperties) {
  const key = String(activityId);
  currentPhotoRouteKey = key;
  if (currentPhotoLayer) {
    map.removeLayer(currentPhotoLayer);
    currentPhotoLayer = null;
  }

  let photos = activityPhotosCache.get(key);
  if (photos === undefined) {
    if (routeProperties.total_photo_count === 0) {
      photos = [];
    } else {
      try {
        const resp = await fetch(`/strava/activity/${encodeURIComponent(activityId)}/photos`);
        const body = await resp.json();
        if (!resp.ok) {
          console.warn(`Failed to load photos for activity ${activityId}:`, body.error);
          return; // leave uncached so the next popupopen retries
        }
        photos = body.photos;
      } catch (err) {
        console.warn(`Failed to load photos for activity ${activityId}:`, err);
        return;
      }
    }
    activityPhotosCache.set(key, photos);
  }

  // The popup may have closed, or a different route's popup opened, while
  // the fetch above was in flight.
  if (currentPhotoRouteKey !== key) return;

  currentPhotoLayer = L.layerGroup(photos.map(buildPhotoMarker)).addTo(map);
}

// No-op if a different route's popup has since taken over (its popupopen
// already tore this one's thumbnails down), so a stale popupclose can't
// clear thumbnails that belong to whatever opened after it.
function hidePhotosForRoute(activityId) {
  const key = String(activityId);
  if (currentPhotoRouteKey !== key) return;
  if (currentPhotoLayer) {
    map.removeLayer(currentPhotoLayer);
    currentPhotoLayer = null;
  }
  currentPhotoRouteKey = null;
}

function buildPhotoMarker(photo) {
  const icon = L.divIcon({
    className: 'strava-photo-marker',
    html: `<img src="${escapeHtml(photo.url)}" alt="${escapeHtml(photo.caption || 'Activity photo')}">`,
    iconSize: [PHOTO_MARKER_SIZE, PHOTO_MARKER_SIZE],
    iconAnchor: [PHOTO_MARKER_SIZE / 2, PHOTO_MARKER_SIZE / 2],
  });
  const marker = L.marker([photo.lat, photo.lon], { icon, keyboard: false });
  // Leaflet's Map synthesizes a 'preclick' event (used to close the open
  // popup via closePopupOnClick) and dispatches it to this marker BEFORE the
  // real 'click' event -- so stopping propagation in the 'click' handler
  // itself is too late: by then the popup has already closed, tearing this
  // very marker off the map (via hidePhotosForRoute) before its own 'click'
  // listener can run. Stopping it on 'preclick' instead -- the same idiom
  // Leaflet's own Popup class uses internally for non-Path popup sources --
  // keeps the marker (and the route's popup) alive long enough to open the
  // dialog on the subsequent 'click'.
  marker.on('preclick', L.DomEvent.stopPropagation);
  marker.on('click', () => openPhotoDialog(photo));
  return marker;
}

const StravaControl = L.Control.extend({
  options: { position: 'topright' },

  onAdd() {
    const container = L.DomUtil.create('div', 'strava-control');
    // Leaflet floats top-right controls, so this container shrink-wraps to
    // its widest child. flex + align-items keeps the button pinned right
    // instead of stretching to match the 220px panel once it appears.
    container.style.display = 'flex';
    container.style.flexDirection = 'column';
    container.style.alignItems = 'flex-end';

    const button = L.DomUtil.create('button', 'strava-button', container);
    button.textContent = 'Activities';
    button.style.background = '#FC4C02';
    button.style.color = '#fff';
    button.style.border = 'none';
    button.style.borderRadius = '4px';
    button.style.padding = '6px 10px';
    button.style.fontFamily = 'sans-serif';
    button.style.fontSize = '13px';
    button.style.cursor = 'pointer';
    button.style.boxShadow = '0 1px 4px rgba(0,0,0,0.4)';

    // Starts hidden -- must never auto-expand (including right after the
    // OAuth redirect) until the user clicks the button.
    const panel = L.DomUtil.create('div', 'strava-panel', container);
    panel.style.display = 'none';
    panel.style.marginTop = '4px';
    panel.style.width = '220px';
    panel.style.maxHeight = '260px';
    panel.style.overflowY = 'auto';
    panel.style.background = '#fff';
    panel.style.borderRadius = '4px';
    panel.style.boxShadow = '0 1px 4px rgba(0,0,0,0.4)';
    panel.style.fontFamily = 'sans-serif';
    panel.style.fontSize = '12px';
    panel.style.padding = '6px 8px';

    const status = L.DomUtil.create('div', 'strava-panel-status', panel);
    status.style.color = '#666';
    status.style.padding = '4px 2px';

    const list = L.DomUtil.create('ul', 'strava-activity-list', panel);
    list.style.listStyle = 'none';
    list.style.margin = '0';
    list.style.padding = '0';

    const pasteLink = L.DomUtil.create('a', 'strava-paste-link', panel);
    pasteLink.textContent = 'Paste a URL instead';
    pasteLink.href = '#';
    pasteLink.style.display = 'block';
    pasteLink.style.color = '#FC4C02';
    pasteLink.style.fontSize = '11px';
    pasteLink.style.padding = '6px 2px 2px';
    pasteLink.style.marginTop = '4px';
    pasteLink.style.borderTop = '1px solid #eee';
    L.DomEvent.on(pasteLink, 'click', (e) => {
      e.preventDefault();
      onPasteUrlClick();
    });

    stravaControlEl = container;
    stravaPanelEl = panel;
    stravaStatusEl = status;
    stravaListEl = list;

    // "Area activities" -- finds activities beyond the last 10 by testing
    // whether their route passes through the map's current viewport, for a
    // rolling one-month window from a chosen date. Matches feed into the same
    // selectedActivities/activitiesCache as the top-10 list.
    const areaButton = L.DomUtil.create('button', 'strava-area-button', container);
    areaButton.textContent = 'Area activities';
    areaButton.style.marginTop = '4px';
    areaButton.style.background = STRAVA_COLOR;
    areaButton.style.color = '#fff';
    areaButton.style.border = 'none';
    areaButton.style.borderRadius = '4px';
    areaButton.style.padding = '6px 10px';
    areaButton.style.fontFamily = 'sans-serif';
    areaButton.style.fontSize = '13px';
    areaButton.style.cursor = 'pointer';
    areaButton.style.boxShadow = '0 1px 4px rgba(0,0,0,0.4)';

    const areaPanel = L.DomUtil.create('div', 'strava-area-panel', container);
    areaPanel.style.display = 'none';
    areaPanel.style.marginTop = '4px';
    areaPanel.style.width = '220px';
    areaPanel.style.background = '#fff';
    areaPanel.style.borderRadius = '4px';
    areaPanel.style.boxShadow = '0 1px 4px rgba(0,0,0,0.4)';
    areaPanel.style.fontFamily = 'sans-serif';
    areaPanel.style.fontSize = '12px';
    areaPanel.style.padding = '6px 8px';

    const areaDescription = L.DomUtil.create('div', '', areaPanel);
    areaDescription.textContent = 'Finds your activities that pass through the area '
      + 'currently shown on the map, from the selected date through one month '
      + 'later (including the selected date).';
    areaDescription.style.color = '#666';
    areaDescription.style.marginBottom = '6px';

    const areaDateInput = L.DomUtil.create('input', 'strava-area-date', areaPanel);
    areaDateInput.type = 'date';
    areaDateInput.value = addMonthsClamped(new Date(), -1).toISOString().slice(0, 10);
    areaDateInput.style.width = '100%';
    areaDateInput.style.boxSizing = 'border-box';
    areaDateInput.style.marginBottom = '6px';
    areaDateInput.style.fontFamily = 'sans-serif';
    areaDateInput.style.fontSize = '12px';

    const areaButtonRow = L.DomUtil.create('div', '', areaPanel);
    areaButtonRow.style.display = 'flex';
    areaButtonRow.style.gap = '6px';

    const areaFindButton = L.DomUtil.create('button', '', areaButtonRow);
    areaFindButton.textContent = 'Find activities';
    areaFindButton.style.flex = '1';
    areaFindButton.style.background = STRAVA_COLOR;
    areaFindButton.style.color = '#fff';
    areaFindButton.style.border = 'none';
    areaFindButton.style.borderRadius = '4px';
    areaFindButton.style.padding = '5px 8px';
    areaFindButton.style.fontFamily = 'sans-serif';
    areaFindButton.style.fontSize = '12px';
    areaFindButton.style.cursor = 'pointer';

    const areaClearButton = L.DomUtil.create('button', '', areaButtonRow);
    areaClearButton.textContent = 'Clear';
    areaClearButton.disabled = true;
    areaClearButton.style.background = '#eee';
    areaClearButton.style.color = '#888';
    areaClearButton.style.border = 'none';
    areaClearButton.style.borderRadius = '4px';
    areaClearButton.style.padding = '5px 8px';
    areaClearButton.style.fontFamily = 'sans-serif';
    areaClearButton.style.fontSize = '12px';
    areaClearButton.style.cursor = 'pointer';

    const areaStatus = L.DomUtil.create('div', '', areaPanel);
    areaStatus.style.color = '#666';
    areaStatus.style.marginTop = '6px';

    areaButtonEl = areaButton;
    areaPanelEl = areaPanel;
    areaFindButtonEl = areaFindButton;
    areaClearButtonEl = areaClearButton;
    areaDateInputEl = areaDateInput;
    areaStatusEl = areaStatus;

    L.DomEvent.disableClickPropagation(container);
    // Without this, a wheel scroll over the (scrollable) panel bubbles up to
    // the map and zooms it instead of scrolling the activity list.
    L.DomEvent.disableScrollPropagation(panel);
    L.DomEvent.on(button, 'click', onStravaButtonToggle);
    L.DomEvent.on(areaButton, 'click', onAreaButtonToggle);
    L.DomEvent.on(areaFindButton, 'click', onAreaSearchClick);
    L.DomEvent.on(areaClearButton, 'click', onAreaClearClick);

    return container;
  },
});

map.addControl(new StravaControl());

function connectToStrava() {
  window.location.href = '/strava/connect';
}

let tileGateOverlayEl = null;

// Centered card explaining why the map is blank, since the tile gate makes
// Strava login the app's front door -- without this a gated, unauthenticated
// visitor would just see a grey void plus a wall of 403s in the console.
function showTileGateOverlay() {
  if (tileGateOverlayEl) return;

  const overlay = L.DomUtil.create('div', 'tile-gate-overlay', document.body);
  overlay.style.position = 'fixed';
  overlay.style.inset = '0';
  overlay.style.display = 'flex';
  overlay.style.alignItems = 'center';
  overlay.style.justifyContent = 'center';
  overlay.style.background = 'rgba(0, 0, 0, 0.55)';
  overlay.style.zIndex = '2000'; // above every Leaflet pane and control

  const card = L.DomUtil.create('div', 'tile-gate-card', overlay);
  card.style.background = '#fff';
  card.style.borderRadius = '8px';
  card.style.padding = '24px 28px';
  card.style.maxWidth = '320px';
  card.style.textAlign = 'center';
  card.style.fontFamily = 'sans-serif';
  card.style.boxShadow = '0 2px 12px rgba(0, 0, 0, 0.4)';

  const message = L.DomUtil.create('div', '', card);
  message.textContent = 'This map requires a connected Strava account.';
  message.style.marginBottom = '16px';
  message.style.color = '#222';
  message.style.fontSize = '14px';

  // Same orange styling as the top-right Strava button, and the same
  // connect flow -- just reachable without having to find that button first.
  const button = L.DomUtil.create('button', 'strava-button tile-gate-connect-button', card);
  button.textContent = 'Connect to Strava';
  button.style.background = '#FC4C02';
  button.style.color = '#fff';
  button.style.border = 'none';
  button.style.borderRadius = '4px';
  button.style.padding = '8px 16px';
  button.style.fontFamily = 'sans-serif';
  button.style.fontSize = '14px';
  button.style.cursor = 'pointer';
  L.DomEvent.on(button, 'click', connectToStrava);

  tileGateOverlayEl = overlay;
}

function hideTileGateOverlay() {
  if (!tileGateOverlayEl) return;
  tileGateOverlayEl.remove();
  tileGateOverlayEl = null;
}

let photoDialogOverlayEl = null;

// Full photo view for a clicked thumbnail marker: a fixed backdrop + centered
// card, full-screen on narrow viewports (see static/style.css's media query).
// Closes via the X button or a click on the backdrop itself.
function openPhotoDialog(photo) {
  closePhotoDialog(); // only one dialog open at a time

  const overlay = L.DomUtil.create('div', 'photo-dialog-overlay', document.body);
  overlay.style.position = 'fixed';
  overlay.style.inset = '0';
  overlay.style.display = 'flex';
  overlay.style.alignItems = 'center';
  overlay.style.justifyContent = 'center';
  overlay.style.background = 'rgba(0, 0, 0, 0.8)';
  overlay.style.zIndex = '2100'; // above the tile-gate overlay's 2000, though the two shouldn't coexist
  L.DomEvent.on(overlay, 'click', (e) => {
    if (e.target === overlay) closePhotoDialog(); // clicks on the card/image itself must not close it
  });

  const card = L.DomUtil.create('div', 'photo-dialog-card', overlay);

  const closeButton = L.DomUtil.create('button', 'photo-dialog-close', card);
  closeButton.textContent = '×';
  closeButton.setAttribute('aria-label', 'Close');
  L.DomEvent.on(closeButton, 'click', closePhotoDialog);

  const img = L.DomUtil.create('img', 'photo-dialog-image', card);
  img.src = photo.url;
  img.alt = photo.caption || 'Activity photo';

  photoDialogOverlayEl = overlay;
}

function closePhotoDialog() {
  if (!photoDialogOverlayEl) return;
  photoDialogOverlayEl.remove();
  photoDialogOverlayEl = null;
}

// Single source of truth for what /strava/status implies about the map: hide
// the Strava control entirely when the feature isn't configured server-side,
// and only show tiles once the gate is satisfied (open, or this visitor is
// connected). Called on load, and again from onTileError below when a
// session lapses mid-use.
function applyStravaStatus(status) {
  if (!status.available) stravaControlEl.style.display = 'none';

  if (!status.tiles_gated || status.connected) {
    hideTileGateOverlay();
    addTileLayerIfNeeded();
  } else {
    showTileGateOverlay();
  }
}

// Guards onTileError to at most one /strava/status re-check in flight -- a
// single pan fires up to eight tile requests, so without this a lapsed
// session would fire eight redundant re-checks instead of one.
let gateRecoveryInFlight = false;

function onTileError() {
  if (gateRecoveryInFlight) return;
  gateRecoveryInFlight = true;
  fetch('/strava/status')
    .then((r) => r.json())
    .then(applyStravaStatus)
    .finally(() => { gateRecoveryInFlight = false; });
}

// Restores the routes named in the `activities` URL param (written by
// syncActivitiesUrlParam) on load, so a refresh -- or sharing/bookmarking the
// URL -- shows the same activities. Failures are logged rather than alerted:
// unlike a user-initiated paste, a since-deleted or stale ID baked into a URL
// shouldn't pop a dialog on every load.
async function loadActivitiesFromUrl() {
  const raw = new URLSearchParams(window.location.search).get('activities');
  if (!raw) return;

  const ids = raw.split(',').map((id) => id.trim()).filter(Boolean);
  await Promise.all(ids.map(async (id) => {
    try {
      await fetchAndAddRoute(id, { fit: false, silent: true });
    } catch (err) {
      console.warn(`Failed to restore activity ${id} from URL:`, err);
    }
  }));
  fitToSelectedRoutes();
}

fetch('/strava/status').then((r) => r.json()).then((status) => {
  applyStravaStatus(status);
  if (status.available && status.connected) loadActivitiesFromUrl();
});

async function onStravaButtonToggle() {
  const status = await fetch('/strava/status').then((r) => r.json());
  if (!status.available) return; // guards a race with the hide-check above
  if (!status.connected) {
    window.location.href = '/strava/connect';
    return;
  }

  panelExpanded = !panelExpanded;
  stravaPanelEl.style.display = panelExpanded ? 'block' : 'none';

  if (panelExpanded && activitiesCache === null) {
    await loadActivitiesList();
  }
}

async function loadActivitiesList() {
  stravaListEl.innerHTML = '';
  stravaStatusEl.textContent = 'Loading…';

  const resp = await fetch('/strava/activities');
  const body = await resp.json();
  if (!resp.ok) {
    // Leave activitiesCache null so the next expand retries instead of
    // caching a transient failure.
    stravaStatusEl.textContent = body.error || 'Failed to load activities.';
    return;
  }

  activitiesCache = body.activities;
  renderActivityList(activitiesCache);
}

function renderActivityList(activities) {
  stravaListEl.innerHTML = '';

  if (activities.length === 0) {
    stravaStatusEl.textContent = 'No recent activities.';
    return;
  }

  stravaStatusEl.textContent = '';
  activities.forEach((activity) => {
    const isSelected = selectedActivities.has(String(activity.id));
    const restingBackground = isSelected ? '#fdf1ec' : '';

    const item = L.DomUtil.create('li', 'strava-activity-item', stravaListEl);
    item.style.cursor = 'pointer';
    item.style.padding = '6px 2px';
    item.style.borderBottom = '1px solid #eee';
    item.style.background = restingBackground;

    const name = L.DomUtil.create('div', '', item);
    name.textContent = (isSelected ? '✓ ' : '') + activity.name;
    name.style.fontWeight = 'bold';
    name.style.color = isSelected ? '#FC4C02' : '#222';

    const details = L.DomUtil.create('div', '', item);
    details.textContent =
      `${activity.type} · ${activity.distance_km} km · ${formatActivityDate(activity.start_date_local)}`;
    details.style.color = '#666';
    details.style.fontSize = '11px';

    L.DomEvent.on(item, 'mouseover', () => { item.style.background = '#fbe4d9'; });
    L.DomEvent.on(item, 'mouseout', () => { item.style.background = restingBackground; });
    L.DomEvent.on(item, 'click', () => onActivityItemClick(activity.id));
  });
}

// Doesn't collapse the panel -- picking several activities for the same trip
// is common, and closing on every click would force a re-open each time.
async function onActivityItemClick(activityId) {
  if (selectedActivities.has(String(activityId))) {
    removeStravaRoute(activityId);
    refreshActivityListSelection();
    return;
  }
  await fetchAndAddRoute(activityId);
}

async function onPasteUrlClick() {
  const input = window.prompt('Paste a Strava activity URL or ID:');
  if (!input) return;
  await fetchAndAddRoute(input);
}

async function onAreaButtonToggle() {
  const status = await fetch('/strava/status').then((r) => r.json());
  if (!status.available) return; // guards a race with the hide-check above
  if (!status.connected) {
    window.location.href = '/strava/connect';
    return;
  }

  areaPanelExpanded = !areaPanelExpanded;
  areaPanelEl.style.display = areaPanelExpanded ? 'block' : 'none';
}

async function onAreaSearchClick() {
  const bounds = map.getBounds();
  const sw = bounds.getSouthWest();
  const ne = bounds.getNorthEast();
  const params = new URLSearchParams({
    date: areaDateInputEl.value,
    sw_lat: sw.lat,
    sw_lng: sw.lng,
    ne_lat: ne.lat,
    ne_lng: ne.lng,
  });

  areaFindButtonEl.disabled = true;
  areaClearButtonEl.disabled = true;
  areaStatusEl.textContent = 'Searching…';

  const resp = await fetch(`/strava/activities_in_area?${params}`);
  const body = await resp.json();
  if (!resp.ok) {
    areaStatusEl.textContent = body.error || 'Failed to search this area.';
    areaFindButtonEl.disabled = false;
    areaClearButtonEl.disabled = lastAreaMatchIds.length === 0;
    return;
  }

  const found = body.activities;
  // fit:false per item -- fit once at the end for the whole batch instead of
  // racing an animated fitBounds per activity.
  await Promise.all(
    found.filter((a) => !selectedActivities.has(String(a.id))).map((a) => fetchAndAddRoute(a.id, { fit: false })),
  );
  fitToSelectedRoutes();

  mergeIntoActivitiesCache(found);
  renderActivityList(activitiesCache);

  lastAreaMatchIds = found.map((a) => a.id);
  areaStatusEl.textContent = found.length === 0
    ? 'No activities found in this area for the selected range.'
    : `Found ${found.length} activit${found.length === 1 ? 'y' : 'ies'} in this area.`;
  areaFindButtonEl.disabled = false;
  areaClearButtonEl.disabled = lastAreaMatchIds.length === 0;
}

function onAreaClearClick() {
  lastAreaMatchIds.forEach((id) => removeStravaRoute(id));
  refreshActivityListSelection();
  lastAreaMatchIds = [];
  areaClearButtonEl.disabled = true;
  areaStatusEl.textContent = '';
}

// Smooth, velocity-sensitive wheel zoom.
//
// Leaflet's built-in handler snaps straight to the next whole zoom level per
// tick. With zoomSnap:0 the map can sit at any fractional zoom -- Leaflet
// CSS-scales the nearest integer zoom's tiles and only fetches a new layer
// once the rounded zoom changes. This handler drives that fractional zoom
// continuously off the wheel/trackpad, scaling the rate by input speed: a
// quick flick accelerates, slow scrolling stays near the base linear rate.
L.Map.SmoothWheelZoom = L.Handler.extend({
  addHooks() {
    L.DomEvent.on(this._map.getContainer(), 'wheel', this._onWheel, this);
  },

  removeHooks() {
    L.DomEvent.off(this._map.getContainer(), 'wheel', this._onWheel, this);
  },

  _onWheel(e) {
    const map = this._map;
    L.DomEvent.stop(e);

    this._pivot = map.mouseEventToContainerPoint(e);

    const rawDelta = L.DomEvent.getWheelDelta(e);
    const delta = e.ctrlKey ? rawDelta * PINCH_DELTA_MULTIPLIER : rawDelta;
    const now = performance.now();
    // The first tick of a gesture has no prior event to measure an interval
    // against, so treat it as speed 0 rather than faking a spike on every
    // isolated notch.
    const speed = this._lastTime ? Math.abs(delta) / Math.min(now - this._lastTime, 200) : 0;
    this._lastTime = now;

    // Smoothed (EMA) wheel speed so a single jittery event can't swing the
    // acceleration wildly.
    this._speed = this._speed === undefined ? speed : this._speed + (speed - this._speed) * 0.5;

    const acceleration = 1 + this._speed * ACCEL_GAIN;

    if (!this._active) {
      this._active = true;
      this._goalZoom = map.getZoom();
      this._startZoom = this._goalZoom;
      map._stop();
      this._step();
    }

    const goal = this._goalZoom + delta * BASE_SENSITIVITY * acceleration;
    this._goalZoom = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, goal));

    clearTimeout(this._endTimer);
    this._endTimer = setTimeout(() => this._onWheelEnd(), 200);
  },

  _step() {
    const map = this._map;
    const current = map.getZoom();
    const diff = this._goalZoom - current;
    const settled = Math.abs(diff) < 0.001;
    const zoom = settled ? this._goalZoom : current + diff * 0.45;

    this._setZoomAroundNoReset(this._pivot, zoom);

    if (this._active || !settled) {
      this._raf = requestAnimationFrame(() => this._step());
    } else {
      this._raf = null;
      // Settled: fire the completion events Leaflet fires at the end of a
      // move ('moveend', plus 'zoomend' if zoom changed) so GridLayer fills
      // any skipped edge tiles and the shared renderer resyncs -- WITHOUT
      // going through Map#_resetView, whose 'viewprereset' makes GridLayer
      // drop and reload every tile. Harmless mid-gesture, but doing that once
      // the gesture is already settled is exactly what caused the grey flash.
      map._moveEnd(this._startZoom !== zoom);
    }
  },

  // Anchors `zoom` around a fixed container point without Map#setView, which
  // always routes through Map#_resetView and re-fetches every tile via
  // 'viewreset'. Map#_move (used by Leaflet's own pinch handler) only fires
  // 'zoom'/'move', which GridLayer treats as a cheap CSS rescale, fetching
  // new tiles only once the rounded zoom crosses an integer level.
  _setZoomAroundNoReset(containerPoint, zoom) {
    const map = this._map;
    const scale = map.getZoomScale(zoom);
    const viewHalf = map.getSize().divideBy(2);
    const centerOffset = containerPoint.subtract(viewHalf).multiplyBy(1 - 1 / scale);
    const newCenter = map.containerPointToLatLng(viewHalf.add(centerOffset));
    map._move(newCenter, zoom, { pinch: true, round: false });
  },

  _onWheelEnd() {
    this._active = false;
    this._speed = 0;
    this._lastTime = null;
  },
});

map.addHandler('smoothWheelZoom', L.Map.SmoothWheelZoom);
map.smoothWheelZoom.enable();
