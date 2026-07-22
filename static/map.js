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

// Set once the GPX overlay has loaded (see the fetch() below), so the smooth
// zoom handler can re-project it every frame instead of leaving it to
// Leaflet's CSS-transform preview.
let gpxLayer = null;
let gpxRenderer = null;

// Every vector layer that needs the same per-frame re-projection during a
// smooth zoom gesture (see the 'zoom' handler below). GPX and Strava layers
// share Leaflet's single default SVG renderer per pane, so resyncing that
// renderer's transform (via gpxRenderer) fixes the container for all of
// them -- but each layer's own points still need re-projecting individually,
// so every layer drawn on top of the GPX track must be tracked here too or
// it'll keep rendering at its stale (pre-gesture) projection until the
// gesture ends.
const zoomSyncedLayers = new Set();

const map = L.map('map', {
  minZoom: MIN_ZOOM,
  maxZoom: MAX_ZOOM,
  zoomSnap: 0, // allow fractional zoom so tiles can be CSS-scaled between integer levels
  zoomDelta: 1, // +/- buttons and keyboard zoom still step by a whole level
  scrollWheelZoom: false, // replaced by L.Map.SmoothWheelZoom below
}).setView([63.0, 12.5], 10); // rough default center over the Helags area

L.tileLayer('/tiles/{z}/{x}/{y}.png', {
  minZoom: MIN_ZOOM,
  maxZoom: MAX_ZOOM,
  maxNativeZoom: 15, // Lantmäteriet's topowebb layer has no tiles past zoom 15;
                      // Leaflet upscales the z=15 tiles instead of requesting z>15.
  attribution: 'Lantmäteriet, CC0',
}).addTo(map);

// Strava button (top-right): connects the app to Strava if not connected yet,
// otherwise prompts for an activity URL/ID and draws its route on the map
// alongside the GPX track, in Strava's brand orange so the two are easy to
// tell apart.
let stravaLayer = null;

const StravaControl = L.Control.extend({
  options: { position: 'topright' },

  onAdd() {
    const button = L.DomUtil.create('button', 'strava-button');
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

    L.DomEvent.disableClickPropagation(button);
    L.DomEvent.on(button, 'click', onStravaButtonClick);

    return button;
  },
});

map.addControl(new StravaControl());

async function onStravaButtonClick() {
  const status = await fetch('/strava/status').then((r) => r.json());
  if (!status.connected) {
    window.location.href = '/strava/connect';
    return;
  }

  const input = window.prompt('Paste a Strava activity URL or ID:');
  if (!input) return;

  const resp = await fetch(`/strava/activity?input=${encodeURIComponent(input)}`);
  const body = await resp.json();
  if (!resp.ok) {
    alert(body.error || 'Failed to load that Strava activity.');
    return;
  }

  if (stravaLayer) {
    zoomSyncedLayers.delete(stravaLayer);
    map.removeLayer(stravaLayer);
  }
  stravaLayer = L.geoJSON(body, { style: { color: '#FC4C02', weight: 3 } }).addTo(map);
  zoomSyncedLayers.add(stravaLayer);
  map.fitBounds(stravaLayer.getBounds());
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

    const delta = L.DomEvent.getWheelDelta(e);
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
      // per-frame preview skipped and the GPX renderer resyncs -- WITHOUT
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

fetch('/route.geojson')
  .then((r) => r.json())
  .then((geojson) => {
    gpxLayer = L.geoJSON(geojson, { style: { color: 'red', weight: 3 } }).addTo(map);
    gpxLayer.eachLayer((l) => {
      gpxRenderer = l._renderer;
    });
    zoomSyncedLayers.add(gpxLayer);
    map.fitBounds(gpxLayer.getBounds());

    // The GPX polyline's SVG renderer reacts to the map's 'zoom' event by
    // CSS-scaling its whole <svg> container (see Leaflet's Renderer._onZoom)
    // -- that's what stretches the stroke into a fat, blurry line while
    // zooming. 'zoom' fires per-frame not just from our own wheel handler
    // above but from any Leaflet zoom driver that calls map._move with
    // {pinch: true}, notably the *built-in* touch-pinch handler -- so
    // hooking the fix to the event itself, rather than only calling it from
    // the wheel handler's _step(), covers pinch zoom too. This listener must
    // be registered after addTo() above so it runs after (and so undoes)
    // the renderer's own 'zoom' listener, which addTo() just registered --
    // Leaflet fires listeners in registration order. Unlike tiles, redrawing
    // a vector path is pure CPU (re-project a few hundred points, no
    // network), so it's cheap enough to do every frame and keep it crisp
    // throughout. (Dense layers -- e.g. a Strava activity recorded at 1Hz --
    // are decimated server-side before they ever reach here, see
    // strava_client._simplify, so this stays cheap even for hour-long tracks.)
    map.on('zoom', () => {
      // Resync the renderer's own zoom/center reference to *now*, so its
      // container transform collapses back to scale 1 -- otherwise it'd
      // keep applying a leftover CSS scale on top of paths we've just
      // re-projected at the true current zoom, doubling the distortion
      // instead of removing it. All vector layers share this one renderer
      // (Leaflet's default per-pane SVG renderer), so resyncing it once
      // here covers every layer in zoomSyncedLayers.
      gpxRenderer._update();
      gpxRenderer._updateTransform(gpxRenderer._center, gpxRenderer._zoom);

      zoomSyncedLayers.forEach((layer) => {
        layer.eachLayer((l) => {
          if (l._project) l._project();
          if (l._update) l._update();
        });
      });
    });
  });
