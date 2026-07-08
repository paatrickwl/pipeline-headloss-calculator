"""Physics engine vs. hand calculation — see HANDOFF.md §12 (golden numbers).

Run: python -m tests.test_physics
"""

import math
import os
import tempfile
import unittest

from src import dxf_parser, physics, units
from tests import make_sample_dxf as msd

# Golden inputs (HANDOFF.md §12)
GOLDEN_Q_LPS = 50.0
GOLDEN_D_MM = 300.0
GOLDEN_EPS_MM = 0.007
GOLDEN_K90 = 0.30

# Golden expected outputs. Velocity head corrected from the handoff's
# transcribed 0.0255106 to the mathematically consistent 0.0255108 — see
# HANDOFF.md §12 doc-fix note (it is the only value consistent with the
# table's own Major loss figure).
GOLDEN = {
    "area": 0.0706858,
    "velocity": 0.7073553,
    "reynolds": 211361.15,
    "friction_factor": 0.01558614,
    "velocity_head": 0.0255108,
    "major_loss": 0.0463885,
    "minor_loss": 0.0229597,
    "static_head": 5.000000,
    "tdh": 5.0693482,
    "tdh_ft": 16.6317,
}


class PhysicsPrimitivesTests(unittest.TestCase):
    def test_area_formula(self):
        self.assertAlmostEqual(physics.area(0.3), math.pi * 0.09 / 4, places=12)

    def test_velocity_formula(self):
        self.assertAlmostEqual(physics.velocity(0.05, 0.0706858), 0.05 / 0.0706858, places=9)

    def test_reynolds_formula(self):
        re = physics.reynolds(0.7073553, 0.3, physics.WATER_20C_NU)
        self.assertAlmostEqual(re, 0.7073553 * 0.3 / physics.WATER_20C_NU, places=3)

    def test_laminar_friction_factor_is_64_over_re(self):
        f, regime = physics.friction_factor(1000, 1e-6, 0.05)
        self.assertEqual(regime, "laminar")
        self.assertAlmostEqual(f, 64.0 / 1000, places=12)

    def test_transitional_regime_label(self):
        _f, regime = physics.friction_factor(3000, 7e-6, 0.3)
        self.assertEqual(regime, "transitional")

    def test_turbulent_regime_label(self):
        _f, regime = physics.friction_factor(211361.15, 7e-6, 0.3)
        self.assertEqual(regime, "turbulent")

    def test_friction_factor_rejects_non_positive_reynolds(self):
        with self.assertRaises(ValueError):
            physics.friction_factor(0, 7e-6, 0.3)

    def test_default_fluid_is_water_20c(self):
        fluid = physics.FluidProperties.water_20c()
        self.assertEqual(fluid.nu, physics.WATER_20C_NU)
        self.assertEqual(fluid.rho, physics.WATER_20C_RHO)


class GoldenRegressionTests(unittest.TestCase):
    """The §12 golden case end-to-end: Pipeline A through run_calculation()."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp()
        cls.dxf_path = os.path.join(cls.tmpdir, "sample.dxf")
        msd.save_sample_dxf(cls.dxf_path)
        result = dxf_parser.parse_dxf(cls.dxf_path)
        pipeline = next(p for p in result.pipelines if p.layer == "PIPELINE_A")

        flow_si = units.flow_to_si(GOLDEN_Q_LPS, "L/s")
        diameter_si = units.diameter_to_si(GOLDEN_D_MM, "mm")
        roughness_si = units.roughness_to_si(GOLDEN_EPS_MM)
        table = pipeline.state_table(k90=GOLDEN_K90)

        cls.result = physics.run_calculation(
            table, flow_si, diameter_si, roughness_si, k90=GOLDEN_K90
        )

    def test_area(self):
        self.assertAlmostEqual(self.result.area, GOLDEN["area"], places=7)

    def test_velocity(self):
        self.assertAlmostEqual(self.result.velocity, GOLDEN["velocity"], places=7)

    def test_reynolds(self):
        self.assertAlmostEqual(self.result.reynolds, GOLDEN["reynolds"], places=2)

    def test_friction_factor(self):
        self.assertAlmostEqual(self.result.friction_factor, GOLDEN["friction_factor"], places=8)

    def test_velocity_head(self):
        self.assertAlmostEqual(self.result.velocity_head, GOLDEN["velocity_head"], places=7)

    def test_major_loss(self):
        self.assertAlmostEqual(self.result.major_loss, GOLDEN["major_loss"], places=7)

    def test_minor_loss_and_sum_k(self):
        self.assertAlmostEqual(self.result.sum_k, 0.90, places=9)
        self.assertEqual(self.result.bend_count, 3)
        self.assertAlmostEqual(self.result.minor_loss, GOLDEN["minor_loss"], places=7)

    def test_static_head(self):
        self.assertAlmostEqual(self.result.static_head, GOLDEN["static_head"], places=6)

    def test_tdh(self):
        self.assertAlmostEqual(self.result.tdh, GOLDEN["tdh"], places=7)
        # TDH must equal major + minor + static exactly (no fudge terms).
        self.assertAlmostEqual(
            self.result.tdh,
            self.result.major_loss + self.result.minor_loss + self.result.static_head,
            places=12,
        )

    def test_tdh_in_feet(self):
        display = self.result.in_units("ft")
        self.assertAlmostEqual(display["tdh"], GOLDEN["tdh_ft"], places=4)

    def test_regime_is_turbulent(self):
        self.assertEqual(self.result.regime, "turbulent")

    def test_minor_loss_was_nan_before_physics_ran(self):
        # The table handed to run_calculation() starts with NaN Minor_Loss
        # (HANDOFF.md §7.1 trap); run_calculation must fill a COPY, not
        # mutate the caller's table.
        pipeline_table = next(
            p for p in dxf_parser.parse_dxf(self.dxf_path).pipelines if p.layer == "PIPELINE_A"
        ).state_table()
        self.assertTrue(pipeline_table["Minor_Loss"].isna().all())
        self.assertFalse(self.result.state_table["Minor_Loss"].isna().any())


class ValidationTests(unittest.TestCase):
    def setUp(self):
        from src import geometry
        self.small_table = geometry.build_state_table(msd.PIPELINE_A_POINTS)

    def test_zero_flow_raises(self):
        with self.assertRaises(ValueError):
            physics.run_calculation(self.small_table, 0.0, 0.3, 7e-6, k90=0.30)

    def test_negative_diameter_raises(self):
        with self.assertRaises(ValueError):
            physics.run_calculation(self.small_table, 0.05, -0.3, 7e-6, k90=0.30)

    def test_negative_roughness_raises(self):
        with self.assertRaises(ValueError):
            physics.run_calculation(self.small_table, 0.05, 0.3, -1e-6, k90=0.30)


if __name__ == "__main__":
    unittest.main()
