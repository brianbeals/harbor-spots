"""
Harbor Spots — Charlotte Harbor reef, ramp, and habitat map.

Pulls public Florida GIS layers via plain REST and renders a self-contained
Leaflet map:
  - FWC Artificial Reef Inventory (reefs, filtered to the county)
  - FWC Boat Ramp Inventory (county ramps; the origin ramp is chosen from it)
  - FL DEP Aquatic Preserves (polygons; each reef tagged by preserve)
  - FWC Seagrass Statewide (continuous / patchy beds; reefs tagged on-grass)

It ranks reefs by geodesic distance from a chosen boat ramp, reconciling the
layers' native Florida GDL Albers projection to WGS84 lat/lon on the server side,
and writes harbor_map.html.

Pure `requests` + `pandas`, no ArcGIS SDK and no API key — every source is public.

Run:
  pip install requests pandas pyyaml
  python3 harbor_spots.py
  open harbor_map.html

© Brian Beals, LLC · brianbeals.com
"""

import os
import math
import json

import requests
import pandas as pd
import yaml



# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

REEF_LAYER_URL = (
    "https://gis.myfwc.com/mapping/rest/services/Open_Data/"
    "Artificial_Reef_Locations_in_Florida/MapServer/12"
)

# A few real Charlotte Harbor ramps (approximate lat/lon). Pick one as the origin.
RAMPS = {
    "El Jobean":            (26.9583, -82.2078),
    "Placida / Eldred's":   (26.8430, -82.2630),
    "Ponce de Leon Park":   (26.9180, -82.0700),
    "Laishley Park":        (26.9280, -82.0490),
    "Port Charlotte Beach": (26.9830, -82.0780),
}

RADIUS_NM   = 20              # nautical miles to include, applied in the browser

# Magnetic variation for Charlotte Harbor, degrees WEST. Bearings are shown as
# magnetic because that is what a compass and a US chartplotter default to.
# magnetic = true + variation. Drifts roughly 0.1 deg a year; recheck occasionally
# at ngdc.noaa.gov/geomag/calculators/magcalc.shtml.
MAG_VAR_W   = 6.6

# Departure points that are not public boat ramps: marinas and a creek mouth.
# See origins.yml, which also records why private docks are never listed.
ORIGINS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "origins.yml")
COUNTIES    = ["Charlotte", "Lee"]   # Lee added for Pine Island Sound: Cabbage Key,
                                     # Burnt Store and the southern reefs sit below
                                     # the county line. Add 'Sarasota' to reach north.
COUNTY_WHERE = "County IN (" + ", ".join(f"'{c}'" for c in COUNTIES) + ")"

# Ramps get a tighter net than reefs. Adding Lee County brought the reefs we
# wanted and 117 ramps we did not: Caloosahatchee, Cape Coral canals, Estero Bay,
# Imperial River. Different boating areas entirely, and unusable in a dropdown.
#
# Two filters were tried and rejected before this one:
#   - Distance from the origin. Fails: Fort Myers and Cape Coral are only 16-20 nm
#     from Alligator Creek as the crow flies, but they are up a river.
#   - "Has reefs within range." Fails: Gulf reefs run the whole coast, so 110 of
#     117 ramps qualify. No discrimination at all.
#   - A WaterBodyName allowlist. Rejected: 25+ values with one-offs like
#     "Lemon Bay - Ainger Creek - Rocky Creek". Needs hand-maintenance forever.
#
# Geography is what actually separates them. The Charlotte Harbor / Pine Island
# Sound system lies north and west of the Caloosahatchee mouth. This box keeps 51
# ramps and drops 66. The southern edge is deliberately 26.45, not 26.52: at 26.52
# it clipped Monroe Canal Marina at St. James City, which is the south tip of Pine
# Island and genuinely Pine Island Sound water. The eastern edge stays at -82.00;
# relaxing it to -81.98 lets six Cape Coral canal ramps back in.
#
# Reefs are NOT filtered this way. They stay county-wide so a southern origin's
# range ring is not half empty.
RAMP_BOX = {"min_lat": 26.45, "max_lon": -82.00}

# FL DEP aquatic-preserve polygons (Milestone 3). Envelope filter keeps the
# payload to just the Charlotte Harbor / SW Florida preserves.
PRESERVE_QUERY = (
    "https://ca.dep.state.fl.us/arcgis/rest/services/OpenData/"
    "AQUATIC_PRESERVES/MapServer/0/query"
)
HARBOR_BBOX = "-82.75,26.40,-81.80,27.25"   # xmin,ymin,xmax,ymax (lon/lat)

# FWC Florida Boat Ramp Inventory (Milestone 3). Real ramps replace the
# hard-coded coordinates: we plot every county ramp and pick the origin from it.
RAMP_LAYER_URL = (
    "https://gis.myfwc.com/mapping/rest/services/Open_Data/"
    "FWC_Florida_Boat_Ramp_Inventory/MapServer/4"
)

# FWC statewide seagrass beds (Milestone 4). DESCRIPT = "Continuous Seagrass"
# or "Patchy (Discontinuous) Seagrass".
SEAGRASS_QUERY = (
    "https://gis.myfwc.com/hosting/rest/services/Open_Data/"
    "Seagrass_Statewide/MapServer/15/query"
)

