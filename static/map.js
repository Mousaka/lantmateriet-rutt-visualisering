const MIN_ZOOM = 0;
const MAX_ZOOM = 18;

// Zoom change per unit of wheel delta (as reported by L.DomEvent.getWheelDelta)
// for slow, steady scrolling. A quick swipe/flick multiplies this by an
// acceleration factor derived from how fast the wheel/trackpad is moving.
const BASE_SENSITIVITY = 0.005;
// How strongly wheel speed (delta px per ms) amplifies the zoom rate. Higher
// means a fast flick zooms proportionally further past what its raw distance
// would give a slow scroll.
const ACCEL_GAIN = 1.6;

// Trackpad pinch (and ctrl+wheel) is reported to the browser as a 'wheel'
// event with ctrlKey set, but its deltaY is on a much smaller scale than a
// same-feeling two-finger scroll -- browsers encode it as a rate of scale
// change rather than a scroll distance. Left untouched, that tiny delta feeds
// straight into BASE_SENSITIVITY/ACCEL_GAIN below and reads as both sluggish
// and non-accelerating, even for a fast pinch. Scaling it up here (applied to
// the same delta used for both the zoom step and the speed/acceleration calc)
// brings pinch in line with scroll rather than needing a second tuned curve.
const PINCH_DELTA_MULTIPLIER = 8;

// Every vector layer that needs per-frame re-projection during a smooth zoom
// gesture (see the 'zoom' handler registered by trackZoomSyncedLayer below)
// instead of being left to Leaflet's CSS-transform preview. All such layers
// share Leaflet's single default SVG renderer per pane, so resyncing that
// renderer's transform fixes the container for all of them -- but each
// layer's own points still need re-projecting individually, so every one
// must be tracked here too or it'll keep rendering at its stale
// (pre-gesture) projection until the gesture ends.
const zoomSyncedLayers = new Set();

// Set from whichever vector layer is added to the map first (see
// trackZoomSyncedLayer), so the smooth zoom handler can resync it every
// frame -- see the 'zoom' handler for why.
let sharedRenderer = null;
let zoomResyncRegistered = false;

