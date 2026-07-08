# SUMPLEX — Product Requirements Document
**Version:** 1.0 · July 2026
**Current format:** Desktop App (Python / CustomTkinter)
**Future direction:** Web App (FastAPI + Vanilla HTML/JS)
**Domain:** Mining Dewatering Operations

---

## 1. Executive Summary

SUMPLEX is an integrated dewatering simulation platform for open-pit coal mining operations. It replaces fragmented Excel-based planning with a unified tool covering:

- **Head loss calculation** from DXF pipeline geometry
- **Multi-sump pump simulation** across multiple weather scenarios
- **Automated BCG-style PowerPoint report generation** from monitoring data

**Key outcome:** Scenario preparation time reduced from 2–3 days to minutes.

---

## 2. Problem Statement

### Operational Context
- Open-pit mines operate multiple sumps simultaneously with different catchment areas, elevations, and pump configurations
- Water inflow depends on rainfall, catchment area, and surface runoff — variable by weather scenario
- **Kandas prediction is critical** — running pumps dry causes mechanical failure
- Sump mud accumulation (~5% of water volume) must be tracked separately
- Weekly dewatering plans must be submitted to management with actuals vs. plan comparison

### Current Pain Points
| Pain Point | Impact |
|---|---|
| Manual Excel scenario building | 2–3 days per planning cycle |
| No DXF head loss integration | Pipe sizing done ad hoc |
| Chart rebuilding for weekly reports | 4–6 hours per report |
| No schedule-linked pump lookup | Errors in pump hour allocation |
| No unified what-if scenario tool | Risk of under/over-pumping |

---

## 3. Product Vision

> *"Give every dewatering engineer a simulation tool as powerful as a team of analysts — in a single click."*

### Product Principles
1. **Zero learning curve** — familiar to Excel users
2. **Data-in, insight-out** — import xlsx/DXF, click Run, get results
3. **Session-based** — each planning cycle starts fresh (no login required)
4. **Light mode enforced** — readability on mine-site monitors
5. **Export everything** — all results exportable to XLSX or PPTX

### Target Users
| User | Role | Primary Action |
|---|---|---|
| Dewatering Engineer | Primary | Plans weekly strategy, runs simulations, assigns pumps |
| Mine Planning Manager | Secondary | Reviews PPTX report, approves plan |

---

## 4. Tab 1 — Head Loss Calculator

### Purpose
Calculate friction and minor head losses in a dewatering pipeline defined by DXF geometry, using the Darcy-Weisbach equation with Colebrook-White friction factor.

### Inputs
| Field | Unit Options | Notes |
|---|---|---|
| DXF file | — | LWPOLYLINE / LINE segments extracted |
| Pipeline | Dropdown | Populated from DXF layer names |
| Unit system | Metric / Imperial | Toggles all unit labels |
| Flow Q | L/s · m³/s · m³/h | Free-text numeric |
| Diameter D | mm · m · in | Free-text numeric |
| Roughness ε | mm | Default: 0.007 (steel pipe) |
| DXF units | m · cm · mm · ft | Scale factor for segment lengths |
| K90 (elbow) | — | Default: 0.30 |
| Head out unit | m · ft · kPa · bar | Output unit only |

### Outputs
- **Segment table**: pipe label, length, velocity, Reynolds number, friction factor, friction head loss, minor head loss, total head loss (per segment + cumulative)
- **Summary row**: total pipeline length, total head loss, average velocity
- **DXF preview pane**: plan view (X,Y) with optional GeoTIFF basemap overlay
- **CSV export**: all segment data

### Calculation Method
```
Re = V × D / ν
1/√f = −2·log(ε/(3.7D) + 2.51/(Re·√f))   [Colebrook-White, iterative]
h_f  = f × (L/D) × (V²/2g)                 [friction loss per segment]
h_m  = K90 × (V²/2g)                        [minor loss per elbow]
h_total = Σ(h_f + h_m) all segments
```

### Actions
- Load DXF, Load Basemap (GeoTIFF), Calculate, Export CSV, Fit View, Zoom +/−

