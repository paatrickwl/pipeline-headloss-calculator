"""Known-geometry DXF generator used by the test suite.

Every fixture's coordinates are derived by hand so the expected
Segment_Length / Deflection_Angle / K_Factor / static head values can be
asserted without re-deriving them from the file — see HANDOFF.md §12 for
the golden numbers this is built to reproduce.

Run directly to write a sample file for manual inspection:
    python -m tests.make_sample_dxf /tmp/sample.dxf
"""

import math
import sys

import ezdxf

# ---------------------------------------------------------------------------
# Pipeline A — the §12 golden case: three clean 90 deg bends, L = 35 m,
# +5 m rise. K90 = 0.30 default gives Sum(K) = 0.90 (three bends @ 0.30).
#
#   P0 -> P1 : vertical riser,        length 5
#   P1 -> P2 : horizontal, +x,        length 8   (90 deg turn at P1)
#   P2 -> P3 : horizontal, +y,        length 8   (90 deg turn at P2)
#   P3 -> P4 : horizontal, +x,        length 14  (90 deg turn at P3)
#   total length = 5 + 8 + 8 + 14 = 35 ; Z4 - Z0 = +5
# ---------------------------------------------------------------------------
PIPELINE_A_POINTS = [
    (0.0, 0.0, 0.0),
    (0.0, 0.0, 5.0),
    (8.0, 0.0, 5.0),
    (8.0, 8.0, 5.0),
    (22.0, 8.0, 5.0),
]
PIPELINE_A_LENGTH = 35.0
PIPELINE_A_RISE = 5.0
PIPELINE_A_BEND_COUNT = 3

# ---------------------------------------------------------------------------
# A single clean 45 deg bend: K = K90 * sqrt(45/90) = 0.30 * 0.70710678 = 0.2121
# ---------------------------------------------------------------------------
_BEND45_LEG = 10.0
BEND_45_POINTS = [
    (0.0, 0.0, 0.0),
    (_BEND45_LEG, 0.0, 0.0),
    (
        _BEND45_LEG + _BEND45_LEG * math.cos(math.radians(45)),
        _BEND45_LEG * math.sin(math.radians(45)),
        0.0,
    ),
]
BEND_45_DEGREES = 45.0

# ---------------------------------------------------------------------------
# A 1.40 deg micro-bend: below the 3 deg filter -> K must be 0.
# ---------------------------------------------------------------------------
_MICRO_LEG = 10.0
_MICRO_DEG = 1.40
MICRO_BEND_POINTS = [
    (0.0, 0.0, 0.0),
    (_MICRO_LEG, 0.0, 0.0),
    (
        _MICRO_LEG + _MICRO_LEG * math.cos(math.radians(_MICRO_DEG)),
        _MICRO_LEG * math.sin(math.radians(_MICRO_DEG)),
        0.0,
    ),
]
MICRO_BEND_DEGREES = _MICRO_DEG

# ---------------------------------------------------------------------------
# LWPOLYLINE at constant elevation 12 -> static head must be 0.
# ---------------------------------------------------------------------------
LWPOLYLINE_ELEVATION = 12.0
LWPOLYLINE_XY_POINTS = [(0.0, 0.0), (2.0, 0.0), (2.0, 2.0)]

# ---------------------------------------------------------------------------
# Bonus fixtures (HANDOFF.md §11 "handled today")
# ---------------------------------------------------------------------------
DUPLICATE_VERTEX_POINTS = [
    (0.0, 0.0, 0.0),
    (0.0, 0.0, 0.0),   # exact consecutive duplicate -> must be removed
    (5.0, 0.0, 0.0),
    (5.0, 5.0, 0.0),
]

CLOSED_POLYLINE_POINTS = [
    (0.0, 0.0, 0.0),
    (5.0, 0.0, 0.0),
    (5.0, 5.0, 0.0),
]

LWPOLYLINE_BULGE_POINTS_XYB = [
    (0.0, 0.0, 0.3),   # non-zero bulge -> arc, must be flagged + chorded
    (2.0, 0.0, 0.0),
    (2.0, 2.0, 0.0),
]


def build_sample_doc():
    """Build one ezdxf Drawing containing every fixture, each on its own layer."""
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()

    msp.add_polyline3d(PIPELINE_A_POINTS, dxfattribs={"layer": "PIPELINE_A"})
    msp.add_polyline3d(BEND_45_POINTS, dxfattribs={"layer": "BEND_45"})
    msp.add_polyline3d(MICRO_BEND_POINTS, dxfattribs={"layer": "MICRO_BEND"})
    msp.add_lwpolyline(
        LWPOLYLINE_XY_POINTS,
        dxfattribs={"layer": "LWPOLYLINE_FLAT", "elevation": LWPOLYLINE_ELEVATION},
    )
    msp.add_polyline3d(DUPLICATE_VERTEX_POINTS, dxfattribs={"layer": "DUPLICATE_VERTEX"})
    msp.add_polyline3d(
        CLOSED_POLYLINE_POINTS, close=True, dxfattribs={"layer": "CLOSED_LOOP"}
    )
    msp.add_lwpolyline(
        LWPOLYLINE_BULGE_POINTS_XYB,
        format="xyb",
        dxfattribs={"layer": "LWPOLYLINE_BULGE", "elevation": 0.0},
    )
    msp.add_line((0.0, 0.0, 0.0), (5.0, 5.0, 0.0), dxfattribs={"layer": "STRAY_LINES"})

    return doc


def save_sample_dxf(path):
    doc = build_sample_doc()
    doc.saveas(path)
    return path


if __name__ == "__main__":
    out_path = sys.argv[1] if len(sys.argv) > 1 else "sample.dxf"
    save_sample_dxf(out_path)
    print(f"Wrote {out_path}")
