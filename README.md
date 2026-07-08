# DXF Pipeline Head Loss Calculator

An offline, deterministic desktop tool for mining dewatering engineers: load a
surveyed pipeline from a 3D DXF file, pick the line you care about, enter a
few hydraulic inputs, and get the Total Dynamic Head (TDH) your pump needs to
overcome.

## What it does

1. **Load a DXF.** The app reads every `POLYLINE` / `LWPOLYLINE` in the file
   and lists them as candidate pipelines. Stray `LINE` entities (construction
   lines, text leaders — common in real survey files) are noted and ignored;
   they never block you.
2. **Pick a pipeline** from the list.
3. **Enter your inputs:** flow rate (Q), pipe diameter (D), absolute
   roughness (ε, always in mm), the DXF's drawing units (m or ft), and
   optionally override the bend coefficient (K90 — advanced field).
4. **Calculate.** The app reports:
   - **Major loss** — friction along the pipe (Darcy-Weisbach + Swamee-Jain)
   - **Minor loss** — losses from terrain bends in the surveyed line
   - **Static head** — elevation gain from inlet to outlet
   - **Total Dynamic Head (TDH)** — the number you design the pump against
   - Supporting numbers: velocity, Reynolds number, friction factor, flow regime
5. **Export** the full per-segment table to CSV if you want it.

## What it deliberately is NOT

No AI, no LLM, no network calls, no telemetry, no database. It is pure,
deterministic math on the inputs you give it — same inputs always produce
the same outputs. The packaged `.exe` runs fully air-gapped. See `HANDOFF.md`
§2 for the full runtime model and why those boundaries exist.

It also does not handle valves, fittings, pump curves, branched/networked
piping, or transient effects — see `HANDOFF.md` §6 for the full scope line.

## Running it

```bash
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

## Running the tests

```bash
python -m tests.test_parser
python -m tests.test_physics
python -m tests.test_controller
```

All three should pass before you trust a change. `test_physics.py` checks
the engine against a hand-verified golden case to six decimals; see
`HANDOFF.md` §12.

## Building a Windows .exe

See `BUILD_WINDOWS.txt`.

## Where to go next

If you're picking this project up to extend or maintain it, **read
`HANDOFF.md` in full before changing anything** — it is the engineering
source of truth: locked physics, architecture/layering rules, the units
table, golden regression numbers, and the rationale behind every
non-obvious decision (e.g. why Darcy-Weisbach and not Hazen-Williams; why
the deflection angle is `θ = α` and not `180° − α`).