---

## 5. Tab 2 — Pump Simulation

### Purpose
Simulate daily dewatering across multiple sumps and weather scenarios. Predict kandas air (water dry-out) and kandas lumpur (mud dry-out) dates for each sump under each scenario.

### Left Panel — Data Input

#### Card 1: Sump Data
- Treeview: Name · Catchment (Ha) · Top Mud (m) · Bottom Mud (m) · Final Elv (m)
- Actions: Import xlsx · Add · Edit · Delete
- Sump polynomial defines elevation as function of water+mud volume

#### Initial Elevation Section (bottom of Sump card)
- 2-column grid, one entry per sump
- User inputs starting elevation (mdpl) for simulation start
- Dynamically rebuilt when sumps are added/removed/imported

#### Card 2: Pumps by Sump
- **Schedule import**: load maintenance .xlsx → extracts pump IDs automatically (scans row 2, every 9 columns)
- **Chip UI**: each assigned pump appears as a teal chip per sump group
- **Autocomplete**: typing in entry filters `_schedule_pump_ids` by substring match; selecting opens specs dialog with pump ID + sump pre-filled
- **Fallback**: if no schedule loaded, user types pump ID manually then Enter

**Pump Specs Dialog Fields:**
| Field | Notes |
|---|---|
| Pump ID | Pre-filled from autocomplete or manual entry |
| Plan hours/day | e.g. 20 |
| Plan debit (m³/h) | e.g. 350 |
| Assigned sump | Pre-filled from which sump block entry was in |
| Pump type | Water pump / Slurry pump |
| Transfer pump | Toggle — pumps to another sump |
| Transfer to sump | Shown when transfer pump checked |
| Active start | Optional — blank = sim start |
| Active end | Optional — blank = until kandas |

#### Card 3: Weather Scenarios
- 4 scenario tabs: **SPO R1 · AccuWeather · BMKG · Kering**
- Each scenario: treeview with Date · Rain Hours · Intensity (mm)
- Actions: Import CSV/Excel · Add row manually
- Kering = zero rainfall (dry baseline for fastest kandas prediction)
- Rainfall (mm) = rain_hours × intensity — derived column

### Right Panel — Results

#### Control Bar
- Simulation period: start date + end date (calendar picker or auto from weather data)
- **Run Simulation** button — executes all scenarios for all sumps
- **↓ Export** — exports summary as XLSX
- **Last run:** teal timestamp (HH:MM)

#### Summary Forecast Canvas
Custom multi-header canvas table — columns:

| Group | Sub-group | Column |
|---|---|---|
| **AKTUAL** | Elv | Act · Top Mud · Bottom Mud · Final |
| **AKTUAL** | Volume (Pumping) | Water (m³) · Mud (m³) |
| **FORECAST** *(per scenario)* | — | Kandas Air · Kandas Lumpur |

Actions: Copy table (image to clipboard) · Export XLSX

#### Detail View
- Sump selector + Scenario selector + Period start/end + Apply
- Actions: Export XLSX · Capture (image to clipboard)
- **Detail table sections**: Inflow · In Flow · Pompa (per pump EWH + Debit) · Outflow · Remain Volume · Elevation

### Simulation Engine Logic
```
rainfall_mm    = rain_hours × intensity_mm_per_hr
water_in       = rainfall_mm × catchment_ha × 10
mud_in         = water_in × 0.05
pump_out_water = Σ (ewh × debit) per active pump
remain_water   = prev_water + water_in − pump_out_water
remain_mud     = prev_mud   + mud_in   − pump_out_mud
elevation      = polynomial_inverse(remain_water + remain_mud)
kandas_air     = first day remain_water ≤ 0
kandas_lumpur  = first day remain_mud   ≤ 0
```

Transfer pumps: volume removed from source sump added to target sump.

---

## 6. Tab 3 — Report Generator

### Purpose
Parse actual monitoring data from xlsx files and generate a BCG-style PowerPoint report comparing actuals vs. plan for each sump (rain + elevation) and each pump (EWH + debit).

