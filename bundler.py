"""
bundler.py — Town Map HTML Bundler
===================================
Takes generated town data (terrain, urban layout, manifest, optional enrichment)
and produces a single self-contained town_map.html file with:
  - WebGL2 elevation relief map
  - SVG districts & features map
  - Canvas road & building atlas with quadtree hit-testing, hover tooltips,
    click inspector drawer, and multiple export modes.
"""

import html as _html
import json
import math
import os
import uuid


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def bundle(
    terrain: dict,
    urban: dict,
    manifest: dict,
    enrichment: list = None,
    api_endpoint: str = None,
    output_path: str = "town_map.html",
    town_id: str = None,
    town_name: str = None,
) -> None:
    """
    Bundle all town data into a single self-contained HTML file.

    Parameters
    ----------
    terrain  : dict with keys heightfield, river_splines, water_mask,
               named_feature_positions, sea_level
    urban    : dict with keys roads, districts, placed_buildings
    manifest : dict with key buildings (list of building defs)
    enrichment : optional list of enrichment dicts keyed by id
    api_endpoint : optional URL string embedded in HTML config
    output_path  : path to write the .html file
    town_id      : UUID string identifying the town (generated if omitted)
    town_name    : human-readable distinct town name (validated non-empty if supplied)
    """
    resolved_id = str(town_id).strip() if town_id is not None else str(uuid.uuid4())
    if not resolved_id:
        raise ValueError("town_id must be a non-empty string.")
    if town_name is not None:
        resolved_name = town_name.strip()
        if not resolved_name:
            raise ValueError("town_name must be a non-empty string.")
    else:
        resolved_name = "Generated Town"

    data_blob = _build_data_blob(
        terrain, urban, manifest, enrichment, api_endpoint,
        town_id=resolved_id,
        town_name=resolved_name,
    )
    html = _build_html(data_blob, terrain, urban)
    with open(output_path, "w", encoding="utf-8") as fh:
        fh.write(html)
    print(f"[bundler] Wrote {os.path.getsize(output_path):,} bytes → {output_path}")


# ---------------------------------------------------------------------------
# Data preparation
# ---------------------------------------------------------------------------

def _build_data_blob(
    terrain, urban, manifest, enrichment, api_endpoint,
    town_id: str = None, town_name: str = "Generated Town",
):
    """Build the JSON data blob that is embedded in the HTML."""

    # --- heightfield ---
    hf = terrain["heightfield"]
    # numpy array → Python list of floats, row-major, quantised to 4 dp
    try:
        hf_flat = [round(float(v), 4) for v in hf.flatten()]
    except AttributeError:
        # already a nested list
        hf_flat = []
        for row in hf:
            for v in row:
                hf_flat.append(round(float(v), 4))

    # --- water mask boundary (rasterised → polygon vertices) ---
    water_polys = _water_mask_to_polygons(terrain.get("water_mask"))

    # --- zones ---
    zone_types = sorted(set(b["zone"] for b in urban.get("placed_buildings", [])))
    zone_type_map = {str(i): z for i, z in enumerate(zone_types)}
    zone_index = {z: i for i, z in enumerate(zone_types)}

    # --- building_meta from enrichment ---
    building_meta = {}
    if enrichment:
        for e in enrichment:
            bid = str(e["id"])
            building_meta[bid] = {
                "name": e.get("name", ""),
                "address": e.get("address", ""),
                "occupancy": e.get("occupancy", 0),
                "jobs": e.get("jobs", 0),
                "tags": e.get("tags", {}),
                "notes": "",
            }

    # --- manifest lookup ---
    manifest_lu = {b["id"]: b for b in manifest.get("buildings", [])}

    # --- buildings as flat arrays [id,x,y,w,h,angle,zone_type_id] ---
    buildings_arr = []
    for pb in urban.get("placed_buildings", []):
        bid = pb["id"]
        mdef = manifest_lu.get(bid, {})
        z = pb.get("zone", mdef.get("zone", ""))
        zid = zone_index.get(z, 0)
        buildings_arr.append([
            bid,
            round(float(pb["x"]), 1),
            round(float(pb["y"]), 1),
            round(float(pb.get("width",  mdef.get("width",  10))), 1),
            round(float(pb.get("height", mdef.get("height", 10))), 1),
            round(float(pb.get("angle", 0)), 2),
            zid,
        ])
        # populate building_meta with manifest data if not from enrichment
        if str(bid) not in building_meta:
            building_meta[str(bid)] = {
                "name": "",
                "address": "",
                "occupancy": mdef.get("floors", 1) * 4,
                "jobs": 0,
                "tags": {},
                "notes": "",
                "floors": mdef.get("floors", 1),
                "subtype": mdef.get("subtype", ""),
            }

    # --- roads ---
    roads_out = []
    for r in urban.get("roads", []):
        roads_out.append({
            "type": r["type"],
            "points": [[round(float(p[0]), 1), round(float(p[1]), 1)]
                       for p in r["points"]],
            "width": round(float(r.get("width", 2)), 1),
        })

    # --- districts ---
    districts_out = []
    for d in urban.get("districts", []):
        districts_out.append({
            "name": d["name"],
            "zone": d["zone"],
            "polygon": [[round(float(p[0]), 1), round(float(p[1]), 1)]
                        for p in d["polygon"]],
        })

    # --- named features ---
    nfp = {}
    for name, pos in terrain.get("named_feature_positions", {}).items():
        nfp[name] = {"x": round(float(pos["x"]), 1), "y": round(float(pos["y"]), 1)}

    # --- river splines ---
    rivers_out = []
    for spline in terrain.get("river_splines", []):
        rivers_out.append([[round(float(p[0]), 1), round(float(p[1]), 1)]
                           for p in spline])

    blob = {
        "town_id": town_id or str(uuid.uuid4()),
        "town_name": town_name,
        "buildings": buildings_arr,
        "building_meta": building_meta,
        "roads": roads_out,
        "districts": districts_out,
        "heightfield_flat": hf_flat,
        "sea_level": round(float(terrain.get("sea_level", 0.3)), 4),
        "water_polys": water_polys,
        "named_feature_positions": nfp,
        "river_splines": rivers_out,
        "api_endpoint": api_endpoint,
        "zone_type_map": zone_type_map,
    }
    return blob


def _water_mask_to_polygons(water_mask):
    """
    Very lightweight rasterised boundary extraction.
    Returns a list of axis-aligned rectangle polygons for water cells
    (downsampled to avoid huge polygon lists).
    """
    if water_mask is None:
        return []

    try:
        rows = len(water_mask)
        cols = len(water_mask[0]) if rows else 0
    except Exception:
        return []

    # Downsample: group 4x4 cells → one polygon if majority is water
    step = 4
    polys = []
    for r in range(0, rows, step):
        for c in range(0, cols, step):
            count = 0
            total = 0
            for dr in range(step):
                for dc in range(step):
                    rr = r + dr
                    cc = c + dc
                    if rr < rows and cc < cols:
                        total += 1
                        try:
                            if water_mask[rr][cc]:
                                count += 1
                        except Exception:
                            pass
            if total > 0 and count / total >= 0.5:
                # unit coordinates 0-128
                x0 = round(float(c), 1)
                y0 = round(float(r), 1)
                x1 = round(float(min(c + step, cols)), 1)
                y1 = round(float(min(r + step, rows)), 1)
                polys.append([[x0, y0], [x1, y0], [x1, y1], [x0, y1]])
    return polys


# ---------------------------------------------------------------------------
# HTML assembly
# ---------------------------------------------------------------------------