# FWC State Boating Safety Zones = Boating Restricted Areas (FAC 68D-24):
# idle-speed, slow-speed/minimum-wake, and other regulated-operation polygons.
# Same envelope-filtered GeoJSON pattern as preserves/seagrass.
ZONES_QUERY = (
    "https://gis.myfwc.com/hosting/rest/services/Open_Data/"
    "State_Boating_Safety_Zones_Florida/MapServer/10/query"
)

# FWC State Manatee Protection Zones (FAC 68C-22): seasonal and year-round
# speed zones set to protect manatees. Separate rule chapter and dataset from
# the general boating safety zones above, so it's its own overlay.
MANATEE_QUERY = (
    "https://gis.myfwc.com/hosting/rest/services/Open_Data/"
    "State_Manatee_Protection_Zones_in_Florida/MapServer/9/query"
)


# ---------------------------------------------------------------------------
# Distance helper (geodesic, no extra dependencies)
# ---------------------------------------------------------------------------

def load_origins():
    """Curated departure points (marinas, creek mouth) merged with the FWC ramps.

    Kept in YAML rather than fetched from a GIS layer: "a marina people actually
    leave from" is an editorial call no dataset encodes, the entries never move,
    and the build already depends on five external services. The file's comments
    carry the rule that private docks are never listed, which is why this is YAML
    and not JSON.
    """
    if not os.path.exists(ORIGINS_FILE):
        print(f"(No {os.path.basename(ORIGINS_FILE)}; ramps only.)")
        return []
    with open(ORIGINS_FILE) as fh:
        data = yaml.safe_load(fh) or {}
    out = []
    for e in data.get("origins", []):
        if e.get("lat") is None or e.get("lon") is None:
            continue
        out.append({
            "name": str(e.get("name") or "Origin"),
            "lat": float(e["lat"]),
            "lon": float(e["lon"]),
            "kind": str(e.get("kind") or "marina"),
            "water": str(e.get("water") or ""),
            "def": bool(e.get("default")),
        })
    print(f"Loaded {len(out)} curated origins from origins.yml.")
    return out


def haversine_nm(lat1, lon1, lat2, lon2):
    """Great-circle distance in nautical miles between two lat/lon points.

    This is the correct way to measure distance on lat/lon (geographic) data.
    When you move to planar operations in Milestone 3 (buffers, overlays), you
    project to a flat CRS first (e.g. Florida State Plane West, EPSG 2882) so
    units come out in feet and area math is valid. For point-to-point distance,
    geodesic like this is both simpler and more accurate.
    """
    r_nm = 3440.065  # earth radius in nautical miles
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return r_nm * 2 * math.asin(math.sqrt(a))


# ---------------------------------------------------------------------------
# Feature-layer query (plain REST, no arcgis SDK)
# ---------------------------------------------------------------------------

def query_features(layer_url, where, out_fields):
    """Return a list of attribute dicts from an ArcGIS feature layer.

    Uses the layer's REST /query endpoint directly. Both the reef and ramp
    layers carry lat/lon as plain fields, so we skip geometry entirely. This
    keeps the whole script on `requests` + `pandas` with no SDK dependency,
    so it runs anywhere (including CI) with no API key.
    """
    r = requests.get(
        f"{layer_url}/query",
        params={
            "where": where,
            "outFields": out_fields,
            "outSR": "4326",
            "returnGeometry": "false",
            "f": "json",
        },
        timeout=90,
    )
    r.raise_for_status()
    return [f["attributes"] for f in r.json().get("features", [])]


# ---------------------------------------------------------------------------
# Aquatic preserves + point-in-polygon (Milestone 3)
# ---------------------------------------------------------------------------

def fetch_preserves(bbox):
    """Pull aquatic-preserve polygons intersecting bbox, as GeoJSON (WGS84).

    Uses a plain REST call (requests) rather than the arcgis SDK. Mixing the
    SDK with raw REST is normal integration work, and here it keeps the polygon
    payload small via the envelope filter plus maxAllowableOffset (which asks the
    server to generalize the shorelines so the map stays light).
    """
    params = {
        "where": "1=1",
        "geometry": bbox,
        "geometryType": "esriGeometryEnvelope",
        "inSR": "4326",
        "outSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": "NAME,COUNTIES",
        "returnGeometry": "true",
        "maxAllowableOffset": "0.0004",   # ~40 m; generalizes the boundary
        "geometryPrecision": "5",
        "f": "geojson",
    }
    r = requests.get(PRESERVE_QUERY, params=params, timeout=60)
    r.raise_for_status()
    return r.json()   # a GeoJSON FeatureCollection


def fetch_seagrass(bbox):
    """Pull seagrass beds intersecting bbox, as GeoJSON (WGS84).

    Same pattern as the preserves. Seagrass is far more detailed, so the
    generalization offset is larger and we keep only the classification field.
    """
    params = {
        "where": "1=1",
        "geometry": bbox,
        "geometryType": "esriGeometryEnvelope",
        "inSR": "4326",
        "outSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": "DESCRIPT",
        "returnGeometry": "true",
        "maxAllowableOffset": "0.0006",
        "geometryPrecision": "5",
        "f": "geojson",
    }
    r = requests.get(SEAGRASS_QUERY, params=params, timeout=90)
    r.raise_for_status()
    return r.json()


