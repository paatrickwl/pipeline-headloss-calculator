"""Unit <-> SI conversions. The ONLY place conversion factors live.

See HANDOFF.md §8. Stdlib only — this module must stay importable from
every layer (including geometry.py, which is the lowest layer of all)
without dragging in numpy/pandas/ezdxf/customtkinter.

Trap (see HANDOFF.md §8): if you add a unit, add it ONLY here. Never
hardcode a conversion factor in physics.py, dxf_parser.py, or app.py.
Everything downstream of this module operates in SI.
"""

# ---------------------------------------------------------------------------
# Conversion factors (named, not magic numbers)
# ---------------------------------------------------------------------------

LPS_TO_M3S = 1e-3                  # litres/second        -> m3/s
M3HR_TO_M3S = 1.0 / 3600.0         # cubic metres/hour     -> m3/s
GPM_TO_M3S = 6.309019640e-5        # US gallons/minute     -> m3/s

MM_TO_M = 1e-3                     # millimetres           -> m
IN_TO_M = 0.0254                   # inches                -> m

FT_TO_M = 0.3048                   # feet                  -> m
M_TO_FT = 3.280839895              # metres                -> feet

# ---------------------------------------------------------------------------
# Allowed unit vocabularies (the UI dropdowns must only ever offer these)
# ---------------------------------------------------------------------------

FLOW_UNITS = ("L/s", "m3/hr", "GPM")
DIAMETER_UNITS = ("mm", "in")
DXF_LENGTH_UNITS = ("m", "ft")
HEAD_UNITS = ("m", "ft")

# System presets (HANDOFF.md §8): picking a system fills these defaults.
# The user may still override any individual dropdown afterwards.
SYSTEM_PRESETS = {
    "metric": {"flow": "L/s", "diameter": "mm", "dxf": "m", "head": "m"},
    "imperial": {"flow": "GPM", "diameter": "in", "dxf": "ft", "head": "ft"},
}


def _unknown(kind, unit, allowed):
    return ValueError(f"Unknown {kind} unit '{unit}'. Expected one of {allowed}.")


def flow_to_si(value, unit):
    """Convert a flow rate to m3/s."""
    if unit == "L/s":
        return value * LPS_TO_M3S
    if unit == "m3/hr":
        return value * M3HR_TO_M3S
    if unit == "GPM":
        return value * GPM_TO_M3S
    raise _unknown("flow", unit, FLOW_UNITS)


def diameter_to_si(value, unit):
    """Convert a pipe diameter to metres."""
    if unit == "mm":
        return value * MM_TO_M
    if unit == "in":
        return value * IN_TO_M
    raise _unknown("diameter", unit, DIAMETER_UNITS)


def roughness_to_si(value_mm):
    """Convert absolute roughness (always entered in mm) to metres.

    There is deliberately no other roughness unit and no Hazen-Williams
    'C' path — see HANDOFF.md §4.1 and §4.3.
    """
    return value_mm * MM_TO_M


def length_to_si(value, unit):
    """Convert a DXF drawing length/coordinate to metres."""
    if unit == "m":
        return value * 1.0
    if unit == "ft":
        return value * FT_TO_M
    raise _unknown("DXF length", unit, DXF_LENGTH_UNITS)


def length_si_to(value_m, unit):
    """Convert a metres-based length back to the requested DXF unit."""
    if unit == "m":
        return value_m * 1.0
    if unit == "ft":
        return value_m * M_TO_FT
    raise _unknown("DXF length", unit, DXF_LENGTH_UNITS)


def head_si_to(value_m, unit):
    """Convert a head value (computed internally in metres) for display."""
    if unit == "m":
        return value_m * 1.0
    if unit == "ft":
        return value_m * M_TO_FT
    raise _unknown("head", unit, HEAD_UNITS)


def length_scale_factor(unit):
    """Scalar multiplier that turns a raw DXF coordinate into metres.

    Exists so controller.py can compute a single float and hand it down to
    dxf_parser.Pipeline.scaled_copy(factor) without dxf_parser ever having
    to import this module (see the §5 dependency table: dxf_parser must
    NOT import units).
    """
    return length_to_si(1.0, unit)
