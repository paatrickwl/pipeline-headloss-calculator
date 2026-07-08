"""
BCG-style matplotlib chart generator for the dewatering weekly report.
All functions return PNG bytes suitable for embedding into PPTX.
"""
from __future__ import annotations

import datetime
import io

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as mpatches
from matplotlib.ticker import MaxNLocator
import numpy as np

# ── BCG palette ───────────────────────────────────────────────────────────────
_NAVY   = "#1F3864"
_BLUE   = "#2E74B5"
_GRAY   = "#A5A5A5"
_LGRAY  = "#D9D9D9"
_AMBER  = "#ED7D31"
_PURPLE = "#7030A0"
_WHITE  = "#FFFFFF"
_GRID   = "#EBEBEB"


def _date_labels(dates: list[datetime.date]) -> list[str]:
    return [d.strftime("%d-%b").lstrip("0") or d.strftime("%d-%b") for d in dates]


def _to_png(fig: plt.Figure) -> bytes:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, bbox_inches="tight",
                facecolor=fig.get_facecolor())
    buf.seek(0)
    data = buf.read()
    plt.close(fig)
    return data


def _style_axes(ax):
    """Apply BCG base styling to an axes."""
    ax.set_facecolor(_WHITE)
    ax.grid(axis="y", color=_GRID, linewidth=0.7, zorder=0)
    ax.set_axisbelow(True)
    for spine in ax.spines.values():
        spine.set_visible(False)
    ax.tick_params(colors="#555555", labelsize=7.5)


# ── Chart 1: Rain + Elevation ─────────────────────────────────────────────────

_TEAL   = "#1D9E75"
_RED    = "#C00000"
_YELLOW = "#FFC000"


def make_rain_elevation_chart(
    dates: list[datetime.date],
    plan_rain_mm: list[float],
    actual_rain_mm: list[float | None],
    plan_elevation: list[float],
    actual_elevation: list[float | None],
    sump_name: str,
    whatif_elevation: list[float | None] | None = None,
    figsize: tuple[float, float] = (12, 6),
) -> bytes:
    """
    Main BCG chart: grouped rain bars (left axis) + dual elevation lines (right axis).
    Blue bars = plan rain, Amber/orange bars = actual rain.
    Red line = plan elevation, Yellow line = actual elevation.
    """
    fig, ax1 = plt.subplots(figsize=figsize, facecolor=_WHITE)
    ax2 = ax1.twinx()

    n = len(dates)
    x = np.arange(n)
    bw = 0.36

    # ── Rain bars ─────────────────────────────────────────────────────────────
    act_rain = [v if v is not None else 0.0 for v in actual_rain_mm]
    b_plan = ax1.bar(x - bw / 2, plan_rain_mm, bw, color=_BLUE,
                     label="Plan Curah Hujan", zorder=2)
    b_act  = ax1.bar(x + bw / 2, act_rain, bw, color=_AMBER,
                     label="Aktual Curah Hujan", zorder=2, alpha=0.88)

    rain_max = max(max(plan_rain_mm, default=0), max(act_rain, default=0), 1)

    def _bar_label(ax, bars, color, fmt="{:.1f}"):
        for bar in bars:
            h = bar.get_height()
            if h > 0:
                ax.text(bar.get_x() + bar.get_width() / 2,
                        h + rain_max * 0.01,
                        fmt.format(h),
                        ha="center", va="bottom", fontsize=6, color=color)

    _bar_label(ax1, b_plan, _NAVY)
    _bar_label(ax1, b_act,  "#8B4500")

    # ── Elevation lines ───────────────────────────────────────────────────────
    # Only draw plan elevation if there is meaningful (non-zero, non-None) data
    plan_clean = [v for v in plan_elevation if v is not None and v != 0.0]
    has_plan_elv = bool(plan_clean)
    if has_plan_elv:
        # Replace None with 0 for plotting (None signals missing data)
        plan_plot = [v if v is not None else 0.0 for v in plan_elevation]
        x_plan = [xi for xi, v in zip(x, plan_elevation) if v is not None]
        y_plan = [v for v in plan_elevation if v is not None]
        ax2.plot(x_plan, y_plan, color=_RED, linewidth=1.8,
                 marker="o", markersize=4, label="Plan Elevasi", zorder=3)
        for xi, yi in zip(x_plan, y_plan):
            if yi != 0.0:
                ax2.text(xi, yi - 0.08, f"{yi:.2f}",
                         ha="center", va="top", fontsize=6, color=_RED)

    x_act = [xi for xi, v in zip(x, actual_elevation) if v is not None]
    y_act = [v for v in actual_elevation if v is not None]
    if x_act:
        ax2.plot(x_act, y_act, color=_YELLOW, linewidth=2.0,
                 marker="o", markersize=4, label="Aktual Elevasi", zorder=3)
        for xi, yi in zip(x_act, y_act):
            if yi != 0.0:
                ax2.text(xi, yi + 0.05, f"{yi:.2f}",
                         ha="center", va="bottom", fontsize=6, color="#B8860B",
                         fontweight="bold")

    # ── What-if elevation line (dashed teal) ──────────────────────────────────
    if whatif_elevation is not None:
        x_wi = [xi for xi, v in zip(x, whatif_elevation) if v is not None]
        y_wi = [v for v in whatif_elevation if v is not None]
        if x_wi:
            ax2.plot(x_wi, y_wi, color=_TEAL, linewidth=2.0,
                     linestyle="--", marker="^", markersize=4,
                     label="What-if Elevasi", zorder=4)
            for xi, yi in zip(x_wi, y_wi):
                ax2.text(xi, yi + 0.05, f"{yi:.2f}",
                         ha="center", va="bottom", fontsize=6,
                         color=_TEAL, fontweight="bold")

    # ── Styling ───────────────────────────────────────────────────────────────
    _style_axes(ax1)
    ax2.set_facecolor(_WHITE)
    ax2.spines["right"].set_visible(True)
    ax2.spines["right"].set_color(_LGRAY)
    ax2.tick_params(colors="#555555", labelsize=7)

    ax1.set_xticks(x)
    # Show only every-5th date to avoid X-axis crowding on 30-day periods
    raw_labels = _date_labels(dates)
    tick_labels = [lbl if (d.day == 1 or d.day % 5 == 0) else ""
                   for lbl, d in zip(raw_labels, dates)]
    ax1.set_xticklabels(tick_labels)
    ax1.set_ylabel("Curah Hujan (mm)", fontsize=8, color="#444444", labelpad=4)
    ax2.set_ylabel("Elevasi (mdpl)", fontsize=8, color="#444444", labelpad=4)
    ax1.yaxis.set_major_locator(MaxNLocator(integer=True, nbins=6))

    # Elevation axis: enforce minimum 3 mdpl span so plan vs actual lines look
    # proportionate and don't exaggerate small differences
    _elv_vals = [v for v in
                 list(plan_elevation or []) +
                 list(actual_elevation or []) +
                 list(whatif_elevation or []) if v is not None and v != 0.0]
    if _elv_vals:
        _emin, _emax = min(_elv_vals), max(_elv_vals)
        _span  = max(_emax - _emin, 3.0)
        _ctr   = (_emin + _emax) / 2
        ax2.set_ylim(_ctr - _span / 2 - 0.2, _ctr + _span / 2 + 0.2)
    ax2.yaxis.set_major_locator(plt.MultipleLocator(1))

    ax1.set_title(sump_name, fontsize=13, fontweight="bold",
                  color=_NAVY, loc="left", pad=8)

    # Combined legend
    h1, l1 = ax1.get_legend_handles_labels()
    h2, l2 = ax2.get_legend_handles_labels()
    ax1.legend(h1 + h2, l1 + l2,
               loc="upper center", bbox_to_anchor=(0.5, -0.13),
               ncol=4, fontsize=7, frameon=False,
               labelcolor="#444444")

    fig.tight_layout(pad=0.8)
    return _to_png(fig)