def fetch_zones(bbox):
    """Pull boating restricted/speed-zone polygons intersecting bbox, as GeoJSON.

    Same envelope-filtered REST call as the preserves. Keeps the fields that make
    a useful popup: area name, the restriction (e.g. Idle Speed, Slow Speed
    Minimum Wake), the short condition text, and the implementation date.
    """
    params = {
        "where": "1=1",
        "geometry": bbox,
        "geometryType": "esriGeometryEnvelope",
        "inSR": "4326",
        "outSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": "AREA_NAME,RESTRICTION,CON_SHORT,DATE_IMP",
        "returnGeometry": "true",
        "maxAllowableOffset": "0.0002",   # ~20 m; zones are small, keep detail
        "geometryPrecision": "5",
        "f": "geojson",
    }
    r = requests.get(ZONES_QUERY, params=params, timeout=60)
    r.raise_for_status()
    return r.json()


def fetch_manatee(bbox):
    """Pull manatee protection-zone polygons intersecting bbox, as GeoJSON.

    Same envelope-filtered REST call. Keeps the restriction text (TEXT_68C),
    the zone class (MASTER_CL), and the county for the popup.
    """
    params = {
        "where": "1=1",
        "geometry": bbox,
        "geometryType": "esriGeometryEnvelope",
        "inSR": "4326",
        "outSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": "MASTER_CL,TEXT_68C,COUNTY",
        "returnGeometry": "true",
        "maxAllowableOffset": "0.0003",   # ~30 m; some manatee zones are large
        "geometryPrecision": "5",
        "f": "geojson",
    }
    r = requests.get(MANATEE_QUERY, params=params, timeout=90)
    r.raise_for_status()
    return r.json()


def _preserve_index(geojson, field="NAME"):
    """Flatten GeoJSON features into [{name, polys}] for fast point tests.

    Each `polys` entry is one polygon: [outer_ring, hole_ring, ...]. A
    MultiPolygon contributes several such entries. `field` is the property
    used as the label (NAME for preserves, DESCRIPT for seagrass).
    """
    idx = []
    for feat in geojson.get("features", []):
        name = (feat.get("properties") or {}).get(field) or ""
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates") or []
        if gtype == "Polygon":
            polys = [coords]
        elif gtype == "MultiPolygon":
            polys = coords
        else:
            polys = []
        idx.append({"name": name, "polys": polys})
    return idx


def _in_ring(x, y, ring):
    """Ray-casting point-in-polygon for a single ring of [lon, lat] pairs."""
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > y) != (yj > y)) and \
           (x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-15) + xi):
            inside = not inside
        j = i
    return inside


def _in_polygon(x, y, poly):
    """poly = [outer, hole1, ...]. Inside outer and outside every hole."""
    if not poly or not _in_ring(x, y, poly[0]):
        return False
    return not any(_in_ring(x, y, hole) for hole in poly[1:])


def preserve_for_point(lon, lat, index):
    """Return the name of the preserve containing (lon, lat), or ''."""
    for p in index:
        for poly in p["polys"]:
            if _in_polygon(lon, lat, poly):
                return p["name"]
    return ""


# ---------------------------------------------------------------------------
# Map output (self-contained Leaflet HTML; open in a browser)
# ---------------------------------------------------------------------------

