"""ezdxf ingestion: turn a DXF file into a list of candidate pipelines.

See HANDOFF.md §7.2 (contracts), §11 (edge cases) and §5 (this module may
import ezdxf/pandas/geometry only — never physics, units, customtkinter, or
controller). Unit scaling to metres happens one layer up in controller.py;
this module only ever deals with raw drawing-unit coordinates and plain
floats (see Pipeline.scaled_copy below), so it never needs to import units.py.

LINE entity fallback (Feature 7): when a DXF contains no POLYLINE/LWPOLYLINE
entities, each LINE entity is treated as an independent 2-point straight
pipeline. When polylines are present the old behaviour is preserved (stray
LINEs are ignored and reported in warnings).
"""

from dataclasses import dataclass, field, replace

import ezdxf

from . import geometry

# Entity types we actively turn into pipelines.
POLYLINE_TYPES = ("POLYLINE", "LWPOLYLINE")


@dataclass
class Pipeline:
    """One candidate pipeline extracted from the DXF.

    `points` are raw (x, y, z) tuples in *drawing units* — not yet scaled to
    metres. `warnings` are entity-specific notes (e.g. "closed polyline",
    "arc bulges treated as straight chords").
    """

    name: str
    handle: str
    dxf_type: str
    layer: str
    points: list
    is_closed: bool = False
    warnings: list = field(default_factory=list)

    @property
    def segment_count(self):
        return max(len(self.points) - 1, 0)

    def scaled_copy(self, factor):
        """Return a new Pipeline with every coordinate multiplied by `factor`.

        `factor` is a plain float computed upstream (controller.py, via
        units.length_scale_factor) — this method does no unit lookups itself,
        which is what keeps dxf_parser.py out of units.py's import graph.
        """
        scaled_points = [(x * factor, y * factor, z * factor) for x, y, z in self.points]
        return replace(self, points=scaled_points)

    def state_table(self, k90=geometry.DEFAULT_K90):
        """Build the canonical state table from this pipeline's points.

        Call this AFTER scaled_copy() if the points are not already in
        metres — geometry.build_state_table() does no unit conversion.
        """
        return geometry.build_state_table(self.points, k90=k90)


@dataclass
class ParseResult:
    pipelines: list = field(default_factory=list)
    line_entity_count: int = 0
    skipped_types: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)

    @property
    def has_ignored_lines(self):
        return self.line_entity_count > 0

    @property
    def line_ignore_note(self):
        if not self.has_ignored_lines:
            return None
        plural = "y" if self.line_entity_count == 1 else "ies"
        noun = "entit" + plural
        return f"Note: {self.line_entity_count} disconnected line {noun} ignored."


def _track_skip(skipped_types, dxftype):
    skipped_types[dxftype] = skipped_types.get(dxftype, 0) + 1


def _build_polyline3d(entity, index):
    raw_points = [(v.x, v.y, v.z) for v in entity.points()]
    cleaned, removed = geometry.remove_consecutive_duplicates(raw_points)

    warnings = []
    if removed:
        plural = "" if removed == 1 else "s"
        warnings.append(f"Removed {removed} consecutive duplicate vertex{plural}.")

    is_closed = bool(entity.is_closed)
    if is_closed:
        warnings.append(
            "Closed polyline: treated as an open inlet→outlet path; "
            "the closing segment back to the start point is ignored."
        )

    return Pipeline(
        name=f"Pipeline {index} ({entity.dxf.layer})",
        handle=entity.dxf.handle,
        dxf_type="POLYLINE",
        layer=entity.dxf.layer,
        points=cleaned,
        is_closed=is_closed,
        warnings=warnings,
    )


