"""Full headless app-flow test: load -> select -> calculate -> export.

No display is required to run this — that is the entire point of keeping
controller.py free of tkinter (HANDOFF.md §5). This module also asserts
that importing the controller never drags tkinter/customtkinter into
sys.modules, which is the architectural guarantee the layering rule exists
to protect.

Run: python -m tests.test_controller
"""

import csv
import os
import sys
import tempfile
import unittest

from tests import make_sample_dxf as msd


class ControllerStaysGuiFreeTests(unittest.TestCase):
    def test_importing_controller_does_not_import_tkinter(self):
        for name in ("tkinter", "customtkinter"):
            sys.modules.pop(name, None)
        import importlib

        import src.controller as controller_module

        importlib.reload(controller_module)
        self.assertNotIn("tkinter", sys.modules)
        self.assertNotIn("customtkinter", sys.modules)


class ControllerFlowTests(unittest.TestCase):
    def setUp(self):
        from src.controller import Controller

        self.tmpdir = tempfile.mkdtemp()
        self.dxf_path = os.path.join(self.tmpdir, "sample.dxf")
        msd.save_sample_dxf(self.dxf_path)
        self.controller = Controller()

    def _select_layer(self, layer_name):
        self.controller.load_dxf(self.dxf_path)
        names = self.controller.list_pipelines()
        index = next(
            i for i, name in names
            if self.controller.parse_result.pipelines[i].layer == layer_name
        )
        self.controller.select_pipeline(index)
        return index

    def test_load_lists_all_fixture_pipelines(self):
        self.controller.load_dxf(self.dxf_path)
        names = [name for _, name in self.controller.list_pipelines()]
        self.assertEqual(len(names), 7)

    def test_load_reports_stray_line_note(self):
        self.controller.load_dxf(self.dxf_path)
        notes = self.controller.status_notes()
        self.assertTrue(any("disconnected line" in n for n in notes))

    def test_select_pipeline_before_load_raises(self):
        with self.assertRaises(ValueError):
            self.controller.select_pipeline(0)

    def test_calculate_without_selection_raises(self):
        self.controller.load_dxf(self.dxf_path)
        with self.assertRaises(ValueError):
            self.controller.calculate(
                flow=50, flow_unit="L/s", diameter=300, diameter_unit="mm",
                roughness_mm=0.007, dxf_unit="m",
            )

    def test_calculate_with_non_numeric_input_raises_clear_error(self):
        self._select_layer("PIPELINE_A")
        with self.assertRaises(ValueError):
            self.controller.calculate(
                flow="not-a-number", flow_unit="L/s", diameter=300,
                diameter_unit="mm", roughness_mm=0.007, dxf_unit="m",
            )

    def test_metric_golden_calculation_matches_handoff_table(self):
        self._select_layer("PIPELINE_A")
        display = self.controller.calculate(
            flow=50, flow_unit="L/s", diameter=300, diameter_unit="mm",
            roughness_mm=0.007, dxf_unit="m", k90=0.30, head_unit="m",
        )
        self.assertAlmostEqual(display["tdh"], 5.0693482, places=6)

    def test_imperial_units_produce_the_same_physical_answer(self):
        """Metric vs. imperial entry of the *same* physical scenario must
        agree on TDH to within rounding — this is the cross-unit-consistency
        check the unit tests alone can't give us."""
        self._select_layer("PIPELINE_A")
        metric = self.controller.calculate(
            flow=50, flow_unit="L/s", diameter=300, diameter_unit="mm",
            roughness_mm=0.007, dxf_unit="m", k90=0.30, head_unit="m",
        )

        self._select_layer("PIPELINE_A")
        gpm = 50.0 / 6.309019640e-2  # 50 L/s -> GPM (6.309019640e-5 m3/s per GPM)
        imperial = self.controller.calculate(
            flow=gpm, flow_unit="GPM", diameter=300 / 25.4, diameter_unit="in",
            roughness_mm=0.007, dxf_unit="m", k90=0.30, head_unit="m",
        )
        self.assertAlmostEqual(metric["tdh"], imperial["tdh"], places=3)

    def test_dxf_unit_selector_scales_geometry(self):
        """The same drawing read as feet instead of metres must scale TDH —
        this is the dxf_unit -> length_scale_factor path in calculate()."""
        self._select_layer("PIPELINE_A")
        as_metres = self.controller.calculate(
            flow=50, flow_unit="L/s", diameter=300, diameter_unit="mm",
            roughness_mm=0.007, dxf_unit="m", k90=0.30, head_unit="m",
        )
        self._select_layer("PIPELINE_A")
        as_feet = self.controller.calculate(
            flow=50, flow_unit="L/s", diameter=300, diameter_unit="mm",
            roughness_mm=0.007, dxf_unit="ft", k90=0.30, head_unit="m",
        )
        # Treating the same raw numbers as feet instead of metres scales
        # every length by 0.3048, so static head (and thus TDH) must differ.
        self.assertNotAlmostEqual(as_metres["static_head"], as_feet["static_head"], places=3)
        self.assertAlmostEqual(as_feet["static_head"], as_metres["static_head"] * 0.3048, places=6)

    def test_format_results_contains_tdh_line(self):
        self._select_layer("PIPELINE_A")
        display = self.controller.calculate(
            flow=50, flow_unit="L/s", diameter=300, diameter_unit="mm",
            roughness_mm=0.007, dxf_unit="m", k90=0.30, head_unit="m",
        )
        text = self.controller.format_results(display)
        self.assertIn("TDH", text)

    def test_export_csv_before_calculate_raises(self):
        self._select_layer("PIPELINE_A")
        with self.assertRaises(ValueError):
            self.controller.export_csv(os.path.join(self.tmpdir, "out.csv"))

    def test_export_csv_writes_the_exact_8_column_header(self):
        self._select_layer("PIPELINE_A")
        self.controller.calculate(
            flow=50, flow_unit="L/s", diameter=300, diameter_unit="mm",
            roughness_mm=0.007, dxf_unit="m", k90=0.30, head_unit="m",
        )
        out_path = os.path.join(self.tmpdir, "out.csv")
        self.controller.export_csv(out_path)

        with open(out_path, newline="") as fh:
            header = next(csv.reader(fh))
        self.assertEqual(
            header,
            ["Point_ID", "X", "Y", "Z", "Segment_Length",
             "Deflection_Angle", "K_Factor", "Minor_Loss"],
        )

    def test_switching_pipeline_clears_previous_calculation(self):
        self._select_layer("PIPELINE_A")
        self.controller.calculate(
            flow=50, flow_unit="L/s", diameter=300, diameter_unit="mm",
            roughness_mm=0.007, dxf_unit="m", k90=0.30, head_unit="m",
        )
        self.assertIsNotNone(self.controller.last_result)
        self._select_layer("BEND_45")
        self.assertIsNone(self.controller.last_result)


if __name__ == "__main__":
    unittest.main()
