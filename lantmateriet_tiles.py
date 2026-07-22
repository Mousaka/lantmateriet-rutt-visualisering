import xml.etree.ElementTree as ET
import requests
from requests.auth import HTTPBasicAuth


def get_tile_url(username, password):
    caps_url = (
        "https://maps.lantmateriet.se/open/topowebb-ccby/v1/wmts"
        "?request=GetCapabilities&version=1.0.0&service=wmts"
    )
    resp = requests.get(caps_url, auth=HTTPBasicAuth(username, password))
    resp.raise_for_status()

    root = ET.fromstring(resp.content)
    ns = {
        'wmts': 'http://www.opengis.net/wmts/1.0',
        'ows': 'http://www.opengis.net/ows/1.1',
    }
    for layer in root.findall('.//wmts:Layer', ns):
        ident = layer.find('ows:Identifier', ns)
        if ident is None or 'topowebb' not in ident.text.lower():
            continue
        if 'nedtonad' in ident.text.lower():
            # "nedtonad" is the toned-down/faded variant meant as a backdrop
            # layer for overlays - skip it in favor of the full-color map.
            continue
        for res in layer.findall('wmts:ResourceURL', ns):
            if res.get('format') == 'image/png':
                template = res.get('template')
                # Convert OGC placeholders to contextily format
                template = template.replace('{TileMatrixSet}', '3857')
                template = template.replace('{TileMatrix}', '{z}')
                template = template.replace('{TileRow}', '{y}')
                template = template.replace('{TileCol}', '{x}')
                return template

    raise ValueError("Could not find topowebb PNG tile URL in WMTS capabilities")