def _build_html(data_blob, terrain, urban):
    data_json = json.dumps(data_blob, separators=(",", ":"))
    hf_json = json.dumps(data_blob["heightfield_flat"], separators=(",", ":"))
    sea_level = data_blob["sea_level"]

    css = _css()
    js_webgl = _js_webgl(sea_level)
    js_svg = _js_svg()
    js_atlas = _js_atlas()
    js_main = _js_main()

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Town Map — {_html.escape(str(data_blob['town_name']))}</title>
<style>
{css}
</style>
</head>
<body>
<div id="app">
  <header>
    <h1 id="town-title">{_html.escape(str(data_blob['town_name']))}</h1>
    <div id="tab-bar">
      <button class="tab-btn active" data-tab="elevation">Elevation Relief</button>
      <button class="tab-btn" data-tab="districts">Districts &amp; Features</button>
      <button class="tab-btn" data-tab="atlas">Road &amp; Building Atlas</button>
    </div>
  </header>

  <!-- TAB 1: Elevation Relief -->
  <div id="tab-elevation" class="tab-panel active">
    <div class="map-toolbar">
      <span class="toolbar-label">Drag to rotate · Scroll to zoom</span>
      <button id="btn-export-elevation" class="toolbar-btn">Export PNG</button>
    </div>
    <canvas id="webgl-canvas"></canvas>
  </div>

  <!-- TAB 2: Districts & Features -->
  <div id="tab-districts" class="tab-panel">
    <div class="map-toolbar">
      <span class="toolbar-label">SVG District Map</span>
      <button id="btn-export-svg" class="toolbar-btn">Export SVG</button>
    </div>
    <div id="svg-container"></div>
  </div>

  <!-- TAB 3: Road & Building Atlas -->
  <div id="tab-atlas" class="tab-panel">
    <div class="map-toolbar">
      <span class="toolbar-label">Drag to pan · Scroll to zoom</span>
      <button id="btn-export-atlas-png" class="toolbar-btn">Export PNG</button>
      <button id="btn-export-edits-json" class="toolbar-btn">Export Edits (JSON)</button>
      <button id="btn-export-edits-sql" class="toolbar-btn">Export SQL</button>
      <button id="btn-save-snapshot" class="toolbar-btn">Save Snapshot HTML</button>
    </div>
    <div id="atlas-container">
      <canvas id="atlas-canvas"></canvas>
      <div id="hover-tooltip"></div>
      <div id="inspector-drawer">
        <div id="inspector-header">
          <span id="inspector-title">Building Inspector</span>
          <button id="inspector-close">✕</button>
        </div>
        <div id="inspector-body">
          <div class="field-row"><label>Name</label><input type="text" id="insp-name"></div>
          <div class="field-row"><label>Occupancy</label><input type="number" id="insp-occupancy"></div>
          <div class="field-row"><label>Jobs</label><input type="number" id="insp-jobs"></div>
          <div class="field-row"><label>Notes</label><textarea id="insp-notes" rows="3"></textarea></div>
          <div class="field-row"><label>Tags</label>
            <div id="insp-tags"></div>
            <button id="insp-add-tag" class="small-btn">+ Add Tag</button>
          </div>
          <div id="insp-actions">
            <button id="insp-save-db" class="action-btn" style="display:none">Save to Database</button>
            <button id="insp-export-json" class="action-btn">Export Edits (JSON)</button>
            <button id="insp-export-sql" class="action-btn">Export SQL</button>
          </div>
          <div id="insp-status"></div>
        </div>
      </div>
    </div>
  </div>
</div>

<!-- Embedded heightfield data -->
<script type="application/json" id="heightfield-data">{hf_json}</script>

<!-- Embedded town data -->
<script type="application/json" id="town-data">{data_json}</script>

<script>
/* ===================================================================
   SHARED UTILITIES
   =================================================================== */
{js_main}

/* ===================================================================
   MAP 1: WebGL2 Elevation Relief
   =================================================================== */
{js_webgl}

/* ===================================================================
   MAP 2: SVG Districts & Features
   =================================================================== */
{js_svg}

/* ===================================================================
   MAP 3: Canvas Road & Building Atlas
   =================================================================== */
{js_atlas}

/* Boot */
(function() {{
  const town = window.TOWN_DATA;
  initTabUI();
  initElevationMap(town);
  initDistrictsMap(town);
  initAtlasMap(town);
}})();
</script>
</body>
</html>"""
    return html


# ---------------------------------------------------------------------------
# CSS
# ---------------------------------------------------------------------------

def _css():
    return r"""
/* ---- Reset & Base ---- */
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
body {
  background: #0d0d12;
  color: #c8d0d8;
  font-family: 'Courier New', Courier, monospace;
  font-size: 13px;
  height: 100vh;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
#app {
  display: flex;
  flex-direction: column;
  height: 100vh;
  overflow: hidden;
}

/* ---- Header ---- */
header {
  background: #12121a;
  border-bottom: 1px solid #2a3040;
  padding: 6px 14px 0;
  flex-shrink: 0;
}
#town-title {
  font-size: 16px;
  font-weight: bold;
  color: #7ecfff;
  letter-spacing: 2px;
  text-transform: uppercase;
  margin-bottom: 6px;
}

/* ---- Tab Bar ---- */
#tab-bar { display: flex; gap: 2px; }
.tab-btn {
  background: #1a1a26;
  border: 1px solid #2a3040;
  border-bottom: none;
  color: #778899;
  cursor: pointer;
  font-family: inherit;
  font-size: 12px;
  letter-spacing: 1px;
  padding: 5px 16px;
  text-transform: uppercase;
  transition: color 0.15s, background 0.15s;
}
.tab-btn:hover { color: #c8d0d8; background: #22222e; }
.tab-btn.active { background: #0d0d12; color: #7ecfff; border-bottom: 1px solid #0d0d12; }

/* ---- Tab Panels ---- */
.tab-panel {
  display: none;
  flex-direction: column;
  flex: 1;
  overflow: hidden;
}
.tab-panel.active { display: flex; }

/* ---- Toolbar ---- */
.map-toolbar {
  background: #12121a;
  border-bottom: 1px solid #1e2838;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 5px 10px;
  flex-shrink: 0;
}
.toolbar-label { color: #445566; font-size: 11px; flex: 1; }
.toolbar-btn {
  background: #1a2635;
  border: 1px solid #2a4060;
  border-radius: 3px;
  color: #7ecfff;
  cursor: pointer;
  font-family: inherit;
  font-size: 11px;
  padding: 3px 10px;
  transition: background 0.15s;
}
.toolbar-btn:hover { background: #223348; }

/* ---- WebGL Canvas ---- */
#webgl-canvas {
  display: block;
  width: 100%;
  flex: 1;
  cursor: grab;
}
#webgl-canvas:active { cursor: grabbing; }

/* ---- SVG Container ---- */
#svg-container {
  flex: 1;
  overflow: auto;
  display: flex;
  align-items: flex-start;
  justify-content: center;
  background: #0a0a10;
  padding: 10px;
}
#svg-container svg {
  max-width: 100%;
  max-height: 100%;
  border: 1px solid #1e2838;
}

/* ---- Atlas Container ---- */
#atlas-container {
  flex: 1;
  position: relative;
  overflow: hidden;
  background: #060810;
}
#atlas-canvas {
  display: block;
  width: 100%;
  height: 100%;
  cursor: grab;
}
#atlas-canvas:active { cursor: grabbing; }

