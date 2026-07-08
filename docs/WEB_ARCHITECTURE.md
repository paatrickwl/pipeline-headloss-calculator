# SUMPLEX Web Architecture

**Direction:** FastAPI backend + Vanilla HTML/JS frontend
**Key principle:** Zero changes to simulation logic — Python engine stays Python, frontend connects via REST API.

---

## Why This Stack

| Decision | Choice | Reason |
|---|---|---|
| Backend | FastAPI (Python) | Reuses all existing simulation code — Darcy-Weisbach, daily volume loop, xlsx parsing, PPTX generation |
| Frontend | Vanilla HTML/CSS/JS | Preserves exact widget design already built — chips, canvas table, autocomplete, IEA tabs — with no build toolchain |
| Styling | Custom CSS | Full pixel control; Tailwind would fight the hand-crafted SUMPLEX design |
| Session state | Browser JS (in-memory) | Mirrors desktop session model — no database, no auth, no cloud |
| File I/O | Browser File API + fetch FormData | xlsx/DXF uploaded via multipart; PPTX/XLSX streamed back as blob download |

---

## Architecture Diagram

```
Browser (HTML/CSS/JS)
│
│  User uploads xlsx/DXF via <input type="file">
│  User fills form fields
│  User clicks Run / Generate
│
├── fetch('/api/simulation/run', { method: 'POST', body: JSON })
│
│  FastAPI (localhost:8000)
│  ├── /api/headloss/calculate     → Controller.run()
│  ├── /api/dxf/parse              → ezdxf parsing
│  ├── /api/simulation/run         → PumpSimulationEngine.run()
│  ├── /api/schedule/parse         → xlsx pump ID extraction
│  ├── /api/weather/parse          → CSV/xlsx weather parsing
│  └── /api/report/generate        → ReportEngine → python-pptx → bytes
│
│  Response: JSON (for data) or binary blob (for file downloads)
│
└── Browser renders results:
    - Canvas table (summary forecast)
    - Detail treeview (daily simulation)
    - File download (XLSX/PPTX)
```

---

## API Endpoint Specification

### POST `/api/dxf/parse`
**Request:** multipart/form-data — `file: .dxf`
**Response:**
```json
{
  "pipelines": ["Pipeline_A", "Pipeline_B"],
  "segments": {
    "Pipeline_A": [
      { "label": "SEG-01", "length_m": 42.3, "start": [0,0], "end": [42.3,0] }
    ]
  }
}
```

### POST `/api/headloss/calculate`
**Request:**
```json
{
  "pipeline": "Pipeline_A",
  "segments": [...],
  "flow_ls": 50.0,
  "diameter_mm": 300.0,
  "roughness_mm": 0.007,
  "k90": 0.30,
  "head_out_unit": "m"
}
```
**Response:**
```json
{
  "rows": [
    { "label": "SEG-01", "length_m": 42.3, "velocity_ms": 0.71,
      "reynolds": 213000, "friction_f": 0.018,
      "hf_m": 0.14, "hm_m": 0.02, "htotal_m": 0.16, "cumulative_m": 0.16 }
  ],
  "summary": { "total_length_m": 42.3, "total_head_m": 0.16, "avg_velocity_ms": 0.71 }
}
```

### POST `/api/schedule/parse`
**Request:** multipart/form-data — `file: .xlsx`
**Response:**
```json
{ "pump_ids": ["MF4201", "MF4203", "MF3802", "MF4207", ...] }
```

### POST `/api/simulation/run`
**Request:**
```json
{
  "sumps": [
    { "name": "CW", "catchment_ha": 173.31, "top_mud_m": 18.7,
      "bottom_mud_m": 16.8, "final_elv_m": 16.8,
      "initial_elv_m": 20.0, "polynomial": [...] }
  ],
  "pumps": [
    { "pump_id": "MF4207", "sump_name": "CW", "plan_hrs_day": 22,
      "plan_debit_m3h": 350, "pump_type": "water",
      "is_transfer": false, "active_start": null, "active_end": null }
  ],
  "scenarios": {
    "SPO R1": [
      { "date": "2026-07-10", "rain_hours": 1.89, "intensity_mm": 4.27 }
    ],
    "Kering": []
  },
  "start_date": "2026-07-10",
  "end_date": "2026-08-10"
}
```
**Response:**
```json
{
  "summary": {
    "CW": {
      "SPO R1": { "kandas_air": "2026-07-24", "kandas_lumpur": "2026-08-05" },
      "Kering":  { "kandas_air": "2026-07-20", "kandas_lumpur": "2026-08-01" }
    }
  },
  "detail": {
    "CW": {
      "SPO R1": [
        { "date": "2026-07-10", "water_in": 2857, "mud_in": 143,
          "pump_out_water": 7700, "remain_water": 64130,
          "remain_mud": 29354, "elevation": 19.837, "kandas": false }
      ]
    }
  }
}
```

### POST `/api/report/generate`
**Request:** multipart/form-data
- `monitoring_xlsx`: .xlsx file
- `debit_xlsx`: .xlsx file
- `rain_xlsx`: .xlsx file
- `config`: JSON string (sumps, pumps, date range)

