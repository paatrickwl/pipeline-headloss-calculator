# HANDOFF — DXF Pipeline Head Loss Calculator (v1.0)

> **Read this first, in full, before changing a single line.**
> This document is the source of truth for the project. Where this document and
> the original PRD disagree, **this document wins** — it records corrections that
> were made *after* the PRD and signed off by the product owner (see §3 and §10).

---

## 0. TL;DR for the next person

You are inheriting a **finished, working v1.0**. It is a small, deterministic
desktop calculator. Your job is to keep it sustainable, not to rebuild it.

- **What it is:** an offline Windows app that reads a 3D DXF, lists the pipelines
  in it, and computes pump head (Total Dynamic Head) for one selected pipeline.
- **What it is NOT:** it has **no AI, no LLM, no network calls, no telemetry, no
  database**. It is pure math on imported inputs. Do not add any of those things.
  "Just importing the inputs will do" — that is the entire runtime model.
- **State of the code:** all three test suites pass. The physics is verified to
  six decimals against a hand calculation. The GUI logic is verified headlessly.
- **The one thing not machine-verified here:** the literal Tk window render, because
  the build sandbox had no display. Run `python main.py` on Windows once to eyeball it.

If you do nothing else, run this and confirm green before you touch anything:
```bash
python -m tests.test_parser
python -m tests.test_physics
python -m tests.test_controller
```

---

## 1. Mission & success criteria

**Mission.** Give a mining dewatering engineer a fast, offline, trustworthy way to
turn a surveyed pipeline (as a DXF polyline) plus a few hydraulic inputs into the
pump head they must design for.

**A run is "successful" when**, for a selected polyline and the inputs
(Q, D, ε, units), the app reports:
1. **Major loss** (friction along the pipe),
2. **Minor loss** (terrain bends),
3. **Static head** (elevation gain), and
4. **Total Dynamic Head (TDH)** = major + minor + static,
plus the supporting numbers (velocity, Reynolds, friction factor) and an optional
CSV of the per-segment table.

**Non-goals (v1.0).** Valves, reducers, tees, fittings, pump-curve matching,
branched/networked piping, NPSH, surge/water-hammer, transient analysis, and any
form of file editing or CAD authoring. See §6 for the hard scope line.

---

## 2. The runtime model (indisputable)

```
DXF file  ─►  parse polylines  ─►  user picks one + enters Q, D, ε, units
                                          │
                                          ▼
                          deterministic physics (closed-form)
                                          │
                                          ▼
                 Major / Minor / Static / TDH  (+ optional CSV)
```

- **Deterministic.** Same inputs → same outputs, always. No randomness, no model
  inference, no external services. This is a guarantee engineers will rely on.
- **Offline.** Zero network dependency. The packaged `.exe` runs air-gapped.
- **Single user, single document, single run.** No persistence between runs beyond
  what the user exports to CSV themselves.

**Do not** introduce: cloud calls, an LLM "assistant", auto-updating, analytics, or
a hidden cache. They would break the trust model and the offline guarantee.

---

## 3. Indisputable physics (the locked equations)

These are settled. Changing any of them is a **breaking change** requiring product
sign-off and new golden numbers (§12).

| Quantity | Formula | Notes |
|---|---|---|
| Cross-section area | `A = π·D²/4` | D in metres |
| Velocity | `v = Q / A` | Q in m³/s |
| Velocity head | `v² / (2g)` | reused by both losses |
| Reynolds number | `Re = v·D / ν` | ν = kinematic viscosity |
| Friction factor (turbulent) | `f = 0.25 / [log₁₀( ε/(3.7D) + 5.74/Re^0.9 )]²` | **Swamee-Jain** (explicit Colebrook approximation) |
| Friction factor (laminar) | `f = 64 / Re` | used when `Re < 2300` |
| **Major loss** | `h_f = f · (L/D) · v²/(2g)` | Darcy-Weisbach; L = total developed length |
| Bend coefficient | `K_θ = K90 · √(θ/90)` | θ = deflection angle in degrees |
| Micro-bend filter | `θ < 3° → K = 0` | suppresses CAD/terrain jitter |
| **Minor loss** | `h_m = Σ ( K_θ · v²/(2g) )` | summed over every interior vertex |
| **Static head** | `H_s = Z_out − Z_in` | last vertex Z minus first vertex Z |
| **TDH** | `h_f + h_m + H_s` | the deliverable |