# ── Chart 2: Pump EWH + Debit ─────────────────────────────────────────────────

def make_pump_chart(
    dates: list[datetime.date],
    plan_ewh: list[float],
    actual_ewh: list[float | None],
    plan_debit: list[float],
    actual_debit: list[float | None],
    pump_id: str,
    is_kandas: bool = False,
    figsize: tuple[float, float] = (6, 3),
) -> bytes:
    """
    Per-pump BCG chart: debit bars (left) + EWH lines (right).
    Amber column highlight on days where actual_ewh < plan_ewh.
    Purple border frame.
    """
    fig, ax1 = plt.subplots(figsize=figsize, facecolor=_WHITE)
    ax2 = ax1.twinx()

    n = len(dates)
    x = np.arange(n)
    bw = 0.36

    act_ewh   = [v if v is not None else 0.0 for v in actual_ewh]
    act_debit = [v if v is not None else 0.0 for v in actual_debit]

    # ── Amber column highlight: actual EWH < plan ─────────────────────────────
    for xi, pe, ae in zip(x, plan_ewh, act_ewh):
        if ae < pe:
            ax1.axvspan(xi - 0.5, xi + 0.5,
                        color=_AMBER, alpha=0.18, zorder=0)

    # ── Debit bars ────────────────────────────────────────────────────────────
    ax1.bar(x - bw / 2, plan_debit,  bw, color=_GRAY,
            label="Plan Debit", zorder=2)
    ax1.bar(x + bw / 2, act_debit, bw, color=_BLUE,
            label="Aktual Debit", zorder=2, alpha=0.88)

    debit_max = max(max(plan_debit, default=0), max(act_debit, default=0), 1)
    for xi, pv, av in zip(x, plan_debit, act_debit):
        if pv > 0:
            ax1.text(xi - bw / 2, pv + debit_max * 0.01, f"{pv:,.0f}",
                     ha="center", va="bottom", fontsize=5.5, color="#666666")
        if av > 0:
            ax1.text(xi + bw / 2, av + debit_max * 0.01, f"{av:,.0f}",
                     ha="center", va="bottom", fontsize=5.5, color=_NAVY,
                     fontweight="bold")

    # ── EWH lines ─────────────────────────────────────────────────────────────
    # Plan EWH: solid flat line, no markers — annotate once at the right edge
    ax2.plot(x, plan_ewh, color=_NAVY, linewidth=1.4,
             linestyle="-", zorder=4)
    if plan_ewh:
        ax2.text(x[-1] + 0.15, plan_ewh[-1], f"Plan {plan_ewh[-1]:.0f}h",
                 ha="left", va="center", fontsize=6, color=_NAVY, fontweight="bold",
                 clip_on=False)

    ax2.plot(x, act_ewh, color=_AMBER, linewidth=1.6,
             marker="o", markersize=3.5,
             label="Aktual EWH", zorder=4)

    for xi, ae in zip(x, act_ewh):
        if ae > 0:
            ax2.text(xi, ae - 0.5, f"{ae:.0f}",
                     ha="center", va="top", fontsize=5.5, color=_AMBER)

    # ── Kandas watermark ──────────────────────────────────────────────────────
    if is_kandas:
        ax1.text(0.5, 0.48, "STB Kandas",
                 transform=ax1.transAxes,
                 fontsize=22, fontweight="bold",
                 color=_NAVY, alpha=0.10,
                 ha="center", va="center")

    # ── Styling ───────────────────────────────────────────────────────────────
    _style_axes(ax1)
    ax2.set_facecolor(_WHITE)
    ax2.tick_params(colors="#555555", labelsize=7)

    # Purple border frame
    for spine_name in ("top", "bottom", "left", "right"):
        ax1.spines[spine_name].set_visible(True)
        ax1.spines[spine_name].set_color(_PURPLE)
        ax1.spines[spine_name].set_linewidth(1.8)
    ax2.spines["right"].set_visible(True)
    ax2.spines["right"].set_color(_PURPLE)
    ax2.spines["right"].set_linewidth(1.8)

    ax1.set_xticks(x)
    raw_labels = _date_labels(dates)
    tick_labels = [lbl if (d.day == 1 or d.day % 5 == 0) else ""
                   for lbl, d in zip(raw_labels, dates)]
    ax1.set_xticklabels(tick_labels, fontsize=7)
    ax1.set_ylabel("Debit (m³/jam)", fontsize=7.5, color="#444444", labelpad=4)
    ax2.set_ylabel("EWH (jam)", fontsize=7.5, color="#444444", labelpad=4)

    # Debit axis: auto-scale step so tick count stays readable
    debit_top = max(max(plan_debit, default=0), max(act_debit, default=0), 50)
    step = 50 if debit_top < 200 else 100 if debit_top < 500 else 200 if debit_top < 1000 else 500
    debit_top = (int(debit_top / step) + 1) * step
    ax1.set_ylim(0, debit_top)
    ax1.yaxis.set_major_locator(plt.MultipleLocator(step))

    # EWH axis: fixed 0–24 h
    ax2.set_ylim(0, 24)
    ax2.yaxis.set_major_locator(plt.MultipleLocator(4))

    ax1.set_title(f"REVIEW EWH & DEBIT POMPA  –  {pump_id}",
                  fontsize=8.5, fontweight="bold", color=_NAVY, loc="left", pad=6)

    h1, l1 = ax1.get_legend_handles_labels()
    h2, l2 = ax2.get_legend_handles_labels()
    ax1.legend(h1 + h2, l1 + l2,
               loc="upper center", bbox_to_anchor=(0.5, -0.14),
               ncol=3, fontsize=6.5, frameon=False,
               labelcolor="#444444")

    fig.tight_layout(pad=0.6)
    # Extra right margin so the "Plan Xh" annotation isn't clipped
    fig.subplots_adjust(right=0.88)
    return _to_png(fig)