**Response:** `application/octet-stream` — .pptx binary
**Client handling:**
```javascript
const blob = await response.blob();
const url = URL.createObjectURL(blob);
const a = document.createElement('a');
a.href = url; a.download = 'report.pptx'; a.click();
```

---

## Frontend File Structure

```
web/
├── index.html          # Single-page app shell + IEA tab bar
├── css/
│   └── sumplex.css     # Full SUMPLEX design system (tokens, components)
├── js/
│   ├── app.js          # Tab routing, session state, New Session
│   ├── tab-headloss.js # Tab 1 logic — DXF upload, form, results table
│   ├── tab-simulation.js  # Tab 2 logic — sump/pump/weather forms, run sim
│   ├── tab-report.js   # Tab 3 logic — file upload, fetch+process, download
│   ├── canvas-table.js # SummaryCanvas — Canvas 2D API multi-header table
│   ├── autocomplete.js # Floating dropdown for pump entry
│   └── api.js          # All fetch() wrappers for FastAPI endpoints
└── assets/
    └── logo.png        # SUMPLEX logo
```

---

## Backend File Structure

```
backend/
├── main.py              # FastAPI app, CORS, route registration
├── routers/
│   ├── headloss.py      # /api/headloss/* endpoints
│   ├── simulation.py    # /api/simulation/* endpoints
│   ├── schedule.py      # /api/schedule/parse
│   ├── weather.py       # /api/weather/parse
│   └── report.py        # /api/report/generate
├── engine/
│   ├── headloss.py      # Darcy-Weisbach + Colebrook-White (extracted from app.py)
│   ├── simulation.py    # Daily volume loop engine (extracted from app.py)
│   └── report.py        # PPTX generation + matplotlib charts (extracted from app.py)
├── parsers/
│   ├── dxf.py           # ezdxf pipeline extraction
│   ├── schedule.py      # xlsx pump ID scan
│   ├── weather.py       # CSV/xlsx weather parsing
│   └── monitoring.py    # xlsx actuals parsing (debit, rain, elevation)
└── models/
    └── schemas.py       # Pydantic request/response models
```

---

## Session State (Browser JS)

All state lives in a plain JS object — mirrors the desktop in-memory model:

```javascript
const session = {
  sumps: [],              // SumpConfig[]
  pumps: [],              // PumpConfig[]
  schedulePumpIds: [],    // string[] from uploaded schedule
  weather: {              // { [scenarioName]: WeatherDay[] }
    'SPO R1': [], 'AccuWeather': [], 'BMKG': [], 'Kering': []
  },
  simResults: null,       // SimulationResponse | null
  lastInitElvs: {},       // { [sumpName]: number }
};

function newSession() {
  Object.assign(session, {
    sumps: [], pumps: [], schedulePumpIds: [],
    weather: { 'SPO R1': [], 'AccuWeather': [], 'BMKG': [], 'Kering': [] },
    simResults: null, lastInitElvs: {}
  });
  renderAll();
}
```

---

## Canvas Table (Web Port)

The `_SummaryCanvas` (tkinter canvas) maps to **Canvas 2D API** in JS:

```javascript
class SummaryCanvas {
  constructor(canvasEl) { this.ctx = canvasEl.getContext('2d'); }

  populate(sumps, initElvs, simResults) {
    const ctx = this.ctx;
    ctx.clearRect(0, 0, this.width, this.height);
    // Draw header rows (group → sub-group → column names)
    // Draw data rows per sump
    // Clickable sump rows → fire 'sump-click' event for detail view
  }

  clear() {
    this.ctx.clearRect(0, 0, this.width, this.height);
  }
}
```

---

## Deployment — Local / LAN

```bash
# Start backend
cd backend/
pip install fastapi uvicorn openpyxl pandas ezdxf python-pptx matplotlib pillow
uvicorn main:app --host 0.0.0.0 --port 8000

# Serve frontend (same machine or any HTTP server)
cd web/
python -m http.server 3000
# → open http://localhost:3000 in browser
# → mine site team: http://<server-ip>:3000
```

No npm, no Node.js, no build step required for the frontend.

---

## Migration Phases

| Phase | Scope | Deliverable |
|---|---|---|
| **0 — Now** | Desktop stabilisation | app.py fully working, all bugs fixed |
| **1 — Backend** | Extract engine to modules, wrap with FastAPI | `backend/` directory, tested endpoints |
| **2 — Tab 2 Web** | Pump Simulation tab in HTML/JS | Working web Tab 2 matching current widget design |
| **3 — Full Web** | All 3 tabs, LAN deployment | Complete web app, desktop deprecated |

---

## Key Constraints

1. **No breaking changes to simulation math** — engine extraction must be pure refactor, zero logic changes
2. **Design parity** — web UI must match the SUMPLEX design system exactly (colors, chips, canvas table, IEA tabs)
3. **File handling** — all xlsx/DXF processing stays on Python backend; browser only uploads and downloads blobs
4. **No auth required** — local/LAN deployment, no user accounts, no login
5. **Offline capable** — FastAPI runs on localhost; no internet dependency after installation