MAP_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='6' fill='%231E3A5F'/%3E%3Ctext x='16' y='15' text-anchor='middle' dominant-baseline='central' fill='white' font-family='system-ui' font-size='16' font-weight='800'%3EBB%3C/text%3E%3C/svg%3E">
<title>Harbor Spots &middot; Charlotte Harbor</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta property="og:type" content="website">
<meta property="og:title" content="Harbor Spots &middot; Charlotte Harbor">
<meta property="og:description" content="Artificial reefs, boat ramps, aquatic preserves, seagrass, and manatee and speed zones within 20 nm of Charlotte Harbor. Rebuilt weekly from live FWC and FL DEP layers.">
<meta property="og:url" content="https://harbor.brianbeals.com/">
<meta property="og:image" content="https://harbor.brianbeals.com/og-card.png">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta name="twitter:card" content="summary_large_image">
<link rel="canonical" href="https://harbor.brianbeals.com/">
<script defer src="https://static.cloudflareinsights.com/beacon.min.js" data-cf-beacon='{"token": "885b335369c14150a26e2457e10607ff"}'></script>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>html,body,#map{height:100%;margin:0} .lgnd{position:absolute;z-index:1000;bottom:12px;left:12px;background:#fff;padding:8px 10px;font:12px system-ui;border-radius:6px;box-shadow:0 1px 4px rgba(0,0,0,.3);max-width:340px}
.cred{margin-top:8px;padding-top:7px;border-top:1px solid #e5e8ec;font-size:11px;line-height:1.45;color:#6B7280}
.plan{margin-top:6px;color:#1A1A2A;font-weight:600}
.cred .brand{display:flex;align-items:flex-start;gap:5px;margin-top:3px;color:#1E3A5F;font-weight:600}
.cred .brand svg{flex:0 0 auto;margin-top:1px}
.cred a{color:#1B6CA8;font-weight:600;text-decoration:underline}
.cred a:hover{text-decoration:underline}
.ctl{position:absolute;z-index:1000;top:12px;right:12px;background:#fff;padding:9px 11px;font:12px system-ui;border-radius:6px;box-shadow:0 1px 4px rgba(0,0,0,.3);max-width:260px}
.ctl label{display:block;font-weight:600;color:#1E3A5F;margin-bottom:4px;font-size:11px;text-transform:uppercase;letter-spacing:.04em}
.ctl select{width:100%;font:13px system-ui;padding:4px 6px;border:1px solid #cfd8e3;border-radius:4px;background:#fff;color:#1A1A2A}
.ctl .meta{margin-top:6px;font-size:11px;line-height:1.45;color:#6B7280}
.cond{margin-top:8px;padding-top:7px;border-top:1px solid #e5e8ec;font-size:11px;line-height:1.5;color:#1A1A2A;display:none}
.cond .hdr{display:flex;align-items:center;gap:5px;font-weight:600;margin-bottom:2px}
.cond .dot{width:8px;height:8px;border-radius:50%;flex:0 0 auto}
.cond .good .dot,.cond.good .dot{background:#1E8449}
.cond.caution .dot{background:#D4AC0D}
.cond.marginal .dot{background:#C0392B}
.cond.no-go .dot{background:#922B21;box-shadow:0 0 0 2px #F5B7B1}
.cond.no-go .hdr{color:#922B21}
.cond.stale .dot{background:#8A8F98}
.cond .det{color:#6B7280}
.cond a{color:#1B6CA8;font-weight:600;text-decoration:underline}
.cond a:hover{text-decoration:underline}
.sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.ctl select:focus-visible,.reefs button:focus-visible,.reefs summary:focus-visible,.lgnd a:focus-visible,.cond a:focus-visible{outline:2px solid #1E3A5F;outline-offset:2px}
.leaflet-container:focus-visible{outline:3px solid #1E3A5F;outline-offset:-3px}
.reefs{margin-top:8px;padding-top:7px;border-top:1px solid #e5e8ec}
.reefs summary{cursor:pointer;font-weight:600;color:#1E3A5F;font-size:12px}
.reefs ol{list-style:none;margin:6px 0 0;padding:0;max-height:38vh;overflow-y:auto}
.reefs li{margin:0}
.reefs button{display:block;width:100%;text-align:left;background:none;border:0;border-radius:4px;padding:4px 4px;font:12px system-ui;color:#1A1A2A;cursor:pointer}
.reefs button:hover{background:#eef3f8}
.reefs .rd{color:#4B5563}</style>
</head>
<body>
<main class="ctl">
  <h1 class="sr-only">Harbor Spots: artificial reefs, boat ramps, and regulated zones around Charlotte Harbor, Florida</h1>
  <label for="origin">Departing from</label>
  <select id="origin"></select>
  <div class="meta" id="ometa" aria-live="polite"></div>
  <details class="reefs" id="reefbox">
    <summary id="reefsum">Reefs in range</summary>
    <ol id="reeflist" aria-label="Reefs in range, nearest first"></ol>
  </details>
  <div class="cond" id="cond"></div>
</main>
<div id="map" role="region" aria-label="Map of reefs, ramps, preserves, seagrass, and speed and manatee zones. Every reef is also listed in the Reefs in range panel."></div>
<aside class="lgnd" aria-label="Legend and credits"><b id="lgnd-origin">__RAMP__</b><br><span id="lgnd-count">reefs within __RADNM__ nm</span><br><span aria-hidden="true" style="color:#E74C3C">&#9679;</span> selected origin &nbsp; <span aria-hidden="true" style="color:#1D9E75">&#9679;</span> marina / creek<br><span aria-hidden="true" style="color:#F39C12">&#9679;</span> boat ramp &nbsp; <span aria-hidden="true" style="color:#2E86C1">&#9679;</span> reef &nbsp; <span aria-hidden="true" style="color:#2874A6">&#9633;</span> preserve<br><span aria-hidden="true" style="color:#4CA64C">&#9632;</span> continuous grass &nbsp; <span aria-hidden="true" style="color:#C9E68A">&#9632;</span> patchy grass<br><span aria-hidden="true" style="color:#D6336C">&#9632;</span> restricted / speed zone<br><span aria-hidden="true" style="color:#845EF7">&#9632;</span> manatee zone
<div class="plan">For planning, not navigation. Check posted signs and official FWC and NOAA charts.</div>
<div class="cred">Live FWC, FL DEP, and NOAA feature services &middot; spatial joins &middot; rebuilt weekly
<div class="brand"><svg viewBox="0 0 32 32" width="14" height="14" aria-hidden="true" focusable="false"><rect width="32" height="32" rx="6" fill="#1E3A5F"/><text x="16" y="15" text-anchor="middle" dominant-baseline="central" fill="#fff" font-family="-apple-system,system-ui,sans-serif" font-size="16" font-weight="800" letter-spacing="-0.04em">BB</text></svg><span>&copy; Brian Beals &middot; <a href="https://brianbeals.com">brianbeals.com</a></span></div></div></aside>
<script>
var reefs = __DATA__;
var preserves = __PRESERVES__;
var seagrass = __SEAGRASS__;
var zones = __ZONES__;
var manatee = __MANATEE__;
var ramps = __RAMPS__;
var curated = __ORIGINS__;
var origin = [__LAT__, __LON__];
var map = L.map('map').fitBounds([[__S__, __W__], [__N__, __E__]]);
L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',
  {maxZoom:19, attribution:'&copy; OpenStreetMap'}).addTo(map);
try {
  L.geoJSON(seagrass, {style:function(f){
    var d=(f.properties&&f.properties.DESCRIPT)||'';
    var col = d.indexOf('Continuous')>=0 ? '#4CA64C' : '#C9E68A';
    return {color:col, weight:0, fillColor:col, fillOpacity:0.5};
  }, onEachFeature:function(f,l){l.bindPopup((f.properties&&f.properties.DESCRIPT)||'Seagrass');}}).addTo(map);
} catch(e) { console.error('seagrass layer failed:', e); }
try {
  L.geoJSON(preserves, {style:{color:'#2874A6', weight:1.5, fill:false},
    onEachFeature:function(f,l){l.bindPopup((f.properties&&f.properties.NAME)||'Aquatic Preserve');}}).addTo(map);
} catch(e) { console.error('preserve layer failed:', e); }
try {
  L.geoJSON(manatee, {style:{color:'#5F3DC4', weight:1, fillColor:'#845EF7', fillOpacity:0.22},
    onEachFeature:function(f,l){
      var p=f.properties||{};
      var rest=p.TEXT_68C||p.MASTER_CL||'Manatee Protection Zone';
      var cty=p.COUNTY?'<br><i>'+p.COUNTY+' County</i>':'';
      l.bindPopup('<b>Manatee Zone</b><br>'+rest+cty);
    }}).addTo(map);
} catch(e) { console.error('manatee layer failed:', e); }
try {
  L.geoJSON(zones, {style:{color:'#A61E4D', weight:1, fillColor:'#D6336C', fillOpacity:0.28},
    onEachFeature:function(f,l){
      var p=f.properties||{};
      var name=p.AREA_NAME||'Boating Restricted Area';
      var rest=p.RESTRICTION?'<br>'+p.RESTRICTION:'';
      var cond=p.CON_SHORT?'<br><i>'+p.CON_SHORT+'</i>':'';
      l.bindPopup('<b>'+name+'</b>'+rest+cond);
    }}).addTo(map);
} catch(e) { console.error('zone layer failed:', e); }
// ---- geometry, client side -------------------------------------------------
// Reefs arrive unfiltered for the whole county set. The radius cut, distance and
// bearing are all computed here against whichever origin is selected, so moving
// the origin south does not leave the new circle half empty.
var RADIUS_NM = __RADNM__;
var MAG_VAR_W = __MAGVAR__;   // degrees west; magnetic = true + variation

function nmBetween(lat1, lon1, lat2, lon2) {
  var R = 3440.065, rad = Math.PI / 180;
  var p1 = lat1 * rad, p2 = lat2 * rad;
  var dp = (lat2 - lat1) * rad, dl = (lon2 - lon1) * rad;
  var a = Math.sin(dp/2)*Math.sin(dp/2) + Math.cos(p1)*Math.cos(p2)*Math.sin(dl/2)*Math.sin(dl/2);
  return 2 * R * Math.asin(Math.sqrt(a));
}
function bearingMag(lat1, lon1, lat2, lon2) {
  var rad = Math.PI / 180;
  var p1 = lat1 * rad, p2 = lat2 * rad, dl = (lon2 - lon1) * rad;
  var y = Math.sin(dl) * Math.cos(p2);
  var x = Math.cos(p1)*Math.sin(p2) - Math.sin(p1)*Math.cos(p2)*Math.cos(dl);
  var t = (Math.atan2(y, x) / rad + 360) % 360;
  return (t + MAG_VAR_W) % 360;          // true -> magnetic
}

// Curated departure points first, then every FWC ramp, sorted by distance from
// the default origin so the nearest launches are at the top of the list.
var origins = curated.slice();
var seed = origins.filter(function(o){ return o.def; })[0] || origins[0] || {lat:__LAT__, lon:__LON__};
ramps.map(function(r){
  return {name:r.name, lat:r.lat, lon:r.lon, kind:'ramp', water:r.water||'', def:false,
          d:nmBetween(seed.lat, seed.lon, r.lat, r.lon)};
}).sort(function(a,b){ return a.d - b.d; }).forEach(function(r){ origins.push(r); });

var reefLayer = L.layerGroup().addTo(map);
var ring = null, originDot = null;

function selectOrigin(i) {
  var o = origins[i];
  if (ring) map.removeLayer(ring);
  if (originDot) map.removeLayer(originDot);
  reefLayer.clearLayers();

  ring = L.circle([o.lat, o.lon], {radius: RADIUS_NM * 1852.0, color:'#1E3A5F', weight:1, fill:false}).addTo(map);
  originDot = L.circleMarker([o.lat, o.lon], {radius:7, color:'#7B241C', fillColor:'#E74C3C', fillOpacity:1, weight:2})
    .addTo(map).bindPopup('<b>'+o.name+'</b><br>departure point');

  var shown = 0, inRange = [];
  reefs.forEach(function(f){
    var d = nmBetween(o.lat, o.lon, f.lat, f.lon);
    if (d > RADIUS_NM) return;
    shown++;
    var brg = Math.round(bearingMag(o.lat, o.lon, f.lat, f.lon));
    var hdg = ('00' + brg).slice(-3);
    var mk = L.circleMarker([f.lat, f.lon],
      {radius:6, color:'#0B3D6B', fillColor:'#2E86C1', fillOpacity:0.95, weight:1})
     .bindPopup('<b>'+f.name+'</b><br><b>'+d.toFixed(1)+' nm &middot; '+hdg+'&deg;M</b><br>'
       +(f.depth?f.depth+' ft':'? ft')+' &middot; '+f.material
       +(f.preserve?'<br><i>'+f.preserve+'</i>':'')
       +(f.seagrass?'<br>on '+f.seagrass:''))
     .addTo(reefLayer);
    inRange.push({f:f, d:d, hdg:hdg, mk:mk});
  });

  // Keyboard and screen-reader path to every reef: map markers are SVG and
  // cannot take focus, so the same data is offered as a list of buttons.
  inRange.sort(function(a,b){ return a.d - b.d; });
  var ol = document.getElementById('reeflist');
  ol.innerHTML = '';
  inRange.forEach(function(r){
    var li = document.createElement('li');
    var b = document.createElement('button');
    b.type = 'button';
    var depth = r.f.depth ? r.f.depth + ' ft' : 'depth unknown';
    b.innerHTML = '<b></b> <span class="rd"></span>';
    b.firstChild.textContent = r.f.name || 'Unnamed reef';
    b.lastChild.textContent = r.d.toFixed(1) + ' nm, ' + r.hdg + '° magnetic, ' + depth;
    b.addEventListener('click', function(){
      map.setView(r.mk.getLatLng(), Math.max(map.getZoom(), 13));
      r.mk.openPopup();
    });
    li.appendChild(b); ol.appendChild(li);
  });
  document.getElementById('reefsum').textContent = 'Reefs in range (' + shown + ')';

  map.fitBounds(ring.getBounds().pad(0.05));
  document.getElementById('lgnd-origin').textContent = o.name;
  document.getElementById('lgnd-count').textContent = shown + ' of ' + reefs.length + ' reefs within ' + RADIUS_NM + ' nm';
  document.getElementById('ometa').textContent =
    shown + ' reefs in range' + (o.water ? ' · ' + o.water : '') + ' · bearings magnetic';
}

// Ramp markers are static; the selected origin is drawn over them.
ramps.forEach(function(r){
  L.circleMarker([r.lat, r.lon], {radius:5, color:'#7E5109', fillColor:'#F39C12', fillOpacity:0.9, weight:1}).addTo(map)
   .bindPopup('<b>'+r.name+'</b>'+(r.water?'<br>'+r.water:'')+(r.lanes?'<br>'+r.lanes+' lanes':''));
});
curated.forEach(function(o){
  L.circleMarker([o.lat, o.lon], {radius:6, color:'#0E5C4A', fillColor:'#1D9E75', fillOpacity:0.95, weight:1}).addTo(map)
   .bindPopup('<b>'+o.name+'</b><br>'+o.kind+(o.water?'<br>'+o.water:''));
});

var sel = document.getElementById('origin');
var gCur = document.createElement('optgroup'); gCur.label = 'Marinas & creeks';
var gRamp = document.createElement('optgroup'); gRamp.label = 'Public boat ramps';
origins.forEach(function(o, i){
  var opt = document.createElement('option');
  opt.value = i;
  opt.textContent = o.name + (o.kind === 'ramp' && o.d ? '  (' + o.d.toFixed(1) + ' nm)' : '');
  (o.kind === 'ramp' ? gRamp : gCur).appendChild(opt);
});
sel.appendChild(gCur); sel.appendChild(gRamp);
sel.addEventListener('change', function(){ selectOrigin(+this.value); });

var startIdx = 0;
origins.forEach(function(o, i){ if (o.def) startIdx = i; });
sel.value = startIdx;
selectOrigin(startIdx);

// ---- current conditions, fetched at page load -------------------------------
// NOT baked in at build time. This map rebuilds weekly; the forecast rebuilds
// about twenty times a day. A conditions line frozen at build time could tell
// you "light chop" on a 25-knot afternoon, which on a boating page is worse than
// showing nothing. So it is read live from the forecast site, which publishes
// conditions.json next to its index.html. GitHub Pages sends
// Access-Control-Allow-Origin: *, so the cross-origin read needs no proxy.
//
// Every failure path is silent-but-honest: if the fetch fails the strip stays
// hidden, and if the data is old it says so rather than presenting it as now.
(function () {
  var STALE_HOURS = 6;   // one NWS issuance cycle plus slack
  var box = document.getElementById('cond');
  fetch('https://weather.brianbeals.com/conditions.json', {cache: 'no-store'})
    .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
    .then(function (c) {
      var gen = new Date(c.generated_utc);
      var ageH = (Date.now() - gen.getTime()) / 3600000;
      var stale = !isFinite(ageH) || ageH > STALE_HOURS;
      var esc = function (t) { return String(t).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); };
      var bits = [];
      // `period` (since 2026-12-14) says which period the numbers are for. After
      // the afternoon issuance that is tonight, and a bare "S 20-25 kt" read as
      // today's wind. An older conditions.json has no period: print the wind alone.
      if (c.wind && c.wind.speed) bits.push((c.period ? esc(c.period) + ': ' : '')
        + (c.wind.dir ? c.wind.dir + ' ' : '') + c.wind.speed);
      if (c.water) bits.push(c.water);
      // `storms` is thunder only since 2026-12-14; shower-only days report under `showers`.
      if (c.storms) bits.push(c.storms); else if (c.showers) bits.push(c.showers);
      if (c.gulf_seas) bits.push('Gulf ' + c.gulf_seas);

      // Verdicts the forecast site publishes. 'no-go' (a Small Craft Advisory or a
      // warning) was added 2026-12-14. A value this page doesn't know is shown as
      // the worst case, never as a neutral strip: the forecast site adds levels
      // at the bad end, and a boating page must not read calmer than its source.
      var HEADS = {good: 'Good boating window', caution: 'Watch the sky',
                   marginal: 'Marginal day', 'no-go': 'No go'};
      var verdict = !c.verdict ? 'caution' : (HEADS[c.verdict] ? c.verdict : 'no-go');
      var adv = (verdict === 'no-go' && c.advisories && c.advisories.length)
        ? '<div class="det">' + esc(c.advisories[0]) + '</div>' : '';

      box.className = 'cond ' + (stale ? 'stale' : verdict);
      var head = stale
        ? 'Conditions ' + (ageH > 48 ? 'well out of date' : Math.round(ageH) + ' h old')
        : (HEADS[c.verdict] || (c.verdict ? 'No go: check the forecast' : 'Conditions'));
      box.innerHTML =
        '<div class="hdr"><span class="dot"></span>' + head + '</div>'
        + (stale ? '' : adv)
        + '<div class="det">' + bits.join(' &middot; ') + '</div>'
        + '<div class="det">' + (c.issued ? 'Issued ' + c.issued + ' &middot; ' : '')
        + '<a href="https://weather.brianbeals.com/">full forecast</a></div>';
      box.style.display = 'block';
    })
    .catch(function (e) { console.warn('conditions unavailable:', e); });
})();

console.log('harbor-spots: '+reefs.length+' reefs, '+origins.length+' origins, '+((preserves.features||[]).length)+' preserves');
</script>
</body>
</html>"""


def write_map(df, ramp_name, origin_lat, origin_lon, radius_nm, curated_origins,
              preserves_geojson, seagrass_geojson, zones_geojson, manatee_geojson, ramps, out_path):
    """Write a self-contained Leaflet map: reefs, ramps, preserves, seagrass."""
    ramps = ramps or []
    reefs = []
    for _, r in df.iterrows():
        depth = r.get("Depth")
        reefs.append({
            "name": str(r.get("Name") or ""),
            "lat": float(r["Lat_DD"]),
            "lon": float(r["Long_DD"]),
            "depth": None if (depth is None or pd.isna(depth)) else round(float(depth)),
            "material": str(r.get("MatCat") or ""),
            "preserve": str(r.get("preserve") or ""),
            "seagrass": str(r.get("seagrass") or ""),
        })
    # Explicit view bounds: reef points, all ramps, plus the range ring, so the
    # map always frames the area deterministically (no reliance on auto-fit).
    # Frame the default origin's range ring. Reefs now span two counties, so
    # fitting to all of them would zoom out past anything useful; the browser
    # refits when the origin changes.
    lats = [origin_lat]
    lons = [origin_lon]
    dlat = radius_nm / 60.0
    dlon = radius_nm / (60.0 * max(0.1, math.cos(math.radians(origin_lat))))
    south = min(min(lats), origin_lat - dlat)
    north = max(max(lats), origin_lat + dlat)
    west = min(min(lons), origin_lon - dlon)
    east = max(max(lons), origin_lon + dlon)

    html = (MAP_TEMPLATE
            .replace("__DATA__", json.dumps(reefs))
            .replace("__PRESERVES__", json.dumps(preserves_geojson or {"type": "FeatureCollection", "features": []}))
            .replace("__SEAGRASS__", json.dumps(seagrass_geojson or {"type": "FeatureCollection", "features": []}))
            .replace("__ZONES__", json.dumps(zones_geojson or {"type": "FeatureCollection", "features": []}))
            .replace("__MANATEE__", json.dumps(manatee_geojson or {"type": "FeatureCollection", "features": []}))
            .replace("__RAMPS__", json.dumps(ramps))
            .replace("__ORIGINS__", json.dumps(curated_origins))
            .replace("__MAGVAR__", str(MAG_VAR_W))
            .replace("__LAT__", str(origin_lat))
            .replace("__LON__", str(origin_lon))
            .replace("__S__", str(south)).replace("__N__", str(north))
            .replace("__W__", str(west)).replace("__E__", str(east))
            .replace("__RADIUSM__", str(radius_nm * 1852.0))
            .replace("__RADNM__", str(radius_nm))
            .replace("__RAMP__", ramp_name))
    with open(out_path, "w") as fh:
        fh.write(html)
    return out_path


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    # --- Milestone 1: read the public FWC reef layer (WGS84 lat/lon) ---
    rows = query_features(
        REEF_LAYER_URL,
        where=COUNTY_WHERE,
        out_fields="OBJECTID,Name,County,Depth,Relief,MatCat,Long_DD,Lat_DD",
    )
    sdf = pd.DataFrame(rows)
    print(f"Pulled {len(sdf)} reef deployments in {'/'.join(COUNTIES)} County.")
    if sdf.empty:
        return

    # --- Milestone 3: pull county boat ramps from the FWC service ---
    ramps = []
    skipped = 0
    try:
        for a in query_features(
                RAMP_LAYER_URL,
                where=COUNTY_WHERE,
                out_fields="RampName,City,WaterBodyName,TotalLanes,Latitude,Longitude"):
            if a.get("Latitude") and a.get("Longitude"):
                # Keep only the Charlotte Harbor / Pine Island Sound system.
                if (float(a["Latitude"]) < RAMP_BOX["min_lat"]
                        or float(a["Longitude"]) > RAMP_BOX["max_lon"]):
                    skipped += 1
                    continue
                ramps.append({
                    "name": str(a.get("RampName") or "Ramp"),
                    "lat": float(a["Latitude"]),
                    "lon": float(a["Longitude"]),
                    "water": str(a.get("WaterBodyName") or ""),
                    "lanes": a.get("TotalLanes"),
                    "city": str(a.get("City") or ""),
                })
        print(f"Loaded {len(ramps)} boat ramps in the harbor system "
              f"({skipped} outside it skipped, of {len(ramps) + skipped} in "
              f"{'/'.join(COUNTIES)} County).")
    except Exception as e:
        print(f"(Ramp layer unavailable: {e})")

    # --- Default origin ---
    # The browser lets you pick any origin; this one only sets the initial view,
    # the build log, and the CSV. It comes from the `default: true` entry in
    # origins.yml, falling back to a ramp if that file is missing or has none.
    curated_origins = load_origins()
    default_origin = next((o for o in curated_origins if o.get("def")), None)
    if default_origin:
        origin_lat = default_origin["lat"]
        origin_lon = default_origin["lon"]
        origin_label = default_origin["name"]
    elif ramps:
        origin_lat, origin_lon = ramps[0]["lat"], ramps[0]["lon"]
        origin_label = ramps[0]["name"]
        print("(No default in origins.yml; using the first ramp.)")
    else:
        origin_lat, origin_lon = RAMPS["Ponce de Leon Park"]
        origin_label = "Ponce de Leon Park"
        print("(No origins and no ramps; falling back to a hard-coded point.)")
    print(f"Default origin: {origin_label} ({origin_lat:.4f}, {origin_lon:.4f})")

    sdf["dist_nm"] = sdf.apply(
        lambda row: haversine_nm(origin_lat, origin_lon, row["Lat_DD"], row["Long_DD"]),
        axis=1,
    )

    # --- Milestone 3: tag each reef with the aquatic preserve it sits in ---
    try:
        preserves_geojson = fetch_preserves(HARBOR_BBOX)
        pidx = _preserve_index(preserves_geojson)
        sdf["preserve"] = sdf.apply(
            lambda row: preserve_for_point(row["Long_DD"], row["Lat_DD"], pidx), axis=1)
        print(f"Loaded {len(pidx)} aquatic preserve(s) in the harbor area.")
    except Exception as e:
        print(f"(Preserve layer unavailable, skipping tag: {e})")
        preserves_geojson = None
        sdf["preserve"] = ""

    # --- Milestone 4: tag each reef that sits on a seagrass bed ---
    try:
        seagrass_geojson = fetch_seagrass(HARBOR_BBOX)
        sidx = _preserve_index(seagrass_geojson, "DESCRIPT")
        sdf["seagrass"] = sdf.apply(
            lambda row: preserve_for_point(row["Long_DD"], row["Lat_DD"], sidx), axis=1)
        on_grass = int((sdf["seagrass"] != "").sum())
        print(f"Loaded {len(sidx)} seagrass polygon(s); {on_grass} reef(s) sit on grass.")
    except Exception as e:
        print(f"(Seagrass layer unavailable, skipping: {e})")
        seagrass_geojson = None
        sdf["seagrass"] = ""

    # --- Boating restricted / speed zones in the harbor area ---
    try:
        zones_geojson = fetch_zones(HARBOR_BBOX)
        print(f"Loaded {len((zones_geojson or {}).get('features', []))} boating restricted/speed zone(s).")
    except Exception as e:
        print(f"(Zone layer unavailable, skipping: {e})")
        zones_geojson = None

    # --- Manatee protection zones in the harbor area ---
    try:
        manatee_geojson = fetch_manatee(HARBOR_BBOX)
        print(f"Loaded {len((manatee_geojson or {}).get('features', []))} manatee protection zone(s).")
    except Exception as e:
        print(f"(Manatee layer unavailable, skipping: {e})")
        manatee_geojson = None

    # NOT filtered by radius: the browser applies RADIUS_NM to whichever origin
    # is selected. Cutting here would hide reefs that are in range of a southern
    # origin but out of range of this one.
    all_reefs = sdf.sort_values("dist_nm")
    nearby = all_reefs[all_reefs["dist_nm"] <= RADIUS_NM]
    cols = ["Name", "dist_nm", "Depth", "Relief", "MatCat", "preserve", "seagrass", "Lat_DD", "Long_DD"]

    print(f"\nReefs within {RADIUS_NM} nm of {origin_label} "
          f"({origin_lat:.4f}, {origin_lon:.4f}):\n")
    for _, r in nearby[cols].iterrows():
        depth = f"{r['Depth']:.0f}ft" if r["Depth"] else "  ? "
        pres = f"  ·  {r['preserve']}" if r["preserve"] else ""
        grass = "  [grass]" if r["seagrass"] else ""
        print(f"  {r['dist_nm']:5.1f} nm  {depth:>6}  {str(r['MatCat'] or ''):8}  {r['Name']}{pres}{grass}")

    here = os.path.dirname(os.path.abspath(__file__))
    out_csv = os.path.join(here, "harbor_reefs_nearby.csv")
    nearby[cols].to_csv(out_csv, index=False)
    print(f"\nWrote {len(nearby)} rows to {out_csv}")

    out_map = os.path.join(here, "harbor_map.html")
    write_map(all_reefs, origin_label, origin_lat, origin_lon, RADIUS_NM,
              curated_origins,
              preserves_geojson, seagrass_geojson, zones_geojson, manatee_geojson, ramps, out_map)
    print(f"Wrote map to {out_map} — open it in a browser.")


if __name__ == "__main__":
    main()