/* ---- Hover Tooltip ---- */
#hover-tooltip {
  background: rgba(10,15,25,0.92);
  border: 1px solid #2a4060;
  border-radius: 4px;
  color: #c8d0d8;
  display: none;
  font-size: 11px;
  line-height: 1.6;
  padding: 6px 10px;
  pointer-events: none;
  position: absolute;
  white-space: pre;
  z-index: 10;
}

/* ---- Inspector Drawer ---- */
#inspector-drawer {
  background: #0e1420;
  border-left: 1px solid #2a4060;
  display: flex;
  flex-direction: column;
  height: 100%;
  position: absolute;
  right: 0;
  top: 0;
  transform: translateX(100%);
  transition: transform 0.2s ease;
  width: 280px;
  z-index: 20;
}
#inspector-drawer.open { transform: translateX(0); }
#inspector-header {
  align-items: center;
  background: #12121e;
  border-bottom: 1px solid #2a3040;
  display: flex;
  justify-content: space-between;
  padding: 8px 12px;
}
#inspector-title { color: #7ecfff; font-size: 12px; letter-spacing: 1px; text-transform: uppercase; }
#inspector-close {
  background: none;
  border: none;
  color: #778899;
  cursor: pointer;
  font-size: 14px;
  line-height: 1;
}
#inspector-close:hover { color: #c8d0d8; }
#inspector-body {
  flex: 1;
  overflow-y: auto;
  padding: 10px 12px;
}
.field-row { margin-bottom: 10px; }
.field-row label {
  color: #778899;
  display: block;
  font-size: 10px;
  letter-spacing: 1px;
  margin-bottom: 3px;
  text-transform: uppercase;
}
.field-row input, .field-row textarea {
  background: #0a0f1a;
  border: 1px solid #2a3040;
  border-radius: 3px;
  color: #c8d0d8;
  font-family: inherit;
  font-size: 12px;
  padding: 4px 7px;
  width: 100%;
}
.field-row textarea { resize: vertical; }
.field-row input:focus, .field-row textarea:focus {
  border-color: #3a6080;
  outline: none;
}
.tag-row {
  align-items: center;
  display: flex;
  gap: 4px;
  margin-bottom: 4px;
}
.tag-row input { flex: 1; font-size: 11px; }
.tag-rm { background: none; border: none; color: #c05050; cursor: pointer; font-size: 13px; }
.small-btn {
  background: #1a2635;
  border: 1px solid #2a4060;
  border-radius: 3px;
  color: #7ecfff;
  cursor: pointer;
  font-family: inherit;
  font-size: 11px;
  margin-top: 4px;
  padding: 2px 8px;
}
#insp-actions {
  border-top: 1px solid #1e2838;
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 10px;
  padding-top: 10px;
}
.action-btn {
  background: #1a2635;
  border: 1px solid #2a4060;
  border-radius: 3px;
  color: #7ecfff;
  cursor: pointer;
  font-family: inherit;
  font-size: 12px;
  padding: 5px 0;
  transition: background 0.15s;
  width: 100%;
}
.action-btn:hover { background: #223348; }
#insp-status {
  color: #50c878;
  font-size: 11px;
  margin-top: 8px;
  min-height: 18px;
  text-align: center;
}
/* Scrollbar */
::-webkit-scrollbar { width: 6px; height: 6px; }
::-webkit-scrollbar-track { background: #0d0d12; }
::-webkit-scrollbar-thumb { background: #2a3040; border-radius: 3px; }
"""


# ---------------------------------------------------------------------------
# JS: Main / shared utilities
# ---------------------------------------------------------------------------

def _js_main():
    return r"""
/* ---- Parse embedded JSON ---- */
window.TOWN_DATA = JSON.parse(document.getElementById('town-data').textContent);
window.HEIGHTFIELD_DATA = JSON.parse(document.getElementById('heightfield-data').textContent);

/* ---- Tab UI ---- */
function initTabUI() {
  document.querySelectorAll('.tab-btn').forEach(function(btn) {
    btn.addEventListener('click', function() {
      document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
      document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
      btn.classList.add('active');
      document.getElementById('tab-' + btn.dataset.tab).classList.add('active');
      window.dispatchEvent(new CustomEvent('tabchange', { detail: btn.dataset.tab }));
    });
  });
}

/* ---- Download helper ---- */
function downloadBlob(blob, filename) {
  var url = URL.createObjectURL(blob);
  var a = document.createElement('a');
  a.href = url; a.download = filename; a.click();
  setTimeout(function() { URL.revokeObjectURL(url); }, 1000);
}

/* ---- Color utilities ---- */
function hexToRgb(hex) {
  var r = parseInt(hex.slice(1,3),16)/255;
  var g = parseInt(hex.slice(3,5),16)/255;
  var b = parseInt(hex.slice(5,7),16)/255;
  return [r,g,b];
}

/* ---- Zone colors ---- */
var ZONE_COLORS_HEX = {
  residential:    '#d4b96a',
  residential_sf: '#d4b96a',
  residential_mf: '#c8a040',
  commercial:     '#5b8db8',
  industrial:     '#7a7a8a',
  civic:          '#c06060',
  park:           '#4a9460',
  water:          '#4a7aaa',
};
function zoneColor(zone) {
  if (!zone) return '#445566';
  var base = zone.split('_')[0];
  return ZONE_COLORS_HEX[zone] || ZONE_COLORS_HEX[base] || '#445566';
}
function zoneColorAlpha(zone, alpha) {
  var hex = zoneColor(zone);
  var r = parseInt(hex.slice(1,3),16);
  var g = parseInt(hex.slice(3,5),16);
  var b = parseInt(hex.slice(5,7),16);
  return 'rgba('+r+','+g+','+b+','+alpha+')';
}
"""


# ---------------------------------------------------------------------------
# JS: WebGL2 Elevation Relief
# ---------------------------------------------------------------------------

def _js_webgl(sea_level):
    return f"""
function initElevationMap(town) {{
  var canvas = document.getElementById('webgl-canvas');
  var gl = canvas.getContext('webgl2');
  if (!gl) {{ canvas.style.background='#111'; canvas.insertAdjacentHTML('afterend','<p style="color:#c05050;padding:10px">WebGL2 not supported</p>'); return; }}

  var GRID = 128;
  var SEA_LEVEL = {sea_level};
  var hf = window.HEIGHTFIELD_DATA; // 128*128 floats

  /* ---- Resize ---- */
  function resize() {{
    var rect = canvas.getBoundingClientRect();
    canvas.width  = Math.round(rect.width  * devicePixelRatio);
    canvas.height = Math.round(rect.height * devicePixelRatio);
    gl.viewport(0, 0, canvas.width, canvas.height);
  }}
  resize();
  window.addEventListener('resize', function() {{ resize(); render(); }});
  window.addEventListener('tabchange', function(e) {{ if(e.detail==='elevation') {{ resize(); render(); }} }});

  /* ---- Shaders ---- */
  var VS = `#version 300 es
precision highp float;
in vec2 a_uv;
in float a_height;
uniform mat4 u_mvp;
uniform float u_seaLevel;
out float v_height;
void main() {{
  float z = a_height * 40.0;
  vec3 pos = vec3(a_uv.x * 2.0 - 1.0, a_uv.y * 2.0 - 1.0, z * 0.025);
  gl_Position = u_mvp * vec4(pos, 1.0);
  v_height = a_height;
}}`;

  var FS = `#version 300 es
precision highp float;
in float v_height;
uniform float u_seaLevel;
out vec4 fragColor;

vec3 hypsometric(float h, float sl) {{
  if (h <= sl) {{
    float t = h / sl;
    return mix(vec3(0.02,0.08,0.28), vec3(0.18,0.42,0.72), t);
  }}
  float t = (h - sl) / (1.0 - sl);
  if (t < 0.25) return mix(vec3(0.22,0.52,0.18), vec3(0.68,0.72,0.28), t/0.25);
  if (t < 0.55) return mix(vec3(0.68,0.72,0.28), vec3(0.58,0.38,0.18), (t-0.25)/0.3);
  if (t < 0.80) return mix(vec3(0.58,0.38,0.18), vec3(0.42,0.32,0.28), (t-0.55)/0.25);
  return mix(vec3(0.42,0.32,0.28), vec3(0.92,0.94,0.98), (t-0.80)/0.20);
}}

void main() {{
  vec3 col = hypsometric(v_height, u_seaLevel);
  // Contour lines
  float freq = 10.0;
  float lw   = 0.08;
  float c    = fract((v_height - u_seaLevel) * freq);
  float line = smoothstep(lw, 0.0, c) + smoothstep(1.0-lw, 1.0, c);
  col = mix(col, vec3(0.0,0.0,0.0), line * 0.35);
  fragColor = vec4(col, 1.0);
}}`;

  function compileShader(type, src) {{
    var sh = gl.createShader(type);
    gl.shaderSource(sh, src);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS))
      throw new Error('Shader error: ' + gl.getShaderInfoLog(sh));
    return sh;
  }}
  var prog = gl.createProgram();
  gl.attachShader(prog, compileShader(gl.VERTEX_SHADER,   VS));
  gl.attachShader(prog, compileShader(gl.FRAGMENT_SHADER, FS));
  gl.linkProgram(prog);
  if (!gl.getProgramParameter(prog, gl.LINK_STATUS))
    throw new Error('Program link error: ' + gl.getProgramInfoLog(prog));

  var aUV     = gl.getAttribLocation(prog, 'a_uv');
  var aHeight = gl.getAttribLocation(prog, 'a_height');
  var uMVP    = gl.getUniformLocation(prog, 'u_mvp');
  var uSea    = gl.getUniformLocation(prog, 'u_seaLevel');

  /* ---- Geometry: grid of (GRID-1)^2 quads → 2 triangles each ---- */
  var N = GRID;
  var uvArr  = new Float32Array(N * N * 2);
  var htArr  = new Float32Array(N * N);
  var idxArr = new Uint32Array((N-1) * (N-1) * 6);

  for (var r = 0; r < N; r++) {{
    for (var c = 0; c < N; c++) {{
      var i = r * N + c;
      uvArr[i*2]   = c / (N-1);
      uvArr[i*2+1] = r / (N-1);
      htArr[i]     = hf[i];
    }}
  }}
  var idx = 0;
  for (var r = 0; r < N-1; r++) {{
    for (var c = 0; c < N-1; c++) {{
      var tl = r*N+c, tr = tl+1, bl = tl+N, br = bl+1;
      idxArr[idx++]=tl; idxArr[idx++]=bl; idxArr[idx++]=tr;
      idxArr[idx++]=tr; idxArr[idx++]=bl; idxArr[idx++]=br;
    }}
  }}

  /* ---- Buffers ---- */
  var vaoUV = gl.createVertexArray(); gl.bindVertexArray(vaoUV);

  var bufUV = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, bufUV);
  gl.bufferData(gl.ARRAY_BUFFER, uvArr, gl.STATIC_DRAW);
  gl.enableVertexAttribArray(aUV);
  gl.vertexAttribPointer(aUV, 2, gl.FLOAT, false, 0, 0);

  var bufHt = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, bufHt);
  gl.bufferData(gl.ARRAY_BUFFER, htArr, gl.STATIC_DRAW);
  gl.enableVertexAttribArray(aHeight);
  gl.vertexAttribPointer(aHeight, 1, gl.FLOAT, false, 0, 0);

  var bufIdx = gl.createBuffer();
  gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, bufIdx);
  gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, idxArr, gl.STATIC_DRAW);

  gl.bindVertexArray(null);

  /* ---- Camera state ---- */
  var azimuth  = 0.4;
  var elevation = 1.0;
  var zoom = 1.0;
  var dragging = false, lastX, lastY;

  canvas.addEventListener('mousedown', function(e) {{ dragging=true; lastX=e.clientX; lastY=e.clientY; }});
  canvas.addEventListener('mouseup',   function()  {{ dragging=false; }});
  canvas.addEventListener('mouseleave',function()  {{ dragging=false; }});
  canvas.addEventListener('mousemove', function(e) {{
    if (!dragging) return;
    azimuth   += (e.clientX - lastX) * 0.01;
    elevation += (e.clientY - lastY) * 0.008;
    elevation = Math.max(0.1, Math.min(Math.PI/2 - 0.05, elevation));
    lastX=e.clientX; lastY=e.clientY;
    render();
  }});
  canvas.addEventListener('wheel', function(e) {{
    e.preventDefault();
    zoom *= (e.deltaY > 0) ? 0.92 : 1.08;
    zoom = Math.max(0.3, Math.min(4.0, zoom));
    render();
  }}, {{passive:false}});

  /* ---- Math helpers ---- */
  function mat4Mul(a, b) {{
    var r = new Float32Array(16);
    for (var i=0;i<4;i++) for(var j=0;j<4;j++) {{
      var s=0; for(var k=0;k<4;k++) s+=a[i*4+k]*b[k*4+j]; r[i*4+j]=s;
    }}
    return r;
  }}
  function mat4Identity() {{ var m=new Float32Array(16); m[0]=m[5]=m[10]=m[15]=1; return m; }}
  function mat4Ortho(l,r,b,t,n,f) {{
    var m=new Float32Array(16);
    m[0]=2/(r-l); m[5]=2/(t-b); m[10]=-2/(f-n);
    m[12]=-(r+l)/(r-l); m[13]=-(t+b)/(t-b); m[14]=-(f+n)/(f-n); m[15]=1;
    return m;
  }}
  function mat4RotY(a) {{
    var m=mat4Identity(), c=Math.cos(a), s=Math.sin(a);
    m[0]=c; m[2]=s; m[8]=-s; m[10]=c; return m;
  }}
  function mat4RotX(a) {{
    var m=mat4Identity(), c=Math.cos(a), s=Math.sin(a);
    m[5]=c; m[6]=-s; m[9]=s; m[10]=c; return m;
  }}
  function mat4Scale(s) {{
    var m=mat4Identity(); m[0]=m[5]=m[10]=s; return m;
  }}

  /* ---- Render ---- */
  function render() {{
    gl.clearColor(0.05, 0.05, 0.08, 1);
    gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    gl.enable(gl.DEPTH_TEST);

    var aspect = canvas.width / canvas.height;
    var h = 1.0 / zoom, w = h * aspect;
    var proj  = mat4Ortho(-w, w, -h, h, -10, 10);
    var rotY  = mat4RotY(azimuth);
    var rotX  = mat4RotX(-elevation);
    var scale = mat4Scale(1.0);
    var mvp   = mat4Mul(proj, mat4Mul(rotX, mat4Mul(rotY, scale)));

    gl.useProgram(prog);
    gl.uniformMatrix4fv(uMVP, false, mvp);
    gl.uniform1f(uSea, SEA_LEVEL);
    gl.bindVertexArray(vaoUV);
    gl.drawElements(gl.TRIANGLES, idxArr.length, gl.UNSIGNED_INT, 0);
    gl.bindVertexArray(null);
  }}
  render();

  /* ---- Export PNG ---- */
  document.getElementById('btn-export-elevation').addEventListener('click', function() {{
    render();
    canvas.toBlob(function(blob) {{ downloadBlob(blob, 'elevation.png'); }});
  }});
}}
"""


# ---------------------------------------------------------------------------
# JS: SVG Districts & Features
# ---------------------------------------------------------------------------

def _js_svg():
    return r"""