def _build_lwpolyline(entity, index):
    elevation = float(entity.dxf.elevation)
    xyb = list(entity.get_points("xyb"))
    raw_points = [(float(x), float(y), elevation) for x, y, _b in xyb]
    cleaned, removed = geometry.remove_consecutive_duplicates(raw_points)

    warnings = [
        "LWPOLYLINE is a 2D entity: Z is constant (the entity's elevation), "
        "so static head from this pipeline may be 0."
    ]
    if removed:
        plural = "" if removed == 1 else "s"
        warnings.append(f"Removed {removed} consecutive duplicate vertex{plural}.")

    has_bulge = any(abs(float(b)) > 1e-9 for _x, _y, b in xyb)
    if has_bulge:
        warnings.append(
            "This LWPOLYLINE has arc bulges; they are treated as straight "
            "chords (no arc fitting in v1.0)."
        )

    is_closed = bool(entity.closed)
    if is_closed:
        warnings.append(
            "Closed polyline: treated as an open inlet→outlet path; "
            "the closing segment back to the start point is ignored."
        )

    return Pipeline(
        name=f"Pipeline {index} ({entity.dxf.layer})",
        handle=entity.dxf.handle,
        dxf_type="LWPOLYLINE",
        layer=entity.dxf.layer,
        points=cleaned,
        is_closed=is_closed,
        warnings=warnings,
    )


def _build_line_entity(entity, index):
    """Convert a single LINE entity into a 2-point Pipeline.

    Returns None if the two endpoints are coincident (zero-length line).
    """
    s = entity.dxf.start
    e = entity.dxf.end
    raw_points = [
        (float(s.x), float(s.y), float(s.z)),
        (float(e.x), float(e.y), float(e.z)),
    ]
    cleaned, _ = geometry.remove_consecutive_duplicates(raw_points)
    if len(cleaned) < 2:
        return None
    return Pipeline(
        name=f"Line {index} ({entity.dxf.layer})",
        handle=entity.dxf.handle,
        dxf_type="LINE",
        layer=entity.dxf.layer,
        points=cleaned,
        warnings=["Single LINE entity: straight pipe segment, no bends."],
    )


def parse_dxf(filepath):
    """Parse a DXF file into a ParseResult.

    Primary path: keeps only POLYLINE (3D) and LWPOLYLINE (2D+elevation)
    entities as candidate pipelines. Stray LINE entities are counted and
    ignored, never blocking (HANDOFF.md §4.5).

    Fallback path: when the file contains *no* polyline entities at all,
    each LINE entity is promoted to an independent 2-point pipeline so that
    simple straight-segment DXFs are usable without conversion. Multiple
    LINEs each get their own dropdown entry and independent TDH calculation.
    """
    doc = ezdxf.readfile(filepath)
    msp = doc.modelspace()

    result        = ParseResult()
    pipeline_index = 0
    line_entities  = []   # kept for the LINE fallback path

    for entity in msp:
        dxftype = entity.dxftype()

        if dxftype == "LINE":
            result.line_entity_count += 1
            line_entities.append(entity)
            continue

        if dxftype == "POLYLINE":
            if not getattr(entity, "is_3d_polyline", True):
                _track_skip(result.skipped_types, dxftype)
                continue
            pipeline_index += 1
            pipeline = _build_polyline3d(entity, pipeline_index)
        elif dxftype == "LWPOLYLINE":
            pipeline_index += 1
            pipeline = _build_lwpolyline(entity, pipeline_index)
        else:
            _track_skip(result.skipped_types, dxftype)
            continue

        if len(pipeline.points) < 2:
            result.warnings.append(
                f"Entity {pipeline.handle} ({pipeline.dxf_type}) has fewer than "
                "2 distinct vertices after de-duplication; skipped."
            )
            pipeline_index -= 1
            continue

        result.pipelines.append(pipeline)

    if not result.pipelines and line_entities:
        # No polylines found — promote each LINE to its own 2-point pipeline.
        for i, entity in enumerate(line_entities, 1):
            pl = _build_line_entity(entity, i)
            if pl is None:
                result.warnings.append(
                    f"LINE entity {entity.dxf.handle} has coincident endpoints; skipped."
                )
                continue
            result.pipelines.append(pl)
        # Lines are being used, not ignored — suppress the "ignored" note.
        result.line_entity_count = 0
    elif result.has_ignored_lines:
        result.warnings.append(result.line_ignore_note)

    return result
