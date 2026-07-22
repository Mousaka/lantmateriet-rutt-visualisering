const map = L.map('map').setView([63.0, 12.5], 10); // rough default center over the Helags area

L.tileLayer('/tiles/{z}/{x}/{y}.png', {
  maxZoom: 18,
  maxNativeZoom: 15, // Lantmäteriet's topowebb layer has no tiles past zoom 15;
                      // Leaflet upscales the z=15 tiles instead of requesting z>15.
  attribution: 'Lantmäteriet, CC0',
}).addTo(map);

fetch('/route.geojson')
  .then((r) => r.json())
  .then((geojson) => {
    const layer = L.geoJSON(geojson, { style: { color: 'red', weight: 3 } }).addTo(map);
    map.fitBounds(layer.getBounds());
  });
