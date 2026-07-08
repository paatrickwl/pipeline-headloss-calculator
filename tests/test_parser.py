"""Vector-math (geometry.py) and DXF-parsing (dxf_parser.py) assertions.

Run: python -m tests.test_parser
"""

import math
import os
import tempfile
import unittest

import numpy as np

from src import dxf_parser, geometry
from tests import make_sample_dxf as msd


class GeometryVectorMathTests(unittest.TestCase):
    """Pure vector math — no DXF/file I/O involved."""

    def test_state_table_column_order_is_exact(self):
        self.assertEqual(
            geometry.STATE_TABLE_COLUMNS,
            [
                "Point_ID", "X", "Y", "Z", "Segment_Length",
                "Deflection_Angle", "K_Factor", "Minor_Loss",
            ],
        )

    def test_remove_consecutive_duplicates(self):
        points = [(0, 0, 0), (0, 0, 0), (5, 0, 0), (5, 0, 0), (5, 5, 0)]
        cleaned, removed = geometry.remove_consecutive_duplicates(points)
        self.assertEqual(cleaned, [(0, 0, 0), (5, 0, 0), (5, 5, 0)])
        self.assertEqual(removed, 2)

    def test_remove_consecutive_duplicates_empty(self):
        cleaned, removed = geometry.remove_consecutive_duplicates([])
        self.assertEqual(cleaned, [])
        self.assertEqual(removed, 0)

    def test_segment_lengths_first_row_is_zero(self):
        arr = np.array(msd.PIPELINE_A_POINTS)
        lengths = geometry.segment_lengths(arr)
        self.assertEqual(lengths[0], 0.0)
        self.assertAlmostEqual(float(lengths.sum()), msd.PIPELINE_A_LENGTH, places=9)

    def test_deflection_angles_endpoints_are_nan(self):
        arr = np.array(msd.PIPELINE_A_POINTS)
        angles = geometry.deflection_angles(arr)
        self.assertTrue(np.isnan(angles[0]))
        self.assertTrue(np.isnan(angles[-1]))

    def test_deflection_angles_right_angle_elbow_is_90(self):
        arr = np.array(msd.PIPELINE_A_POINTS)
        angles = geometry.deflection_angles(arr)
        interior = angles[1:-1]
        for theta in interior:
            self.assertAlmostEqual(float(theta), 90.0, places=9)

    def test_45_degree_bend_angle_and_k_factor(self):
        arr = np.array(msd.BEND_45_POINTS)
        angles = geometry.deflection_angles(arr)
        self.assertAlmostEqual(float(angles[1]), 45.0, places=6)
        k = geometry.k_factors(angles, k90=0.30)
        # K = K90 * sqrt(45/90) = 0.30 * 0.70710678... = 0.2121...
        self.assertAlmostEqual(float(k[1]), 0.30 * math.sqrt(0.5), places=6)
        self.assertAlmostEqual(float(k[1]), 0.2121, places=4)

    def test_micro_bend_is_filtered_to_zero(self):
        arr = np.array(msd.MICRO_BEND_POINTS)
        angles = geometry.deflection_angles(arr)
        self.assertAlmostEqual(float(angles[1]), msd.MICRO_BEND_DEGREES, places=2)
        self.assertLess(float(angles[1]), geometry.MICRO_BEND_DEG)
        k = geometry.k_factors(angles, k90=0.30)
        self.assertEqual(float(k[1]), 0.0)

    def test_straight_pipe_has_zero_angle_and_k(self):
        points = [(0, 0, 0), (10, 0, 0), (20, 0, 0)]
        arr = np.array(points, dtype=float)
        angles = geometry.deflection_angles(arr)
        self.assertAlmostEqual(float(angles[1]), 0.0, places=9)
        k = geometry.k_factors(angles)
        self.assertEqual(float(k[1]), 0.0)

    def test_build_state_table_requires_at_least_two_points(self):
        with self.assertRaises(ValueError):
            geometry.build_state_table([(0, 0, 0)])

    def test_build_state_table_minor_loss_is_nan_until_physics_runs(self):
        table = geometry.build_state_table(msd.PIPELINE_A_POINTS)
        self.assertTrue(table["Minor_Loss"].isna().all())


class DxfParserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp()
        cls.dxf_path = os.path.join(cls.tmpdir, "sample.dxf")
        msd.save_sample_dxf(cls.dxf_path)
        cls.result = dxf_parser.parse_dxf(cls.dxf_path)
        cls.by_layer = {p.layer: p for p in cls.result.pipelines}

    def test_all_fixture_pipelines_were_found(self):
        expected_layers = {
            "PIPELINE_A", "BEND_45", "MICRO_BEND", "LWPOLYLINE_FLAT",
            "DUPLICATE_VERTEX", "CLOSED_LOOP", "LWPOLYLINE_BULGE",
        }
        self.assertEqual(set(self.by_layer.keys()), expected_layers)

    def test_pipeline_a_geometry_matches_hand_derivation(self):
        pipe = self.by_layer["PIPELINE_A"]
        self.assertEqual(pipe.points, msd.PIPELINE_A_POINTS)
        table = pipe.state_table(k90=0.30)
        self.assertAlmostEqual(float(table["Segment_Length"].sum()), 35.0, places=9)
        self.assertEqual(int((table["K_Factor"] > 0).sum()), msd.PIPELINE_A_BEND_COUNT)
        self.assertAlmostEqual(float(table["K_Factor"].sum()), 0.90, places=9)
        static = float(table["Z"].iloc[-1] - table["Z"].iloc[0])
        self.assertAlmostEqual(static, msd.PIPELINE_A_RISE, places=9)

    def test_stray_line_is_ignored_with_a_note(self):
        self.assertEqual(self.result.line_entity_count, 1)
        self.assertTrue(self.result.has_ignored_lines)
        self.assertIn("1 disconnected line entity ignored", self.result.line_ignore_note)
        self.assertIn(self.result.line_ignore_note, self.result.warnings)

    def test_lwpolyline_elevation_is_constant_and_flagged(self):
        pipe = self.by_layer["LWPOLYLINE_FLAT"]
        zs = {p[2] for p in pipe.points}
        self.assertEqual(zs, {msd.LWPOLYLINE_ELEVATION})
        self.assertTrue(any("static head" in w for w in pipe.warnings))
        table = pipe.state_table()
        static = float(table["Z"].iloc[-1] - table["Z"].iloc[0])
        self.assertEqual(static, 0.0)

    def test_lwpolyline_bulge_is_flagged_and_chorded(self):
        pipe = self.by_layer["LWPOLYLINE_BULGE"]
        self.assertTrue(any("bulge" in w.lower() for w in pipe.warnings))
        # Chorded, i.e. straight-line points, not an arc-fitted curve:
        self.assertEqual(pipe.points, [(0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (2.0, 2.0, 0.0)])

    def test_duplicate_vertex_is_removed_and_flagged(self):
        pipe = self.by_layer["DUPLICATE_VERTEX"]
        self.assertEqual(len(pipe.points), 3)
        self.assertTrue(any("duplicate" in w.lower() for w in pipe.warnings))

    def test_closed_polyline_is_flagged_as_open_path(self):
        pipe = self.by_layer["CLOSED_LOOP"]
        self.assertTrue(pipe.is_closed)
        self.assertTrue(any("closed polyline" in w.lower() for w in pipe.warnings))
        # The closing segment back to the start point must NOT appear.
        self.assertEqual(pipe.points, msd.CLOSED_POLYLINE_POINTS)

    def test_csv_header_is_the_exact_8_column_schema(self):
        pipe = self.by_layer["PIPELINE_A"]
        table = pipe.state_table()
        self.assertEqual(list(table.columns), geometry.STATE_TABLE_COLUMNS)

    def test_scaled_copy_does_not_mutate_the_original(self):
        pipe = self.by_layer["PIPELINE_A"]
        original_points = list(pipe.points)
        scaled = pipe.scaled_copy(0.3048)
        self.assertEqual(pipe.points, original_points)
        self.assertAlmostEqual(scaled.points[1][2], original_points[1][2] * 0.3048, places=9)


if __name__ == "__main__":
    unittest.main()
