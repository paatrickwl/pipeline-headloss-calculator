"""Pure vector math: segment lengths, deflection angles, minor-loss
K-factors, and the canonical per-vertex state table.

See HANDOFF.md §3 (deflection angle definition — read the trap there before
touching this file) and §7.1 (state table schema). This module is the lowest
layer in the app: it may import numpy/pandas/math only (HANDOFF.md §5). It
must never import ezdxf, customtkinter, physics, or controller.
"""

import math

import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# Constants (HANDOFF.md §9)
# ---------------------------------------------------------------------------

MICRO_BEND_DEG = 3.0          # below this, treat as straight pipe (CAD jitter)
REFERENCE_BEND_DEG = 90.0     # K90 is defined at this deflection angle
DEFAULT_K90 = 0.30            # gradual/terrain bend, not a sharp threaded elbow
DUPLICATE_TOLERANCE_M = 1e-9  # vertices closer than this are "the same point"

STATE_TABLE_COLUMNS = [
    "Point_ID",
    "X",
    "Y",
    "Z",
    "Segment_Length",
    "Deflection_Angle",
    "K_Factor",
    "Minor_Loss",
]


def remove_consecutive_duplicates(points, tolerance=DUPLICATE_TOLERANCE_M):
    """Drop consecutive vertices that are (numerically) the same point.

    Duplicate consecutive vertices would otherwise create a zero-length
    segment and an undefined deflection angle (HANDOFF.md §11). Returns
    (cleaned_points, removed_count).
    """
    if not points:
        return [], 0
    cleaned = [points[0]]
    removed = 0
    for p in points[1:]:
        last = cleaned[-1]
        if math.dist(p, last) <= tolerance:
            removed += 1
            continue
        cleaned.append(p)
    return cleaned, removed


def segment_lengths(points_array):
    """3D distance from the previous vertex to this one. Row 0 is 0.0."""
    n = len(points_array)
    lengths = np.zeros(n)
    for i in range(1, n):
        lengths[i] = float(np.linalg.norm(points_array[i] - points_array[i - 1]))
    return lengths


def deflection_angles(points_array):
    """Turn angle theta at every interior vertex; NaN at both endpoints.

    theta = angle(d_in, d_out) where
        d_in  = P[i]   - P[i-1]   (flow INTO the vertex)
        d_out = P[i+1] - P[i]     (flow OUT OF the vertex)
    via the dot product, clamped to [-1, 1] before acos to absorb floating
    point noise. This is deliberately theta = alpha, NOT 180 - alpha — see
    HANDOFF.md §3, the PRD got this backwards.
    """
    n = len(points_array)
    angles = np.full(n, np.nan)
    for i in range(1, n - 1):
        d_in = points_array[i] - points_array[i - 1]
        d_out = points_array[i + 1] - points_array[i]
        norm_in = float(np.linalg.norm(d_in))
        norm_out = float(np.linalg.norm(d_out))
        if norm_in == 0.0 or norm_out == 0.0:
            # Should not happen once duplicates are removed, but stay safe
            # rather than raising mid-parse over a degenerate segment.
            angles[i] = np.nan
            continue
        cos_theta = float(np.dot(d_in, d_out)) / (norm_in * norm_out)
        cos_theta = max(-1.0, min(1.0, cos_theta))
        angles[i] = math.degrees(math.acos(cos_theta))
    return angles


def k_factors(angles, k90=DEFAULT_K90):
    """K_theta = K90 * sqrt(theta / 90), with the micro-bend filter applied.

    NaN (endpoints) and theta < MICRO_BEND_DEG both resolve to K = 0.0, so a
    straight run and "no defined angle" both contribute nothing to minor
    loss — exactly the §3/§9 rule.
    """
    k = np.zeros(len(angles))
    for i, theta in enumerate(angles):
        if np.isnan(theta) or theta < MICRO_BEND_DEG:
            k[i] = 0.0
        else:
            k[i] = k90 * math.sqrt(theta / REFERENCE_BEND_DEG)
    return k


def build_state_table(points, k90=DEFAULT_K90):
    """Build the canonical 8-column state table for one pipeline.

    `points` must already be deduplicated and already scaled to metres —
    this function does no unit conversion (HANDOFF.md §5: geometry.py may
    not import units.py). `Minor_Loss` is intentionally left NaN: it needs
    velocity, which only exists once physics.run_calculation() runs
    (HANDOFF.md §7.1 trap — do not "fix" this here).
    """
    if len(points) < 2:
        raise ValueError(
            "A pipeline needs at least 2 distinct vertices to compute geometry; "
            f"got {len(points)}."
        )
    arr = np.asarray(points, dtype=float)
    lengths = segment_lengths(arr)
    angles = deflection_angles(arr)
    k = k_factors(angles, k90=k90)

    df = pd.DataFrame(
        {
            "Point_ID": np.arange(len(arr)),
            "X": arr[:, 0],
            "Y": arr[:, 1],
            "Z": arr[:, 2],
            "Segment_Length": lengths,
            "Deflection_Angle": angles,
            "K_Factor": k,
            "Minor_Loss": np.full(len(arr), np.nan),
        }
    )
    return df[STATE_TABLE_COLUMNS]