// Registers a layer for per-frame re-projection during a smooth zoom gesture,
// and -- on the very first call -- captures the shared SVG renderer and wires
// up the resync handler that keeps its transform pinned at scale 1.
//
// The handler must be registered right after this first layer's addTo() call
// so it runs after (and so undoes) the renderer's own 'zoom' listener, which
// addTo() just registered -- Leaflet fires listeners in registration order.
// Doing this lazily on first use (rather than unconditionally at startup)
// means it works whether the first vector layer on the map is a Strava
// activity or anything else, without depending on one being loaded by default.
function trackZoomSyncedLayer(layer) {
  zoomSyncedLayers.add(layer);
  if (zoomResyncRegistered) return;

  layer.eachLayer((l) => {
    if (l._renderer) sharedRenderer = l._renderer;
  });

  // 'zoom' fires per-frame not just from our own wheel handler but from any
  // Leaflet zoom driver that calls map._move with {pinch: true}, notably the
  // *built-in* touch-pinch handler -- so hooking the fix to the event itself
  // covers pinch zoom too. Unlike tiles, redrawing a vector path is pure CPU
  // (re-project a few hundred points, no network), so it's cheap enough to
  // do every frame. (Dense layers -- e.g. a Strava activity recorded at 1Hz
  // -- are decimated server-side before they ever reach here, see
  // strava_client._simplify, so this stays cheap even for hour-long tracks.)
  map.on('zoom', () => {
    // Resync the renderer's own zoom/center reference to *now*, so its
    // container transform collapses back to scale 1 -- otherwise it'd keep
    // applying a leftover CSS scale on top of paths we've just re-projected
    // at the true current zoom, doubling the distortion instead of removing
    // it. All vector layers share this one renderer (Leaflet's default
    // per-pane SVG renderer), so resyncing it once here covers every layer
    // in zoomSyncedLayers.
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
  // Leaflet's default SVG renderer only pre-renders vector paths (our GPX/
  // Strava routes) within a padding of 10% of the viewport size beyond what's
  // currently visible. Panning further than that buffer before the renderer's
  // next 'moveend' redraw briefly clips the route -- it visibly vanishes at
  // the pan's leading edge and pops back in once the redraw catches up. A
  // bigger padding here (a fraction of viewport size, per side) pre-renders
  // well past what's in view so ordinary panning stays inside the buffer.
  renderer: L.svg({ padding: 2 }),
}).setView([62.5, 15.0], 5); // default view covering all of Sweden

L.tileLayer('/tiles/{z}/{x}/{y}.png', {
  minZoom: MIN_ZOOM,
  maxZoom: MAX_ZOOM,
  maxNativeZoom: 15, // Lantmäteriet's topowebb layer has no tiles past zoom 15;
                      // Leaflet upscales the z=15 tiles instead of requesting z>15.
  attribution: 'Lantmäteriet, CC0',
}).addTo(map);

// Strava button (top-right): connects the app to Strava if not connected yet,
// otherwise expands a discreet list of the athlete's last 10 activities --
// clicking one draws its route on the map alongside the GPX track, in
// Strava's brand orange so the two are easy to tell apart. A "paste a URL
// instead" link inside the panel keeps the original manual flow available
// for activities outside the last 10 (e.g. someone else's, or older).
//
// Multiple activities can be shown at once (e.g. the days of a multi-day
// trip) -- selectedActivities maps each shown activity's id (as a string,
// since it's used as a Map key sourced from both JSON numbers and the paste
// flow's free-text input) to its drawn layer, so a second click on an
// already-selected item can find and remove just that one.
let selectedActivities = new Map();
let activitiesCache = null; // fetched once per page load; null = not yet fetched, or last fetch failed
let panelExpanded = false;

// IDs returned by the most recent "Area activities" search, so its "Clear"
// button can undo exactly that search's matches without touching anything
// selected some other way (top-10 list, paste-URL).
let lastAreaMatchIds = [];
let areaPanelExpanded = false;

const STRAVA_COLOR = '#FC4C02';
const STRAVA_HOVER_COLOR = '#FF8A3D';
const STRAVA_LINE_WEIGHT = 3;
// Leaflet hit-tests the actual rendered stroke, so a route drawn at
// STRAVA_LINE_WEIGHT alone is fiddly to click precisely. Each route is drawn
// as two overlaid polylines: the visible one at STRAVA_LINE_WEIGHT, plus a
// near-invisible one that does the actual hover/click handling, padded this
// many px on *each* side of the visible line (a stroke's weight is centered
// on the path, so the hit line's weight adds 2x this) -- see addStravaRoute.
const STRAVA_CLICK_PADDING = 12;

// A Leaflet popup stops its own wheel/touchstart events from ever reaching
// the map (see DivOverlay._initLayout's disableScrollPropagation and
// disableClickPropagation calls), so a scroll or pinch that happens to start
// over the info box would otherwise do nothing instead of zooming the map --
// surprising for a small info box with no scrollable content of its own.
// stopPropagation only blocks the event from reaching *other* elements
// (namely the map container, where our zoom handlers listen); it doesn't
// stop other listeners bound to this same popup container, so forwarding the
// event straight to the map's active zoom handler here still works even
// though the event itself is stuck. The container is reused across
// open/close cycles of the same popup, so a guard flag keeps this from
// wiring the same container twice.
map.on('popupopen', (e) => {
  const container = e.popup._container;
  if (container._zoomForwardBound) return;
  container._zoomForwardBound = true;

  // Leaflet blocks wheel propagation specifically at the popup's inner
  // content node, while it blocks touchstart at the outer container -- so
  // wheel needs forwarding wired at both levels to cover the content area as
  // well as the close button/tip/padding around it, but touchstart only
  // needs the outer container.
  const forwardWheel = (we) => map.smoothWheelZoom._onWheel(we);
  L.DomEvent.on(container, 'wheel', forwardWheel);
  L.DomEvent.on(e.popup._contentNode, 'wheel', forwardWheel);
  L.DomEvent.on(container, 'touchstart', (te) => map.touchZoom._onTouchStart(te));
});

// Renders start_date_local as a plain calendar date, sidestepping timezone
// conversion entirely -- Strava's start_date_local is already the activity's
// local time but (confusingly) suffixed like UTC, so parsing it as a full
// Date and letting the browser convert timezones could shift it a day near
// midnight. Building the Date from just the Y/M/D components avoids that.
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

// Adds (or subtracts) whole calendar months to a Date, clamping the day if
// the target month is shorter (e.g. Mar 31 - 1 month -> Feb 28/29) rather
// than overflowing into the following month -- mirrors strava_client.add_months
// so the date input's default lines up with what the backend actually
// searches. Works in UTC throughout, consistent with toISOString()-based
// date values elsewhere in this file.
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

  return `
    <div style="font-family: sans-serif; font-size: 12px; min-width: 150px;">
      <div style="font-weight: bold; margin-bottom: 4px;">${name}</div>
      <div style="color: #666; margin-bottom: 4px;">${date} · ${type}</div>
      <div>Distance: ${distance}</div>
      <div>Duration: ${duration}</div>
      <div>Elevation gain: ${elevation}</div>
    </div>
  `;
}