function initDistrictsMap(town) {
  var W = 800, H = 800;
  var pad = 20;
  var G = 128; // grid size

  /* ---- coord transform: grid 0-128 → SVG pixels ---- */
  function tx(x) { return pad + (x / G) * (W - pad*2); }
  function ty(y) { return pad + (y / G) * (H - pad*2); }
  function pts(arr) { return arr.map(function(p){ return tx(p[0])+','+ty(p[1]); }).join(' '); }

  /* ---- Build SVG string ---- */
  var parts = [];
  parts.push('<svg xmlns="http://www.w3.org/2000/svg" id="district-svg" width="'+W+'" height="'+H+'" viewBox="0 0 '+W+' '+H+'" style="background:#060810">');

  /* Background */
  parts.push('<rect width="'+W+'" height="'+H+'" fill="#060810"/>');

  /* -- Water polygons from water_mask -- */
  if (town.water_polys && town.water_polys.length) {
    town.water_polys.forEach(function(poly) {
      parts.push('<polygon points="'+pts(poly)+'" fill="#1a3a5a" opacity="0.7"/>');
    });
  }

  /* -- District polygons dissolved by zone -- */
  var zoneGroups = {};
  (town.districts || []).forEach(function(d) {
    if (!zoneGroups[d.zone]) zoneGroups[d.zone] = [];
    zoneGroups[d.zone].push(d);
  });
  Object.keys(zoneGroups).forEach(function(zone) {
    var col = zoneColor(zone);
    zoneGroups[zone].forEach(function(d) {
      parts.push('<polygon points="'+pts(d.polygon)+'" fill="'+col+'" opacity="0.35" stroke="'+col+'" stroke-width="0.5" stroke-opacity="0.6"/>');
    });
  });

  /* -- Roads -- */
  (town.roads || []).forEach(function(r) {
    var pstr = r.points.map(function(p){ return tx(p[0])+','+ty(p[1]); }).join(' ');
    if (r.type === 'arterial' || r.type === 'highway') {
      parts.push('<polyline points="'+pstr+'" fill="none" stroke="#8899aa" stroke-width="2.5" stroke-linecap="round"/>');
    } else if (r.type === 'rail') {
      parts.push('<polyline points="'+pstr+'" fill="none" stroke="#998877" stroke-width="1.5" stroke-dasharray="8,4"/>');
    } else {
      parts.push('<polyline points="'+pstr+'" fill="none" stroke="#445566" stroke-width="1" stroke-linecap="round"/>');
    }
  });

  /* -- River splines as smooth bezier paths -- */
  (town.river_splines || []).forEach(function(spline, si) {
    if (spline.length < 2) return;
    var pid = 'river-path-'+si;
    var d = 'M '+tx(spline[0][0])+' '+ty(spline[0][1]);
    for (var i = 1; i < spline.length; i++) {
      var prev = spline[i-1], curr = spline[i];
      var cx = tx((prev[0]+curr[0])/2), cy = ty((prev[1]+curr[1])/2);
      var ex = tx(curr[0]), ey = ty(curr[1]);
      if (i === 1) {
        d += ' Q '+cx+' '+cy+' '+ex+' '+ey;
      } else {
        d += ' T '+ex+' '+ey;
      }
    }
    parts.push('<path id="'+pid+'" d="'+d+'" fill="none" stroke="#3a6090" stroke-width="2.5" stroke-linecap="round"/>');
    // Label using textPath
    var label = 'River '+(si+1);
    parts.push('<text font-size="9" fill="#6a90c0" font-family="Courier New,monospace">'+
               '<textPath href="#'+pid+'" startOffset="30%">'+label+'</textPath></text>');
  });

  /* -- Named feature labels -- */
  var nfp = town.named_feature_positions || {};
  Object.keys(nfp).forEach(function(name) {
    var pos = nfp[name];
    parts.push('<text x="'+(tx(pos.x)-2)+'" y="'+(ty(pos.y)-4)+'" font-size="9" fill="#aabbcc" font-family="Courier New,monospace" text-anchor="middle">'+
               _svgEscape(name)+'</text>');
    parts.push('<circle cx="'+tx(pos.x)+'" cy="'+ty(pos.y)+'" r="2.5" fill="#aabbcc" opacity="0.7"/>');
  });

  /* -- District name labels -- */
  (town.districts || []).forEach(function(d) {
    if (!d.polygon || d.polygon.length === 0) return;
    var cx = d.polygon.reduce(function(s,p){return s+p[0];}, 0) / d.polygon.length;
    var cy = d.polygon.reduce(function(s,p){return s+p[1];}, 0) / d.polygon.length;
    var col = zoneColor(d.zone);
    parts.push('<text x="'+tx(cx)+'" y="'+ty(cy)+'" font-size="8" fill="'+col+'" font-family="Courier New,monospace" text-anchor="middle" opacity="0.9">'+_svgEscape(d.name)+'</text>');
  });

  /* -- Border -- */
  parts.push('<rect x="'+pad+'" y="'+pad+'" width="'+(W-pad*2)+'" height="'+(H-pad*2)+'" fill="none" stroke="#2a3040" stroke-width="1"/>');

  parts.push('</svg>');
  var svgStr = parts.join('\n');
  document.getElementById('svg-container').innerHTML = svgStr;

  /* ---- Export SVG ---- */
  document.getElementById('btn-export-svg').addEventListener('click', function() {
    var svg = document.getElementById('district-svg');
    var str = new XMLSerializer().serializeToString(svg);
    downloadBlob(new Blob([str], {type:'image/svg+xml'}), 'districts.svg');
  });
}