# ── Forecast-only chart (no actual data) ──────────────────────────────────────

def make_rain_elevation_chart_forecast(
    dates: list[datetime.date],
    plan_rain_mm: list[float],
    plan_elevation: list[float],
    sump_name: str,
    whatif_elevation: list[float | None] | None = None,
    figsize: tuple[float, float] = (11, 4.5),
) -> bytes:
    """Forecast variant: plan bars/lines only, no actual overlay."""
    return make_rain_elevation_chart(
        dates=dates,
        plan_rain_mm=plan_rain_mm,
        actual_rain_mm=[None] * len(dates),
        plan_elevation=plan_elevation,
        actual_elevation=[None] * len(dates),
        sump_name=sump_name,
        whatif_elevation=whatif_elevation,
        figsize=figsize,
    )


def make_pump_chart_forecast(
    dates: list[datetime.date],
    plan_ewh: list[float],
    plan_debit: list[float],
    pump_id: str,
    figsize: tuple[float, float] = (6.5, 3.8),
) -> bytes:
    """Forecast variant: plan bars/lines only."""
    return make_pump_chart(
        dates=dates,
        plan_ewh=plan_ewh,
        actual_ewh=[None] * len(dates),
        plan_debit=plan_debit,
        actual_debit=[None] * len(dates),
        pump_id=pump_id,
        is_kandas=False,
        figsize=figsize,
    )