let stravaPanelEl = null;
let stravaStatusEl = null;
let stravaListEl = null;

let areaButtonEl = null;
let areaPanelEl = null;
let areaFindButtonEl = null;
let areaClearButtonEl = null;
let areaDateInputEl = null;
let areaStatusEl = null;

// Refits the view to the union of every currently-shown route, so adding
// another day's activity zooms out (and re-centers) to keep the whole
// multi-day adventure in frame instead of just the most recently added leg.
function fitToSelectedRoutes() {
  const bounds = L.latLngBounds([]);
  selectedActivities.forEach((layer) => bounds.extend(layer.getBounds()));
  // A little padding so the outermost routes aren't flush against the edge
  // of the viewport.
  if (bounds.isValid()) map.fitBounds(bounds, { padding: [30, 30] });
}

// fit=false lets a batch of additions (e.g. an area search matching several
// activities) skip the auto-fit on every single one -- each call's animated
// fitBounds would otherwise interrupt the previous one's, since they all fire
// back-to-back as each activity's fetch resolves, settling on whichever
// route happened to load last instead of the union of all of them. The
// caller does one fitToSelectedRoutes() itself once the whole batch is in.
function addStravaRoute(activityId, geojson, { fit = true } = {}) {
  const latlngs = geojson.geometry.coordinates.map(([lon, lat]) => [lat, lon]);

  // Sits underneath the visible line as a border, so it only peeks out
  // around it instead of covering it. Hidden by default, shown only while
  // this route's popup is open, to set the selected route apart from one
  // that's merely hovered.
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

  // Opacity is kept just above zero rather than exactly 0 -- some browsers
  // stop hit-testing a stroke once its paint is fully transparent, which
  // would make this line invisible to the mouse as well as the eye.
  const hitLine = L.polyline(latlngs, {
    color: STRAVA_COLOR,
    weight: STRAVA_LINE_WEIGHT + STRAVA_CLICK_PADDING * 2,
    opacity: 0.01,
  });
  hitLine.on('mouseover', () => visibleLine.setStyle({ color: STRAVA_HOVER_COLOR }));
  hitLine.on('mouseout', () => visibleLine.setStyle({ color: STRAVA_COLOR }));
  hitLine.on('popupopen', () => selectedOutline.setStyle({ opacity: 1 }));
  hitLine.on('popupclose', () => selectedOutline.setStyle({ opacity: 0 }));
  hitLine.bindPopup(buildActivityPopupHtml(geojson.properties || {}));
  // A click anywhere in the hit line's wide padding still opens the popup at
  // the exact clicked pixel by default, which points the popup's tip off to
  // the side of the actual route whenever the click landed off the visible
  // line. Snap it to the closest point on the line itself instead, right
  // after the default open (which bindPopup already wired above).
  hitLine.on('click', (e) => {
    const closest = hitLine.closestLayerPoint(map.latLngToLayerPoint(e.latlng));
    if (closest) hitLine.getPopup().setLatLng(map.layerPointToLatLng(closest));
  });

  const layer = L.featureGroup([selectedOutline, visibleLine, hitLine]).addTo(map);
  trackZoomSyncedLayer(layer);
  selectedActivities.set(String(activityId), layer);
  if (fit) fitToSelectedRoutes();
}

