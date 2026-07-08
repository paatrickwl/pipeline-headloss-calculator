# Phase 1 record (parser / vector-math)

`HANDOFF.md` §19's file manifest calls for this file as a historical record
of an earlier "Phase 1" (parser + vector-math) milestone, ahead of later
phases that added physics, the controller, and the UI.

In this build, the project was implemented from `HANDOFF.md` in a single
pass rather than across separate dated phases, so there is no genuine
phase-1-vs-phase-2 history to record. Keeping this file as a placeholder
(rather than inventing a fake history) so the file manifest still matches
reality and so a future phased effort has somewhere to write its own record.

What would have been "Phase 1" here, concretely:
- `src/units.py` — unit <-> SI conversions (stdlib only)
- `src/geometry.py` — vector math: segment lengths, deflection angles,
  K-factors, the canonical state table
- `src/dxf_parser.py` — ezdxf ingestion into `Pipeline` / `ParseResult`
- `tests/make_sample_dxf.py` + `tests/test_parser.py` — the fixtures and
  assertions covering all of the above (20 tests, all passing)

Everything above was validated, including the exact golden geometry from
`HANDOFF.md` §12 (three 90° bends, 35 m total length, +5 m rise) and the
edge cases in §11 (duplicate vertices, closed polylines, LWPOLYLINE
elevation, arc bulges, stray LINE entities).