**Deflection angle definition (READ THIS — it is the #1 trap).**
θ is the **turn angle between flow-direction vectors**:
```
d_in  = P2 − P1   (flow into the vertex)
d_out = P3 − P2   (flow out of the vertex)
θ     = angle(d_in, d_out)      via the dot product, clamped to [-1,1]
```
- Straight pipe → θ = 0° (no bend).
- Right-angle elbow → θ = 90° (so K_θ = K90 exactly).
- U-turn → θ = 180°.

> The original PRD said `θ = 180° − α`. **That was wrong** and is corrected here.
> The PRD defined the vectors flow-aligned, which already gives the turn angle, so
> subtracting from 180 would report a straight pipe as a 180° bend. The product owner
> confirmed θ = α. Endpoints (first/last vertex) have no defined angle → `NaN`.

---

## 4. Locked decisions & their rationale (institutional memory)

These were debated and decided. Do not silently reverse them.

1. **Darcy-Weisbach only. Hazen-Williams / the `C` coefficient is DELETED.**
   Rationale: dewatering may later involve light slurry (non-water density/viscosity).
   Hazen-Williams is valid only for water near room temperature; Darcy-Weisbach is
   fluid-agnostic. There must be **no `C` input anywhere** in UI or logic.

2. **Friction factor via Swamee-Jain, not iterative Colebrook-White.**
   Rationale: closed-form, no convergence loop, accurate to ~1% over the normal range.
   Laminar regime falls back to `64/Re`.

3. **Roughness is always entered in millimetres (ε / e).** Typical HDPE ≈ 0.0015–0.007 mm.
   Internally converted to metres. There is no inches-roughness path.

4. **θ = α (turn angle).** See §3. Already implemented correctly.

5. **Stray `LINE` entities are logged and ignored, never blocking.**
   Rationale: mining DXFs are messy (construction lines, text leaders). Blocking would
   force users back into AutoCAD and ruin the UX. The UI shows a status note like
   "Note: 3 disconnected line entities ignored." and proceeds with the polylines.

6. **Fluid defaults to water at ~20 °C** (ν = 1.004×10⁻⁶ m²/s, ρ = 998.2 kg/m³).
   Exposed via `physics.FluidProperties` for a future slurry mode, but **not** wired
   to the UI in v1.0.

7. **K90 default = 0.30**, user-overridable in the UI (advanced field). This models a
   gradual long-radius/terrain bend, not a sharp threaded elbow (~0.9). It is a
   *parameter*, not a constant of nature — let users change it.

8. **DXF drawing units default to metres**, with an `m`/`ft` selector. DXF files carry
   no intrinsic unit; survey files are almost always metres. The selector scales both
   length and Z to SI before any physics runs.

---

## 5. Architecture & separation of concerns

The cardinal rule: **physics and CAD never touch the GUI, and the GUI never does math.**
There are four clean layers. A change in one should not ripple into the others.

```
┌──────────────────────────────────────────────────────────────┐
│  VIEW            app.py            CustomTkinter widgets only  │  ← no math, no ezdxf
│                  main.py           entry point                 │
├──────────────────────────────────────────────────────────────┤
│  ORCHESTRATION   src/controller.py load→select→calc→export    │  ← no tkinter, no math
├──────────────────────────────────────────────────────────────┤
│  DOMAIN          src/dxf_parser.py ezdxf ingestion            │
│                  src/physics.py    fluid dynamics engine       │  ← pure logic
│                  src/geometry.py   vector math + state table   │
│                  src/units.py      all unit ↔ SI conversions   │
└──────────────────────────────────────────────────────────────┘
```

**Dependency direction is strictly downward.** Allowed imports:

| Module | May import | Must NOT import |
|---|---|---|
| `geometry.py` | numpy, pandas, math | ezdxf, customtkinter, physics, controller |
| `units.py` | (stdlib only) | everything else |
| `dxf_parser.py` | ezdxf, pandas, `geometry` | physics, units, customtkinter, controller |
| `physics.py` | math, pandas, `geometry`, `units` | ezdxf, customtkinter, controller |
| `controller.py` | `dxf_parser`, `physics`, `geometry`, `units` | **customtkinter / tkinter (NEVER)** |
| `app.py` | customtkinter, `controller`, `units` | ezdxf, physics, geometry (reach them via controller) |

**Why `controller.py` is GUI-free (important):** it lets the entire app flow be
tested without a display (`tests/test_controller.py`). If you ever find yourself
importing `tkinter` into the controller, stop — you are breaking the test strategy.

### Module responsibilities (one sentence each)
- **`geometry.py`** — turn a list of 3D points into segment lengths, deflection
  angles, K-factors (with the micro-bend filter), and the canonical state table.
- **`units.py`** — convert every UI unit to/from SI; the *only* place conversion
  constants live.
- **`dxf_parser.py`** — open a DXF, keep only POLYLINE/LWPOLYLINE, hand clean point
  lists to geometry, and report anything that needs a status note (stray LINEs, closed
  loops, arc bulges, 2D-elevation LWPOLYLINEs).
- **`physics.py`** — given SI inputs and a state table, compute velocity, Re, f,
  major/minor/static/TDH; `run_calculation()` is the unit-aware wrapper the UI uses.
- **`controller.py`** — hold app state (parsed result, last calc), expose
  load/list/calculate/format/export as plain methods.
- **`app.py`** — draw widgets, read fields, call the controller, render results.

---

## 6. Hard scope line (what v1.0 must refuse to grow into)

Out of scope. If a stakeholder asks for these, they are **v2+ features**, not bug fixes:
- Valves, reducers, expansions, tees, manifolds, any inline fitting K-tables.
- Multiple connected pipelines / network solving / flow splitting.
- Pump curve intersection, operating point, NPSHa/NPSHr, cavitation.
- Slurry rheology (Bingham/Durand), settling velocity, concentration effects.
- Transient/water-hammer, thermal effects, compressible flow.
- Editing the DXF or writing CAD geometry back out.
- Auto-stitching disconnected `LINE` entities into a path (explicitly rejected — see §4.5).

---

## 7. Data structures (the contracts between layers)

### 7.1 The state table (the spine of the app)
A pandas `DataFrame`, **exact column order**, one row per polyline vertex:

```
[ Point_ID, X, Y, Z, Segment_Length, Deflection_Angle, K_Factor, Minor_Loss ]
```

| Column | Meaning | Filled by | Notes |
|---|---|---|---|
| `Point_ID` | 0-based vertex index | geometry | |
| `X,Y,Z` | coordinates (drawing units, then scaled to m) | parser→geometry | |
| `Segment_Length` | distance from previous vertex to this one | geometry | row 0 = 0.0; `total = sum()` |
| `Deflection_Angle` | turn angle θ at this vertex (deg) | geometry | endpoints = `NaN` |
| `K_Factor` | `K90·√(θ/90)`, micro-bend filtered | geometry | endpoints = 0.0 |
| `Minor_Loss` | `K·v²/2g` | **physics** | `NaN` until a calc runs |

> **Trap:** `Minor_Loss` is intentionally `NaN` after parsing — it needs velocity,
> which only exists once the user enters Q and D. Do not "fix" the NaN in the parser.

### 7.2 Parser outputs
- `Pipeline` — `name`, `handle`, `dxf_type`, `layer`, `points`, `is_closed`, `warnings`,
  `.segment_count`, `.state_table(k90)`.
- `ParseResult` — `pipelines[]`, `line_entity_count`, `skipped_types{}`, `warnings[]`,
  `.has_ignored_lines`, `.line_ignore_note`.

### 7.3 Physics outputs
- `HeadLossResult` — geometry summary (length, static head, bends, ΣK), flow
  (area, velocity, Re, regime, f, velocity head), losses (major, minor, TDH), and an
  echo of the SI inputs. `.in_units(head_unit)` converts the head-bearing fields.

---

## 8. Units & conversion (single source of truth = `units.py`)

| Input | UI units | → SI | Factor |
|---|---|---|---|
| Flow Q | L/s | m³/s | ×1e-3 |
| Flow Q | m³/hr | m³/s | ÷3600 |
| Flow Q | GPM (US) | m³/s | ×6.309019640e-5 |
| Diameter D | mm | m | ×1e-3 |
| Diameter D | in | m | ×0.0254 |
| Roughness ε | mm (always) | m | ×1e-3 |
| DXF length & Z | m | m | ×1 |
| DXF length & Z | ft | m | ×0.3048 |
| Head out | m | m | ×1 |
| Head out | ft | m→ft | ×3.280839895 |

System presets: **metric** = {L/s, mm, m, m}, **imperial** = {GPM, in, ft, ft}.

> **Trap:** if you add a unit, add it **only** in `units.py`. Never hardcode a factor
> in physics or the UI. Everything downstream is SI.

---

## 9. Constants (current values — change deliberately, then re-bless golden numbers)

| Constant | Value | Location |
|---|---|---|
| Gravity g | 9.80665 m/s² | `physics.G` |
| Water ν (20 °C) | 1.004e-6 m²/s | `physics.WATER_20C_NU` |
| Water ρ (20 °C) | 998.2 kg/m³ | `physics.WATER_20C_RHO` |
| Laminar limit | Re < 2300 | `physics.LAMINAR_RE_LIMIT` |
| Regime label split | turbulent ≥ 4000 else transitional | `physics.friction_factor` |
| Micro-bend threshold | θ < 3° → K=0 | `geometry.MICRO_BEND_DEG` |
| Reference bend | 90° | `geometry.REFERENCE_BEND_DEG` |
| Default K90 | 0.30 | `geometry.DEFAULT_K90` |

> Note the transitional band (2300 ≤ Re < 4000) currently uses the Swamee-Jain value
> with a "transitional" *label*. Real transitional flow is genuinely uncertain; this is
> an accepted simplification, not a bug.

---

## 10. Deviations from the original PRD (and why)

The PRD in `/PRD_Head_Loss_Calculator_App.pdf` is **superseded** on these points:

| PRD said | We do | Reason |
|---|---|---|
| Roughness "e **or** C" | ε (mm) only, Darcy-Weisbach | C/Hazen-Williams is water-only; slurry-ready |
| `θ = 180° − α` | `θ = α` (turn angle) | PRD's vectors are flow-aligned; 180−α is wrong |
| (didn't specify f) | Swamee-Jain explicit | avoids Colebrook iteration |
| "ask the user" on stray LINEs | log & ignore, show a note | messy mining DXFs; better UX |
| (didn't specify fluid) | water 20 °C default | needed for Re; slurry hook left open |

Anyone re-reading the PRD must be told these five things, or they will "fix" correct code.

---

## 11. Edge cases — handled vs. open

**Handled today:**
- Consecutive duplicate vertices → removed (they would create a 0-length segment and an
  undefined angle). Reported in `Pipeline.warnings`.
- LWPOLYLINE (2D) → Z taken from entity elevation; flagged "static head may be 0".
- Closed polyline → treated as an open inlet→outlet path; closing segment ignored; flagged.
- Arc bulges in LWPOLYLINE → treated as straight chords; flagged.
- Laminar flow → `64/Re`. Zero/negative flow or diameter → `ValueError` surfaced in UI.
- Non-numeric / non-positive UI inputs → caught with a clear message box.

**Open / not yet handled (candidate v1.1 hardening):**
- A polyline whose Z is all zero but the user expected elevation (silent +0 static head).
- Extremely short segments relative to diameter (no L/D sanity warning).
- Very high roughness ratio ε/D outside Swamee-Jain's validated band (no warning).
- Unicode/locale decimal commas in entry fields (expects `.` decimal).
- Multi-megabyte DXFs (no progress indicator; parse is synchronous on the UI thread).

---

## 12. Golden regression values (freeze these; any change here = a real change)

Sample DXF "Pipeline A" (generated by `tests/make_sample_dxf.py`): a 3D polyline with
three clean 90° bends, total length 35 m, +5 m rise. Inputs: **Q = 50 L/s, D = 300 mm,
ε = 0.007 mm, water 20 °C, K90 = 0.30, DXF units = m.**

| Quantity | Expected |
|---|---|
| Area A | 0.0706858 m² |
| Velocity v | 0.7073553 m/s |
| Reynolds Re | 211 361.15 |
| Friction factor f | 0.01558614 |
| Velocity head | 0.0255108 m |
| Major loss | 0.0463885 m |
| Minor loss (ΣK = 0.90) | 0.0229597 m |
| Static head | +5.000000 m |
| **TDH** | **5.0693482 m** (= 16.6317 ft) |

> **Doc-fix (implementation pass, see footer note):** the velocity head was
> originally transcribed here as `0.0255106`. Independent recomputation —
> `v²/(2g)` with `v = 0.7073553026...` and `g = 9.80665` — gives `0.02551083`,
> i.e. **0.0255108**, not `0.0255106`. This is also the only value consistent
> with this table's own Major loss figure: `f·(L/D)·v_head = 0.0463885` only
> holds when `v_head ≈ 0.0255108`; plugging in `0.0255106` rounds Major loss
> to `0.0463880`, which contradicts the row above it. Corrected per this
> document's own rule: "treat that as a bug in this document and fix the
> document." All other golden values were verified to match exactly.

Also locked by the tests: a 45° bend → K = 0.30·√0.5 = 0.2121; a 1.40° micro-bend → K = 0;
LWPOLYLINE at elevation 12 → constant Z, static head 0; one stray LINE → ignored with a note;
CSV header = the exact 8-column schema.

If a code change moves any of these and it was *intended*, update this table in the
same commit and say why.

---

## 13. How to work on this (Cowork onboarding)

1. **Orient:** read this file, then read `src/geometry.py` and `src/physics.py` top to
   bottom (they are short and heavily commented). Then skim `dxf_parser.py`.
2. **Set up:**
   ```bash
   python -m venv venv && source venv/bin/activate   # Windows: venv\Scripts\activate
   pip install -r requirements.txt
   ```
   (Headless Linux also needs the OS Tk package to launch the window:
   `sudo apt-get install python3-tk`. Not needed just to run the tests.)
3. **Prove the baseline:** run all three test modules; confirm green (§0).
4. **Make a change** in the lowest layer that owns the concern (see §5 table).
5. **Re-run tests.** If you changed physics or geometry, also re-check §12 by hand.
6. **If you touched the UI,** run `python main.py` on a machine with a display and
   click through: upload → select → metric calc → imperial calc → CSV export.
7. **Keep the layers clean.** If a fix tempts you to import tkinter into the controller
   or a constant into the UI, you are solving it in the wrong layer.

### Definition of done for any change
- [ ] Lowest-appropriate layer modified; dependency rules (§5) intact.
- [ ] All three test suites pass.
- [ ] Golden numbers (§12) unchanged, or intentionally updated + explained.
- [ ] New unit added? It exists only in `units.py`.
- [ ] New edge case? It is reported via `warnings`, not a crash.
- [ ] GUI change visually verified once on Windows.

---

## 14. Build & ship (Windows .exe)

Full commands in `BUILD_WINDOWS.txt`. Essentials:
```
pip install -r requirements.txt
python main.py                         # run from source first
pyinstaller DXFHeadLossCalculator.spec # → dist\DXFHeadLossCalculator.exe
```
- The spec bundles CustomTkinter assets via `collect_all("customtkinter")` — **omitting
  this is the classic cause of a blank/crashing window.** Keep it.
- `collect_submodules("ezdxf")` pulls ezdxf's dynamically imported entity modules.
- `console=False` → no terminal window. First `--onefile` launch is a bit slow
  (self-extract to temp); acceptable for a desktop tool.
- Build on the same OS/arch you ship to. There is no cross-compile.

---

## 15. Dependencies & versions (pinned)
```
ezdxf==1.4.4          CAD parsing
pandas==3.0.2         state table
numpy==2.4.4          vector math
customtkinter==5.2.2  UI
pyinstaller==6.11.1   packaging
```
Standard library only beyond these. **No** requests/urllib, no ML libs, no DB driver —
keep it that way to preserve the offline guarantee.

---

## 16. Risks, watch-items & honest caveats

- **Tk render unverified in CI.** The build environment had no display; window layout
  was validated only by byte-compile + headless controller tests. First Windows run is
  the real visual check.
- **K90 is an engineering judgment, not a measured constant.** The 0.30 default and the
  `√(θ/90)` interpolation are simplifications of real bend losses (which depend on radius
  ratio, Re, and 3D geometry). This is acceptable for v1.0 design estimates; document it
  to users, don't oversell precision.
- **DXF unit ambiguity.** If a survey file is in feet but the user leaves the selector on
  metres, every length/elevation is silently wrong by 3.28×. Consider a future heuristic
  warning (e.g., flag suspiciously small/large coordinate ranges).
- **Single-threaded parse.** Large DXFs block the UI thread briefly. Fine now; revisit if
  files grow.
- **Reference ZIP was never received** during development; physics was validated against
  textbook Swamee-Jain and a hand calc, not against the (missing) internal reference set.
  If those references surface, re-validate K90 conventions and the water properties.

---

## 17. Roadmap (suggested, not committed)
- **v1.1 (hardening):** DXF-unit sanity warning; locale-decimal handling; progress bar
  for big files; "all-Z-zero" static-head warning; export results summary (not just the
  segment table).
- **v1.2 (fluids):** wire `FluidProperties` to the UI (ρ, ν, or temperature presets) for
  light slurry — the engine already accepts it.
- **v2 (fittings):** named fitting K-table (valves, reducers, tees) as discrete loss
  elements the user places on a pipeline. This is a real scope expansion — new data model.

---

## 18. Glossary
- **TDH** — Total Dynamic Head; total head a pump must deliver (m or ft of fluid).
- **Major loss** — friction loss along straight pipe (Darcy-Weisbach).
- **Minor loss** — local losses at bends/fittings (here, terrain bends only).
- **Static head** — elevation difference inlet→outlet.
- **Deflection angle θ** — how much the pipe turns at a vertex (0° = straight).
- **K / K90** — minor-loss coefficient / its value for a 90° bend.
- **ε (epsilon)** — absolute pipe roughness (mm in UI, m internally).
- **Re** — Reynolds number; dimensionless flow regime indicator.
- **Swamee-Jain** — explicit formula approximating Colebrook-White for f.
- **LWPOLYLINE / POLYLINE** — DXF entity types; LWPOLYLINE is 2D (constant elevation),
  POLYLINE can be true 3D.

---

## 19. File manifest
```
main.py                       entry point
app.py                        CustomTkinter view
requirements.txt              pinned deps
DXFHeadLossCalculator.spec    PyInstaller build spec
BUILD_WINDOWS.txt             venv + build commands
README.md                     user-facing overview
README_PHASE1.md              historical: parser/vector-math phase record
HANDOFF.md                    THIS FILE — engineering source of truth
src/
  __init__.py
  geometry.py                 vector math + state table (pure)
  units.py                    unit ↔ SI conversions (stdlib only)
  dxf_parser.py               ezdxf ingestion
  physics.py                  Darcy-Weisbach + Swamee-Jain engine
  controller.py               GUI-free orchestration
tests/
  __init__.py
  make_sample_dxf.py          known-geometry DXF generator
  test_parser.py              vector-math / parsing assertions
  test_physics.py             engine vs hand calculation
  test_controller.py          full headless app flow
```

---

*End of handoff. If something here is unclear or seems wrong, treat that as a bug in
this document and fix the document — it must stay the single source of truth.*