function removeStravaRoute(activityId) {
  const key = String(activityId);
  const layer = selectedActivities.get(key);
  if (!layer) return;

  zoomSyncedLayers.delete(layer);
  map.removeLayer(layer);
  selectedActivities.delete(key);
  fitToSelectedRoutes();
}

// Re-renders the activity list from the already-fetched cache so its
// checkmarks reflect the current selection -- a no-op if the list hasn't
// loaded yet (e.g. selection changed via the paste-URL flow before the list
// fetch resolved).
function refreshActivityListSelection() {
  if (activitiesCache !== null) renderActivityList(activitiesCache);
}

// ISO start_date_local strings sort correctly as plain strings, so no date
// parsing is needed here.
function sortActivitiesByDateDesc(activities) {
  return [...activities].sort((a, b) => (b.start_date_local || '').localeCompare(a.start_date_local || ''));
}

// Folds newly-found activities into the cached list (deduping by id, an area
// search can rediscover one already in the top-10 list) and re-sorts by date
// so area-search matches take their proper place among the top-10 instead of
// just being appended.
function mergeIntoActivitiesCache(newActivities) {
  const byId = new Map((activitiesCache || []).map((a) => [String(a.id), a]));
  newActivities.forEach((a) => byId.set(String(a.id), a));
  activitiesCache = sortActivitiesByDateDesc([...byId.values()]);
}

async function fetchAndAddRoute(input, { fit = true } = {}) {
  const resp = await fetch(`/strava/activity?input=${encodeURIComponent(input)}`);
  const body = await resp.json();
  if (!resp.ok) {
    alert(body.error || 'Failed to load that Strava activity.');
    return;
  }

  const activityId = body.properties.id;
  if (selectedActivities.has(String(activityId))) return; // already shown

  addStravaRoute(activityId, body, { fit });
  refreshActivityListSelection();
}