function _svgEscape(s) {
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}
"""


# ---------------------------------------------------------------------------
# JS: Canvas Road & Building Atlas
# ---------------------------------------------------------------------------

def _js_atlas():
    return r"""
/* ===================================================================
   Lightweight Quadtree for spatial queries
   =================================================================== */
function Quadtree(x, y, w, h, maxItems, maxDepth) {
  this.x = x; this.y = y; this.w = w; this.h = h;
  this.maxItems = maxItems || 8;
  this.maxDepth = maxDepth || 6;
  this.items = [];
  this.children = null;
}
Quadtree.prototype._subdivide = function() {
  var hw = this.w/2, hh = this.h/2;
  var x=this.x, y=this.y;
  this.children = [
    new Quadtree(x,    y,    hw, hh, this.maxItems, this.maxDepth-1),
    new Quadtree(x+hw, y,    hw, hh, this.maxItems, this.maxDepth-1),
    new Quadtree(x,    y+hh, hw, hh, this.maxItems, this.maxDepth-1),
    new Quadtree(x+hw, y+hh, hw, hh, this.maxItems, this.maxDepth-1),
  ];
  var old = this.items; this.items = [];
  old.forEach(function(it) { this._insertInto(it); }, this);
};
Quadtree.prototype._containsPoint = function(px, py) {
  return px >= this.x && px < this.x+this.w && py >= this.y && py < this.y+this.h;
};
Quadtree.prototype._itemBounds = function(it) {
  return { x: it.x - it.w/2, y: it.y - it.h/2, w: it.w, h: it.h };
};
Quadtree.prototype._overlaps = function(bx, by, bw, bh) {
  return !(bx > this.x+this.w || bx+bw < this.x || by > this.y+this.h || by+bh < this.y);
};
Quadtree.prototype._insertInto = function(it) {
  if (!this.children) {
    this.items.push(it);
    if (this.items.length > this.maxItems && this.maxDepth > 0) this._subdivide();
    return;
  }
  var self = this;
  this.children.forEach(function(ch) {
    var b = self._itemBounds(it);
    if (ch._overlaps(b.x, b.y, b.w, b.h)) ch._insertInto(it);
  });
};
Quadtree.prototype.insert = function(it) { this._insertInto(it); };
Quadtree.prototype.queryNearest = function(px, py, radius) {
  var best = null, bestDist2 = radius * radius;
  var stack = [this];
  while (stack.length) {
    var node = stack.pop();
    // prune if node too far
    var ndx = Math.max(node.x - px, 0, px - (node.x + node.w));
    var ndy = Math.max(node.y - py, 0, py - (node.y + node.h));
    if (ndx*ndx + ndy*ndy > bestDist2) continue;
    if (node.children) {
      node.children.forEach(function(c){ stack.push(c); });
    } else {
      node.items.forEach(function(it) {
        var dx = it.x - px, dy = it.y - py;
        var d2 = dx*dx + dy*dy;
        if (d2 < bestDist2) { bestDist2 = d2; best = it; }
      });
    }
  }
  return best;
};