### Required Data Inputs
| Input | Format | Content |
|---|---|---|
| Monitoring xlsx | .xlsx / .xlsm | Pump debit actuals by date (columnar by pump) |
| Debit xlsx | .xlsx / .xlsm | Database Debit tab — pump flow records |
| Rain & Elevation xlsx | .xlsx / .xlsm | Daily rain (mm) and sump elevation actuals |
| Sync from Tab 2 | Internal | Sump + pump plan data |

### Workflow
1. Sync sump + pump config from Tab 2
2. Browse and load all three xlsx files
3. Select report date range
4. Assign pumps to sumps in sump-pump panel
5. Click **Fetch & Process** — parses all xlsx, aligns dates
6. Preview chart for any sump
7. Click **Generate Report** → save .pptx

### PPTX Report Contents
- **Per-sump slide**: grouped bar chart (plan vs actual rain) + dual-axis elevation lines
- **Per-pump slide**: grouped bar chart (plan vs actual debit m³/h) + dual-axis EWH lines
- Amber column highlight: days where actual EWH < plan EWH
- "STB Kandas" watermark on pump charts where pump ran dry
- What-if elevation overlay (dashed teal line) when scenario data present

### Chart Color Specification
| Element | Color |
|---|---|
| Plan rain bars | `#2E74B5` (blue) |
| Actual rain bars | `#ED7D31` (amber) |
| Plan elevation line | `#C00000` (red), markers |
| Actual elevation line | `#FFC000` (yellow), markers |
| What-if elevation | `#1D9E75` (teal), dashed |
| EWH plan line | `#1F3864` (navy), dashed |
| EWH actual line | `#ED7D31` (amber) |
| Pump chart border | `#7030A0` (purple), 1.8px |
| Background | White, no spines |

---

## 7. Non-Functional Requirements

| Requirement | Specification |
|---|---|
| Appearance mode | Light mode enforced — `ctk.set_appearance_mode("Light")` |
| Platform | Windows 10/11 (desktop); any OS browser (web) |
| File dialogs | All `filedialog` calls must pass `parent=self` to prevent hiding behind main window |
| Session reset | "New Session" must clear: dates, init elevations, pumps, weather, simulation results, canvas, detail table, dropdowns |
| Performance | Simulation for 5 sumps × 4 scenarios × 180 days < 3 seconds |
| Export formats | XLSX (openpyxl), PPTX (python-pptx), CSV (pandas), PNG (matplotlib) |

---

## 8. Core Data Structures

```python
@dataclass
class SumpConfig:
    name: str
    catchment_ha: float
    top_mud_m: float
    bottom_mud_m: float
    final_elv_m: float
    # polynomial coefficients for volume → elevation mapping

@dataclass
class PumpConfig:
    pump_id: str
    sump_name: str
    plan_hrs_day: float
    plan_debit_m3h: float
    pump_type: str          # "water" | "slurry"
    is_transfer: bool
    transfer_to: str | None
    active_start: date | None
    active_end: date | None

@dataclass
class WeatherDay:
    date: date
    rain_hours: float
    intensity_mm: float
    # rainfall_mm = rain_hours × intensity_mm (derived)

@dataclass
class SimDay:
    date: date
    water_in: float
    mud_in: float
    pump_out_water: float
    remain_water: float
    remain_mud: float
    elevation: float
    kandas: bool
    kandas_lumpur: bool
```

---

## 9. File Format Reference

| File Type | Library | Key Operation |
|---|---|---|
| `.dxf` | ezdxf | `msp.query("LWPOLYLINE LINE")` → segment lengths |
| `.xlsx` schedule | openpyxl | Scan row 2 for pump IDs (every 9 columns) |
| `.xlsx` monitoring | pandas | Pivot by date × pump for EWH / debit actuals |
| `.csv` weather | pandas | Date · rain_hours · intensity columns |
| `.pptx` output | python-pptx | Add slide per sump + per pump, embed matplotlib PNG |
| GeoTIFF basemap | Pillow + rasterio | Overlay on DXF canvas preview |