const StravaControl = L.Control.extend({
  options: { position: 'topright' },

  onAdd() {
    const container = L.DomUtil.create('div', 'strava-control');
    // Leaflet floats top-right controls (float: right), so this container
    // shrink-wraps to its widest child. Once the panel (220px) appears, a
    // block-level button would stretch to match and drift left with it --
    // flex + align-items keeps the button pinned to the right edge instead.
    container.style.display = 'flex';
    container.style.flexDirection = 'column';
    container.style.alignItems = 'flex-end';

    const button = L.DomUtil.create('button', 'strava-button', container);
    button.textContent = 'Strava';
    button.style.background = '#FC4C02';
    button.style.color = '#fff';
    button.style.border = 'none';
    button.style.borderRadius = '4px';
    button.style.padding = '6px 10px';
    button.style.fontFamily = 'sans-serif';
    button.style.fontSize = '13px';
    button.style.cursor = 'pointer';
    button.style.boxShadow = '0 1px 4px rgba(0,0,0,0.4)';

    // Starts hidden -- the panel must never auto-expand, including right
    // after the OAuth redirect back to '/', so the map-centric UI stays
    // uncluttered until the user deliberately clicks the button.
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

    stravaPanelEl = panel;
    stravaStatusEl = status;
    stravaListEl = list;

    // "Area activities" -- a second, independent entry point below the main
    // Strava button/panel: finds activities beyond the last 10 by testing
    // whether their route passes through the map's current viewport, for a
    // rolling one-month window starting from a chosen date. Matches feed into
    // the same selectedActivities/activitiesCache machinery as the top-10
    // list, so they show up (checked) in that same list and can be
    // deselected the same way.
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

async function onStravaButtonToggle() {
  const status = await fetch('/strava/status').then((r) => r.json());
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
    // Leave activitiesCache as null so the next expand retries instead of
    // caching a transient failure (e.g. a rate limit).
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
    details.textContent = `${activity.type} · ${activity.distance_km} km`;
    details.style.color = '#666';
    details.style.fontSize = '11px';

    L.DomEvent.on(item, 'mouseover', () => { item.style.background = '#fbe4d9'; });
    L.DomEvent.on(item, 'mouseout', () => { item.style.background = restingBackground; });
    L.DomEvent.on(item, 'click', () => onActivityItemClick(activity.id));
  });
}

// Selecting/deselecting doesn't collapse the panel -- picking several
// activities for the same multi-day trip is the common case, and closing
// the panel after every click would force a re-open for each one.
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
  // fit:false on each -- fitting once at the end (below) covers the whole
  // batch instead of racing an animated fitBounds per activity.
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
// Leaflet's built-in scroll-wheel handler snaps straight to the next whole zoom
// level on every tick. With zoomSnap:0 the map can instead sit at any fractional
// zoom: Leaflet keeps showing the nearest integer zoom's tiles, CSS-scaled, and
// only fetches a new tile layer once the (rounded) zoom actually changes. This
// handler drives that fractional zoom continuously off the wheel/trackpad,
// scaling the zoom rate by how fast the input is moving: a quick flick
// accelerates the zoom, while slow, steady scrolling stays close to the base
// linear rate.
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
    // The first tick of a gesture has no prior event to measure a real
    // interval against, so it can't be "fast" yet -- treat it as speed 0
    // rather than guessing a default dt, which would fake an acceleration
    // spike on every single isolated notch.
    const speed = this._lastTime ? Math.abs(delta) / Math.min(now - this._lastTime, 200) : 0;
    this._lastTime = now;

    // Smoothed (EMA) speed of the wheel motion, in delta-units per ms, so a
    // single jittery event can't swing the acceleration wildly.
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
      // The gesture is at rest: fire the same completion events Leaflet
      // itself fires at the end of a move ('moveend', plus 'zoomend' if the
      // zoom actually changed) so GridLayer fills in any edge tiles the
      // per-frame preview skipped and the shared vector renderer resyncs -- WITHOUT
      // going through Map#_resetView. _resetView fires 'viewprereset' first,
      // which GridLayer handles via _invalidateAll: it deletes every zoom
      // level and every tile outright, forcing a full reload from scratch.
      // That's harmless mid-gesture (there's no visible tile to lose), but
      // doing it once the gesture is already settled and every tile is
      // sitting there loaded is exactly what caused a grey flash right as
      // zooming came to a stop.
      map._moveEnd(this._startZoom !== zoom);
    }
  },

  // Anchors `zoom` around a fixed container point without going through
  // Map#setView -- setView (even with animate:false) always routes through
  // Map#_resetView, which unconditionally re-centers the map pane and fires
  // 'viewreset', causing every tile layer to drop and re-fetch all of its
  // tiles. Doing that on every animation frame of a zoom gesture is what
  // made tiles flash grey while zooming. Map#_move (the same private method
  // Leaflet's own pinch-zoom handler uses per touchmove) only fires 'zoom'/
  // 'move', which GridLayer treats as a cheap CSS-transform rescale of its
  // already-loaded tiles -- it only fetches/prunes tiles once the *rounded*
  // zoom actually crosses an integer level.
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