/* ===================================================================
   Atlas Map
   =================================================================== */
function initAtlasMap(town) {
  var canvas = document.getElementById('atlas-canvas');
  var ctx    = canvas.getContext('2d');
  var tooltip = document.getElementById('hover-tooltip');
  var drawer  = document.getElementById('inspector-drawer');

  /* ---- Sizing ---- */
  var GRID = 128;
  function resize() {
    var rect = canvas.getBoundingClientRect();
    canvas.width  = Math.round(rect.width  * devicePixelRatio);
    canvas.height = Math.round(rect.height * devicePixelRatio);
    ctx.setTransform(1,0,0,1,0,0);
    ctx.scale(devicePixelRatio, devicePixelRatio);
    render();
  }
  window.addEventListener('resize', function() { resize(); });
  window.addEventListener('tabchange', function(e) { if(e.detail==='atlas') setTimeout(resize,0); });

  /* ---- Coordinate transform state ---- */
  var view = { tx: 0, ty: 0, scale: 1 };

  function mapToCanvas(gx, gy) {
    var rect = canvas.getBoundingClientRect();
    var s = Math.min(rect.width, rect.height) - 40;
    return {
      x: view.tx + 20 + gx * (s / GRID) * view.scale,
      y: view.ty + 20 + gy * (s / GRID) * view.scale,
    };
  }
  function canvasToMap(cx, cy) {
    var rect = canvas.getBoundingClientRect();
    var s = Math.min(rect.width, rect.height) - 40;
    return {
      x: (cx - view.tx - 20) / (s / GRID * view.scale),
      y: (cy - view.ty - 20) / (s / GRID * view.scale),
    };
  }

  /* ---- Decode buildings array [id,x,y,w,h,angle,zoneTypeId] ---- */
  var zoneTypeMap = town.zone_type_map || {};
  var buildings = (town.buildings || []).map(function(b) {
    return { id: b[0], x: b[1], y: b[2], w: b[3], h: b[4], angle: b[5], zone: zoneTypeMap[String(b[6])] || '' };
  });
  var buildingMeta = town.building_meta || {};

  /* ---- Build Quadtree ---- */
  var qt = new Quadtree(-1, -1, GRID+2, GRID+2);
  buildings.forEach(function(b) { qt.insert(b); });

  /* ---- Edit state ---- */
  var edits = {};   // building_id (str) -> partial meta
  var selectedId = null;

  /* ---- Pan / zoom ---- */
  var dragging = false, dragStartX, dragStartY, dragTx, dragTy;
  canvas.addEventListener('mousedown', function(e) {
    if (e.button !== 0) return;
    dragging = true;
    dragStartX = e.clientX; dragStartY = e.clientY;
    dragTx = view.tx; dragTy = view.ty;
  });
  canvas.addEventListener('mouseup',    function() { dragging = false; });
  canvas.addEventListener('mouseleave', function() { dragging = false; tooltip.style.display='none'; });
  canvas.addEventListener('mousemove', function(e) {
    var rect = canvas.getBoundingClientRect();
    var mx = e.clientX - rect.left;
    var my = e.clientY - rect.top;
    if (dragging) {
      view.tx = dragTx + (e.clientX - dragStartX);
      view.ty = dragTy + (e.clientY - dragStartY);
      render();
      tooltip.style.display = 'none';
      return;
    }
    // Hover hit-test via quadtree
    var gp = canvasToMap(mx, my);
    var nearest = qt.queryNearest(gp.x, gp.y, 6 / view.scale);
    if (nearest) {
      var meta = buildingMeta[String(nearest.id)] || {};
      var editMeta = edits[String(nearest.id)];
      var name = (editMeta && editMeta.name != null) ? editMeta.name : (meta.name || '');
      var addr = meta.address || '';
      var occ  = (editMeta && editMeta.occupancy != null) ? editMeta.occupancy : (meta.occupancy || '-');
      var jobs = (editMeta && editMeta.jobs != null) ? editMeta.jobs : (meta.jobs || '-');
      var lines = ['ID: '+nearest.id, 'Zone: '+nearest.zone];
      if (name) lines.push('Name: '+name);
      if (addr) lines.push('Addr: '+addr);
      lines.push('Occ: '+occ+'  Jobs: '+jobs);
      lines.push('Size: '+nearest.w.toFixed(1)+'×'+nearest.h.toFixed(1));
      tooltip.textContent = lines.join('\n');
      tooltip.style.display = 'block';
      tooltip.style.left = (mx + 14) + 'px';
      tooltip.style.top  = (my + 8)  + 'px';
      hoveredId = nearest.id;
    } else {
      tooltip.style.display = 'none';
      hoveredId = null;
    }
    render();
  });
  canvas.addEventListener('click', function(e) {
    if (Math.abs(e.clientX - dragStartX) + Math.abs(e.clientY - dragStartY) > 4) return;
    var rect = canvas.getBoundingClientRect();
    var gp = canvasToMap(e.clientX - rect.left, e.clientY - rect.top);
    var nearest = qt.queryNearest(gp.x, gp.y, 6 / view.scale);
    if (nearest) {
      openInspector(nearest.id);
    } else {
      closeInspector();
    }
  });
  canvas.addEventListener('wheel', function(e) {
    e.preventDefault();
    var rect = canvas.getBoundingClientRect();
    var mx = e.clientX - rect.left;
    var my = e.clientY - rect.top;
    var factor = e.deltaY < 0 ? 1.12 : 0.89;
    view.tx = mx - (mx - view.tx) * factor;
    view.ty = my - (my - view.ty) * factor;
    view.scale *= factor;
    view.scale = Math.max(0.2, Math.min(20, view.scale));
    render();
  }, {passive: false});

  var hoveredId = null;

  /* ---- Render ---- */
  function render() {
    var rect = canvas.getBoundingClientRect();
    var W = rect.width, H = rect.height;
    ctx.clearRect(0, 0, W, H);
    ctx.fillStyle = '#060810';
    ctx.fillRect(0, 0, W, H);

    var s = Math.min(W, H) - 40;
    var cellPx = (s / GRID) * view.scale;

    function cx(gx) { return view.tx + 20 + gx * cellPx; }
    function cy(gy) { return view.ty + 20 + gy * cellPx; }

    // ---- Water fill ----
    ctx.fillStyle = '#1a3a5a';
    (town.water_polys || []).forEach(function(poly) {
      ctx.beginPath();
      poly.forEach(function(p,i){ i===0 ? ctx.moveTo(cx(p[0]),cy(p[1])) : ctx.lineTo(cx(p[0]),cy(p[1])); });
      ctx.closePath(); ctx.fill();
    });

    // ---- District fills ----
    (town.districts || []).forEach(function(d) {
      ctx.fillStyle = zoneColorAlpha(d.zone, 0.18);
      ctx.strokeStyle = zoneColorAlpha(d.zone, 0.4);
      ctx.lineWidth = 0.5;
      ctx.beginPath();
      d.polygon.forEach(function(p,i){ i===0?ctx.moveTo(cx(p[0]),cy(p[1])):ctx.lineTo(cx(p[0]),cy(p[1])); });
      ctx.closePath(); ctx.fill(); ctx.stroke();
    });

    // ---- Roads (back to front) ----
    var labelBBoxes = [];
    var streets = [], arterials = [], rails = [];
    (town.roads || []).forEach(function(r) {
      if (r.type === 'rail') rails.push(r);
      else if (r.type === 'arterial' || r.type === 'highway') arterials.push(r);
      else streets.push(r);
    });

    function drawRoads(list, strokeStyle, lineWidth, dash) {
      ctx.strokeStyle = strokeStyle; ctx.lineWidth = lineWidth;
      ctx.setLineDash(dash || []);
      list.forEach(function(r) {
        if (!r.points || r.points.length < 2) return;
        ctx.beginPath();
        r.points.forEach(function(p,i){ i===0?ctx.moveTo(cx(p[0]),cy(p[1])):ctx.lineTo(cx(p[0]),cy(p[1])); });
        ctx.stroke();
      });
      ctx.setLineDash([]);
    }
    drawRoads(streets,   '#2a3a4a', 0.8);
    drawRoads(arterials, '#5a6a7a', 2.0);
    drawRoads(rails,     '#7a6a5a', 1.5, [6, 4]);

    // ---- Road labels ----
    if (cellPx > 2) {
      ctx.font = 'bold '+ Math.max(7, Math.min(12, cellPx * 0.5)) +'px Courier New';
      ctx.fillStyle = '#aabbcc';
      ctx.textBaseline = 'middle';
      arterials.forEach(function(r) {
        if (!r.points || r.points.length < 2) return;
        var mid = Math.floor(r.points.length / 2);
        var p = r.points[mid];
        var label = r.type.charAt(0).toUpperCase() + r.type.slice(1);
        var lx = cx(p[0]), ly = cy(p[1]);
        var tw = ctx.measureText(label).width;
        var bbox = { x: lx-tw/2-2, y: ly-7, w: tw+4, h: 14 };
        var overlap = labelBBoxes.some(function(b){
          return !(bbox.x+bbox.w<b.x || bbox.x>b.x+b.w || bbox.y+bbox.h<b.y || bbox.y>b.y+b.h);
        });
        if (!overlap) {
          ctx.fillText(label, lx - tw/2, ly);
          labelBBoxes.push(bbox);
        }
      });
    }

    // ---- Building footprints ----
    if (cellPx > 0.5) {
      buildings.forEach(function(b) {
        var bx = cx(b.x), by = cy(b.y);
        var bw = b.w * cellPx, bh = b.h * cellPx;
        var col = zoneColor(b.zone);
        ctx.save();
        ctx.translate(bx, by);
        ctx.rotate(b.angle);
        ctx.fillStyle = col;
        ctx.globalAlpha = 0.65;
        ctx.fillRect(-bw/2, -bh/2, bw, bh);
        ctx.globalAlpha = 1.0;
        if (b.id === hoveredId || b.id === selectedId) {
          ctx.strokeStyle = b.id === selectedId ? '#ffdd44' : '#ffffff';
          ctx.lineWidth = b.id === selectedId ? 2 : 1.5;
          ctx.strokeRect(-bw/2, -bh/2, bw, bh);
        }
        ctx.restore();
      });
    }
  }

  /* ---- Inspector ---- */
  function openInspector(bid) {
    selectedId = bid;
    var meta = Object.assign({}, buildingMeta[String(bid)] || {}, edits[String(bid)] || {});
    document.getElementById('insp-name').value = meta.name || '';
    document.getElementById('insp-occupancy').value = meta.occupancy || 0;
    document.getElementById('insp-jobs').value = meta.jobs || 0;
    document.getElementById('insp-notes').value = meta.notes || '';
    renderTagsUI(meta.tags || {});
    document.getElementById('inspector-title').textContent = 'Building #'+bid;

    // DB save button visibility
    var dbBtn = document.getElementById('insp-save-db');
    var proto = window.location.protocol;
    if (town.api_endpoint && (proto === 'http:' || proto === 'https:')) {
      dbBtn.style.display = '';
    } else {
      dbBtn.style.display = 'none';
    }
    drawer.classList.add('open');
    document.getElementById('insp-status').textContent = '';
    render();
  }
  function closeInspector() {
    selectedId = null;
    drawer.classList.remove('open');
    render();
  }
  document.getElementById('inspector-close').addEventListener('click', closeInspector);

  function collectEdits() {
    var tags = {};
    document.querySelectorAll('.tag-row').forEach(function(row) {
      var k = row.querySelector('.tag-key').value.trim();
      var v = row.querySelector('.tag-val').value.trim();
      if (k) tags[k] = v;
    });
    return {
      name:      document.getElementById('insp-name').value,
      occupancy: parseInt(document.getElementById('insp-occupancy').value, 10) || 0,
      jobs:      parseInt(document.getElementById('insp-jobs').value,      10) || 0,
      notes:     document.getElementById('insp-notes').value,
      tags:      tags,
    };
  }

  function renderTagsUI(tags) {
    var container = document.getElementById('insp-tags');
    container.innerHTML = '';
    Object.keys(tags).forEach(function(k) {
      appendTagRow(k, tags[k]);
    });
  }
  function appendTagRow(k, v) {
    var container = document.getElementById('insp-tags');
    var row = document.createElement('div');
    row.className = 'tag-row';
    var ki = document.createElement('input');
    ki.className = 'tag-key'; ki.value = k; ki.placeholder = 'key';
    var vi = document.createElement('input');
    vi.className = 'tag-val'; vi.value = v||''; vi.placeholder = 'value';
    var rm = document.createElement('button');
    rm.className='tag-rm'; rm.textContent='✕';
    rm.addEventListener('click', function(){ container.removeChild(row); });
    row.appendChild(ki); row.appendChild(vi); row.appendChild(rm);
    container.appendChild(row);
  }
  document.getElementById('insp-add-tag').addEventListener('click', function() {
    appendTagRow('', '');
  });

  /* ---- Save to DB ---- */
  document.getElementById('insp-save-db').addEventListener('click', function() {
    if (!selectedId || !town.api_endpoint) return;
    var payload = { town_id: town.town_id, building_id: selectedId, metadata: collectEdits() };
    document.getElementById('insp-status').textContent = 'Saving…';
    fetch(town.api_endpoint, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }).then(function(r) {
      if (r.ok) {
        edits[String(selectedId)] = collectEdits();
        document.getElementById('insp-status').textContent = '✓ Saved to database';
      } else {
        document.getElementById('insp-status').textContent = '✗ Error ' + r.status;
      }
    }).catch(function(err) {
      document.getElementById('insp-status').textContent = '✗ ' + err.message;
    });
  });

  /* ---- Export Edits JSON (single building) ---- */
  document.getElementById('insp-export-json').addEventListener('click', function() {
    if (!selectedId) return;
    edits[String(selectedId)] = collectEdits();
    _exportEditsJSON();
  });

  /* ---- Export SQL (single building) ---- */
  document.getElementById('insp-export-sql').addEventListener('click', function() {
    if (!selectedId) return;
    edits[String(selectedId)] = collectEdits();
    _exportEditsSQL();
  });

  /* ---- Toolbar: Export Edits JSON (all edits) ---- */
  document.getElementById('btn-export-edits-json').addEventListener('click', _exportEditsJSON);
  document.getElementById('btn-export-edits-sql').addEventListener('click',  _exportEditsSQL);

  function _exportEditsJSON() {
    var out = { town_id: town.town_id, town: town.town_name, edits: edits };
    downloadBlob(new Blob([JSON.stringify(out, null, 2)], {type:'application/json'}), 'town_edits.json');
  }
  function _exportEditsSQL() {
    var lines = ['-- Town building edits', '-- Generated: ' + new Date().toISOString()];
    Object.keys(edits).forEach(function(bid) {
      var e = edits[bid];
      var fields = [];
      if (e.name      != null) fields.push("name = '" + e.name.replace(/'/g,"''") + "'");
      if (e.occupancy != null) fields.push("occupancy = " + e.occupancy);
      if (e.jobs      != null) fields.push("jobs = " + e.jobs);
      if (e.notes     != null) fields.push("notes = '" + e.notes.replace(/'/g,"''") + "'");
      if (e.tags      != null) fields.push("tags = '" + JSON.stringify(e.tags).replace(/'/g,"''") + "'");
      if (fields.length) {
        lines.push("UPDATE buildings SET " + fields.join(', ') + " WHERE id = " + bid + ";");
      }
    });
    downloadBlob(new Blob([lines.join('\n')], {type:'text/plain'}), 'town_edits.sql');
  }

  /* ---- Save Snapshot HTML ---- */
  document.getElementById('btn-save-snapshot').addEventListener('click', function() {
    // Merge edits into building_meta then re-serialize the entire page
    var updatedMeta = JSON.parse(JSON.stringify(buildingMeta));
    Object.keys(edits).forEach(function(bid) {
      if (!updatedMeta[bid]) updatedMeta[bid] = {};
      Object.assign(updatedMeta[bid], edits[bid]);
    });
    var html = document.documentElement.outerHTML;
    // Replace building_meta JSON inside town-data script tag
    var updatedBlob = JSON.parse(document.getElementById('town-data').textContent);
    updatedBlob.building_meta = updatedMeta;
    var newData = JSON.stringify(updatedBlob, null, 0);
    // Replace the content of the town-data script tag
    var re = /(<script type="application\/json" id="town-data">)([\s\S]*?)(<\/script>)/;
    var newHtml = html.replace(re, '$1' + newData + '$3');
    downloadBlob(new Blob([newHtml], {type:'text/html'}), 'town_map_snapshot.html');
  });

  /* ---- Export PNG ---- */
  document.getElementById('btn-export-atlas-png').addEventListener('click', function() {
    render();
    canvas.toBlob(function(blob) { downloadBlob(blob, 'atlas.png'); });
  });

  /* Initial render */
  setTimeout(function() {
    var rect = canvas.getBoundingClientRect();
    canvas.width  = Math.round(rect.width  * devicePixelRatio);
    canvas.height = Math.round(rect.height * devicePixelRatio);
    ctx.setTransform(1,0,0,1,0,0);
    ctx.scale(devicePixelRatio, devicePixelRatio);
    render();
  }, 100);
}
"""


# ---------------------------------------------------------------------------
# Self-test / demo
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import random

    rng = random.Random(42)

    # Minimal numpy-like heightfield using nested lists
    try:
        import numpy as np
        hf = np.zeros((128, 128), dtype=np.float32)
        for i in range(128):
            for j in range(128):
                dx = (i - 64) / 64.0
                dy = (j - 64) / 64.0
                hf[i, j] = 0.4 + 0.5 * math.exp(-(dx**2 + dy**2) * 3) + rng.uniform(-0.05, 0.05)
        wm = hf < 0.35
    except ImportError:
        # fallback: nested lists
        hf = []
        for i in range(128):
            row = []
            for j in range(128):
                dx = (i - 64) / 64.0
                dy = (j - 64) / 64.0
                row.append(0.4 + 0.5 * math.exp(-(dx**2 + dy**2) * 3) + rng.uniform(-0.05, 0.05))
            hf.append(row)
        wm = [[hf[i][j] < 0.35 for j in range(128)] for i in range(128)]

    zones = ["residential_sf", "commercial", "industrial", "civic", "park"]
    placed = []
    for bid in range(1, 201):
        placed.append({
            "id": bid,
            "x": rng.uniform(5, 123),
            "y": rng.uniform(5, 123),
            "width":  rng.uniform(2, 8),
            "height": rng.uniform(2, 6),
            "angle":  rng.uniform(-math.pi/4, math.pi/4),
            "zone":   rng.choice(zones),
        })

    terrain = {
        "heightfield": hf,
        "river_splines": [
            [(20+i*2, 60+5*math.sin(i*0.4)) for i in range(25)],
            [(10,     80+i*0.5)             for i in range(30)],
        ],
        "water_mask": wm,
        "named_feature_positions": {
            "Mount Peak":    {"x": 64,  "y": 64},
            "River Delta":   {"x": 20,  "y": 100},
            "Forest Grove":  {"x": 100, "y": 30},
        },
        "sea_level": 0.35,
    }
    urban = {
        "roads": [
            {"type": "arterial", "points": [(10, 64), (60, 64), (118, 64)], "width": 4},
            {"type": "arterial", "points": [(64, 10), (64, 60), (64, 118)], "width": 4},
            {"type": "street",   "points": [(10, 40), (118, 40)],            "width": 2},
            {"type": "street",   "points": [(10, 90), (118, 90)],            "width": 2},
            {"type": "rail",     "points": [(5,  5),  (60, 60), (123, 90)],  "width": 2},
        ],
        "districts": [
            {"name": "Old Town",      "zone": "residential_sf", "polygon": [(10,10),(60,10),(60,60),(10,60)]},
            {"name": "Commerce Core", "zone": "commercial",     "polygon": [(60,10),(118,10),(118,60),(60,60)]},
            {"name": "South Park",    "zone": "park",           "polygon": [(10,60),(60,60),(60,118),(10,118)]},
            {"name": "Industrial Hub","zone": "industrial",     "polygon": [(60,60),(118,60),(118,118),(60,118)]},
        ],
        "placed_buildings": placed,
    }
    manifest = {
        "buildings": [
            {"id": b["id"], "zone": b["zone"], "width": b["width"], "height": b["height"],
             "floors": rng.randint(1, 8), "subtype": "generic"}
            for b in placed
        ]
    }
    enrichment = [
        {
            "id": i,
            "name": f"Building {i}",
            "address": f"{i*3} Main St",
            "occupancy": rng.randint(10, 200),
            "jobs": rng.randint(0, 100),
            "tags": {"type": rng.choice(["shop", "office", "home", "factory"])},
        }
        for i in range(1, 101)
    ]

    bundle(terrain, urban, manifest, enrichment,
           api_endpoint="http://localhost:8080/api/buildings",
           output_path="town_map.html")
    print("Demo complete — open town_map.html in your browser.")
