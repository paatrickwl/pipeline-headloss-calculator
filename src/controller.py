"""GUI-free orchestration: load -> list -> select -> calculate -> format -> export.

See HANDOFF.md §5: this module may import dxf_parser, physics, geometry, and
units — and must NEVER import tkinter/customtkinter. That single rule is what
lets the entire app flow be exercised headlessly in tests/test_controller.py.
If you ever feel the urge to import tkinter here, the fix belongs in app.py.
"""

from . import dxf_parser, geometry, physics, units


class Controller:
    """Holds the app's only mutable state: the parsed file and the last calc."""

    def __init__(self):
        self.filepath = None
        self.parse_result = None
        self.selected_index = None
        self.last_result = None
        self.last_head_unit = "m"

    # -- load --------------------------------------------------------------

    def load_dxf(self, filepath):
        """Parse a DXF file and reset any previous selection/calculation."""
        self.parse_result = dxf_parser.parse_dxf(filepath)
        self.filepath = filepath
        self.selected_index = None
        self.last_result = None
        return self.parse_result

    # -- list / select -------------------------------------------------------

    def list_pipelines(self):
        """[(index, display_name), ...] for populating a selection widget."""
        if self.parse_result is None:
            return []
        return [(i, p.name) for i, p in enumerate(self.parse_result.pipelines)]

    def select_pipeline(self, index):
        if self.parse_result is None:
            raise ValueError("Load a DXF file before selecting a pipeline.")
        pipelines = self.parse_result.pipelines
        if not pipelines:
            raise ValueError("This DXF has no usable polylines.")
        if index is None or not (0 <= index < len(pipelines)):
            raise ValueError("Choose a pipeline from the list first.")
        self.selected_index = index
        self.last_result = None
        return pipelines[index]

    @property
    def selected_pipeline(self):
        if self.parse_result is None or self.selected_index is None:
            return None
        return self.parse_result.pipelines[self.selected_index]

    def status_notes(self):
        """Global, file-level notes (stray LINEs ignored, skipped entities, ...)."""
        if self.parse_result is None:
            return []
        return list(self.parse_result.warnings)

    def selected_pipeline_warnings(self):
        """Per-entity notes for whatever pipeline is currently selected."""
        pipeline = self.selected_pipeline
        return list(pipeline.warnings) if pipeline else []

    # -- calculate -----------------------------------------------------------

    def calculate(self, flow, flow_unit, diameter, diameter_unit, roughness_mm,
                  dxf_unit, k90=geometry.DEFAULT_K90, head_unit="m"):
        """Run one full calculation for the currently selected pipeline.

        All numeric inputs are accepted as raw (possibly string) values from
        the UI; this is the one place they get validated and converted to SI,
        so a bad entry always produces the same clear ValueError regardless
        of which widget it came from.
        """
        pipeline = self.selected_pipeline
        if pipeline is None:
            raise ValueError("Select a pipeline before calculating.")

        try:
            flow_value = float(flow)
            diameter_value = float(diameter)
            roughness_value = float(roughness_mm)
            k90_value = float(k90)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "Flow, Diameter, Roughness, and K90 must all be numbers."
            ) from exc

        flow_si = units.flow_to_si(flow_value, flow_unit)
        diameter_si = units.diameter_to_si(diameter_value, diameter_unit)
        roughness_si = units.roughness_to_si(roughness_value)
        length_factor = units.length_scale_factor(dxf_unit)

        scaled_pipeline = pipeline.scaled_copy(length_factor)
        state_table = scaled_pipeline.state_table(k90=k90_value)

        result = physics.run_calculation(
            state_table, flow_si, diameter_si, roughness_si, k90=k90_value
        )
        self.last_result = result
        self.last_head_unit = head_unit
        return result.in_units(head_unit)

    # -- format ----------------------------------------------------------------

    def format_results(self, display):
        """Human-readable multi-line summary of a calculate() display dict."""
        unit = display["head_unit"]
        lines = [
            f"Regime: {display['regime']}  (Re = {display['reynolds']:,.2f})",
            f"Velocity: {display['velocity']:.4f} m/s",
            f"Friction factor (f): {display['friction_factor']:.6f}",
            "",
            f"Major loss:   {display['major_loss']:.4f} {unit}",
            f"Minor loss:   {display['minor_loss']:.4f} {unit}"
            f"   (ΣK = {display['sum_k']:.4f} over {display['bend_count']} bend(s))",
            f"Static head:  {display['static_head']:+.4f} {unit}",
            "-" * 36,
            f"TDH:          {display['tdh']:.4f} {unit}",
        ]
        return "\n".join(lines)

    # -- export -------------------------------------------------------------

    def export_csv(self, filepath):
        """Write the last calculation's per-segment state table to CSV.

        Column order/header is exactly geometry.STATE_TABLE_COLUMNS
        (HANDOFF.md §7.1 / §12 "CSV header = the exact 8-column schema").
        """
        if self.last_result is None:
            raise ValueError("Run a calculation before exporting a CSV.")
        self.last_result.state_table.to_csv(filepath, index=False)
        return filepath
