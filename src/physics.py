"""Darcy-Weisbach + Swamee-Jain fluid dynamics engine.

See HANDOFF.md §3 (locked equations), §4 (why Darcy-Weisbach / Swamee-Jain,
not Hazen-Williams / iterative Colebrook), and §9 (constants). Pure logic:
may import math, pandas, geometry, units — never ezdxf, customtkinter, or
controller (HANDOFF.md §5).
"""

import math
from dataclasses import dataclass

import pandas as pd

from . import units

# ---------------------------------------------------------------------------
# Constants (HANDOFF.md §9)
# ---------------------------------------------------------------------------

G = 9.80665                # standard gravity, m/s^2
WATER_20C_NU = 1.004e-6     # kinematic viscosity of water @ 20C, m^2/s
WATER_20C_RHO = 998.2       # density of water @ 20C, kg/m^3

LAMINAR_RE_LIMIT = 2300     # Re < this -> laminar (f = 64/Re)
TURBULENT_RE_LIMIT = 4000   # Re >= this -> "turbulent" label; in between is
                            # "transitional" (still uses Swamee-Jain — see
                            # HANDOFF.md §9 note: an accepted simplification).


@dataclass(frozen=True)
class FluidProperties:
    """ν (kinematic viscosity, m^2/s) and ρ (density, kg/m^3).

    Defaults to water at ~20C. Exposed for a future slurry mode but not
    wired to the UI in v1.0 (HANDOFF.md §4.6) — do not add a UI control for
    this without product sign-off; it's a deliberate v1.1+ hook.
    """

    nu: float = WATER_20C_NU
    rho: float = WATER_20C_RHO

    @classmethod
    def water_20c(cls):
        return cls(nu=WATER_20C_NU, rho=WATER_20C_RHO)


@dataclass(frozen=True)
class HeadLossResult:
    """Everything one calculation run produces, in SI (metres) internally.

    `state_table` is the per-vertex table with Minor_Loss now filled in
    (it arrives from geometry as NaN — see HANDOFF.md §7.1 trap).
    """

    # geometry summary
    total_length: float
    static_head: float
    bend_count: int
    sum_k: float

    # flow regime
    area: float
    velocity: float
    reynolds: float
    regime: str
    friction_factor: float
    velocity_head: float

    # losses (metres)
    major_loss: float
    minor_loss: float
    tdh: float

    # echo of SI inputs, for traceability / CSV export
    flow_si: float
    diameter_si: float
    roughness_si: float
    k90: float
    fluid: FluidProperties

    state_table: pd.DataFrame

    def in_units(self, head_unit):
        """Return a dict of the head-bearing fields converted for display.

        Only the fields the UI actually offers a unit selector for (HANDOFF
        §8: "Head out" -> m or ft) are converted. Everything else (area,
        velocity, Reynolds, friction factor) has no unit selector in v1.0
        and is returned as computed (SI).
        """
        to = lambda v: units.head_si_to(v, head_unit)
        return {
            "head_unit": head_unit,
            "total_length": to(self.total_length),
            "static_head": to(self.static_head),
            "velocity_head": to(self.velocity_head),
            "major_loss": to(self.major_loss),
            "minor_loss": to(self.minor_loss),
            "tdh": to(self.tdh),
            "bend_count": self.bend_count,
            "sum_k": self.sum_k,
            "area": self.area,
            "velocity": self.velocity,
            "reynolds": self.reynolds,
            "regime": self.regime,
            "friction_factor": self.friction_factor,
        }


def area(diameter_si):
    """A = pi * D^2 / 4, D in metres."""
    return math.pi * diameter_si**2 / 4.0


def velocity(flow_si, area_si):
    """v = Q / A."""
    return flow_si / area_si


def reynolds(velocity_si, diameter_si, nu):
    """Re = v * D / nu."""
    return velocity_si * diameter_si / nu


def _swamee_jain(re, roughness_si, diameter_si):
    term = roughness_si / (3.7 * diameter_si) + 5.74 / re**0.9
    return 0.25 / (math.log10(term) ** 2)


def friction_factor(re, roughness_si, diameter_si):
    """Returns (f, regime_label).

    Laminar (Re < 2300) -> f = 64/Re.
    Otherwise -> Swamee-Jain explicit approximation, labelled "turbulent"
    (Re >= 4000) or "transitional" (2300 <= Re < 4000) — HANDOFF.md §9.
    """
    if re <= 0:
        raise ValueError("Reynolds number must be positive; check Q and D.")
    if re < LAMINAR_RE_LIMIT:
        return 64.0 / re, "laminar"
    f = _swamee_jain(re, roughness_si, diameter_si)
    regime = "turbulent" if re >= TURBULENT_RE_LIMIT else "transitional"
    return f, regime


def major_loss(f, total_length_si, diameter_si, velocity_si):
    """Darcy-Weisbach: h_f = f * (L/D) * v^2 / (2g)."""
    return f * (total_length_si / diameter_si) * velocity_si**2 / (2 * G)


def run_calculation(state_table, flow_si, diameter_si, roughness_si, k90,
                     fluid=None):
    """The unit-aware (well, SI-aware) wrapper the controller calls.

    `state_table` must already be in metres (controller.py scales the raw
    DXF points before calling this — see units.length_scale_factor). Returns
    a HeadLossResult with a *new* state_table copy that has Minor_Loss filled
    in; the input DataFrame is never mutated in place.
    """
    if fluid is None:
        fluid = FluidProperties.water_20c()

    if flow_si <= 0:
        raise ValueError("Flow rate (Q) must be a positive number.")
    if diameter_si <= 0:
        raise ValueError("Diameter (D) must be a positive number.")
    if roughness_si < 0:
        raise ValueError("Roughness (epsilon) cannot be negative.")
    if k90 < 0:
        raise ValueError("K90 cannot be negative.")
    if len(state_table) < 2:
        raise ValueError("Selected pipeline has fewer than 2 vertices.")

    a = area(diameter_si)
    v = velocity(flow_si, a)
    re = reynolds(v, diameter_si, fluid.nu)
    f, regime = friction_factor(re, roughness_si, diameter_si)
    v_head = v**2 / (2 * G)

    total_length = float(state_table["Segment_Length"].sum())
    h_f = major_loss(f, total_length, diameter_si, v)

    filled_table = state_table.copy()
    filled_table["Minor_Loss"] = filled_table["K_Factor"] * v_head
    h_m = float(filled_table["Minor_Loss"].sum())
    bend_count = int((filled_table["K_Factor"] > 0).sum())
    sum_k = float(filled_table["K_Factor"].sum())

    z_in = float(state_table["Z"].iloc[0])
    z_out = float(state_table["Z"].iloc[-1])
    static = z_out - z_in

    tdh = h_f + h_m + static

    return HeadLossResult(
        total_length=total_length,
        static_head=static,
        bend_count=bend_count,
        sum_k=sum_k,
        area=a,
        velocity=v,
        reynolds=re,
        regime=regime,
        friction_factor=f,
        velocity_head=v_head,
        major_loss=h_f,
        minor_loss=h_m,
        tdh=tdh,
        flow_si=flow_si,
        diameter_si=diameter_si,
        roughness_si=roughness_si,
        k90=k90,
        fluid=fluid,
        state_table=filled_table,
    )
