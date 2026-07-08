"""
PPTX slide builder for the dewatering weekly/periodic report.
Uses python-pptx + pre-rendered matplotlib PNG bytes.
Clones the blank-canvas template slide so every content slide inherits
the decorative header/footer shapes and company logos.
"""
from __future__ import annotations

import io
import math
import os
from copy import deepcopy
from dataclasses import dataclass

from pptx import Presentation
from pptx.util import Cm, Pt, Emu
from pptx.dml.color import RGBColor
from pptx.enum.text import PP_ALIGN
from pptx.oxml.ns import qn

# ── Asset paths ───────────────────────────────────────────────────────────────
_HERE          = os.path.dirname(os.path.abspath(__file__))
_ASSETS        = os.path.join(_HERE, "..", "assets")
_TEMPLATE_PATH = os.path.join(_ASSETS, "slide_template.pptx")
_BIB_LOGO_PATH = os.path.join(_HERE, "..", "BIB Logo.png")
_PPA_LOGO_PATH = os.path.join(_HERE, "..", "PPA Logo.png")


def _read_logo(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None

# ── Colours ───────────────────────────────────────────────────────────────────
_RED   = RGBColor(0xC0, 0x00, 0x00)
_DKRED = RGBColor(0x84, 0x00, 0x00)
_BLACK = RGBColor(0x26, 0x26, 0x26)
_DGRAY = RGBColor(0x40, 0x40, 0x40)
_LGRAY = RGBColor(0xD0, 0xD8, 0xE4)
_WHITE = RGBColor(0xFF, 0xFF, 0xFF)

# ── Slide dimensions (16:9) ───────────────────────────────────────────────────
SLIDE_W = Cm(33.87)
SLIDE_H = Cm(19.05)

# ── Layout geometry ───────────────────────────────────────────────────────────
_M       = Cm(0.5)    # general margin / gap
_CONT_L  = Cm(3.0)    # left edge of content (clears red corner decoration)
_CONT_T  = Cm(2.8)    # top of content (below red corner decoration)
_CONT_R  = Cm(33.37)  # right edge of content (clears right corner)
_FOOT_T  = Cm(17.1)   # top of footer bar (logos already in template)
_STATS_W = Cm(6.8)    # right-side KPI box width

_CHART_L = _CONT_L
_CHART_R = _CONT_R - _STATS_W - _M
_CHART_W = _CHART_R - _CHART_L   # usable width for charts

# ── Compact stats box row heights ─────────────────────────────────────────────
_SB_HDR  = Cm(0.55)   # "SUMP X" header strip
_SB_PID  = Cm(0.42)   # pump ID sub-header
_SB_ROW  = Cm(0.36)   # each KPI data row
_SB_GAP  = Cm(0.06)   # gap between pump blocks
_SB_NROW = 4          # rows per pump (PA, UA, Avg EWH, Avg Debit)


def _stats_box_height(n_pumps: int) -> float:
    """Compute exact stats box height for n pumps."""
    per_pump = _SB_PID + _SB_NROW * _SB_ROW + _SB_GAP
    return _SB_HDR + max(1, n_pumps) * per_pump


# ── Low-level drawing helpers ─────────────────────────────────────────────────

def _solid_fill(shape, color: RGBColor):
    shape.fill.solid()
    shape.fill.fore_color.rgb = color


def _no_line(shape):
    shape.line.fill.background()


def _add_rect(slide, left, top, width, height,
              fill: RGBColor | None = None,
              line: RGBColor | None = None, line_w=Pt(1.0)):
    shape = slide.shapes.add_shape(1, left, top, width, height)
    if fill:
        _solid_fill(shape, fill)
    else:
        shape.fill.background()
    if line:
        shape.line.color.rgb = line
        shape.line.width = line_w
    else:
        _no_line(shape)
    return shape


def _add_label(slide, left, top, width, height, text: str,
               size: float = 9, bold: bool = False,
               color: RGBColor = _BLACK,
               align: PP_ALIGN = PP_ALIGN.LEFT,
               word_wrap: bool = False):
    txb = slide.shapes.add_textbox(left, top, width, height)
    tf  = txb.text_frame
    tf.word_wrap = word_wrap
    p   = tf.paragraphs[0]
    p.alignment = align
    run = p.add_run()
    run.text           = text
    run.font.size      = Pt(size)
    run.font.bold      = bold
    run.font.color.rgb = color
    return txb


def _add_image(slide, png_bytes: bytes, left, top, width, height):
    slide.shapes.add_picture(io.BytesIO(png_bytes), left, top, width, height)


# ── Template slide cloning ────────────────────────────────────────────────────

def _clone_slide(prs: Presentation, template_index: int = 0):
    """
    Clone the template slide's shape tree into a new slide and return it.
    The new slide inherits all background/decorative shapes from the template
    (top bar, corner graphics, footer logos) without touching the slide master.
    """
    tmpl     = prs.slides[template_index]
    layout   = tmpl.slide_layout
    new_slide = prs.slides.add_slide(layout)

    new_spTree  = new_slide.shapes._spTree
    tmpl_spTree = tmpl.shapes._spTree

    # Clear default placeholder shapes added by the layout
    for child in list(new_spTree):
        new_spTree.remove(child)

    # Copy every shape from the template (decorations, logos, etc.)
    for child in tmpl_spTree:
        new_spTree.append(deepcopy(child))

    return new_slide


def _drop_slide(prs: Presentation, index: int):
    """Remove one slide by index, cleaning up its package relationship."""
    sl     = prs.slides._sldIdLst
    sld_id = sl[index]
    rId    = sld_id.get(qn("r:id"))
    if rId:
        prs.part.drop_rel(rId)
    sl.remove(sld_id)


# ── Stats box ─────────────────────────────────────────────────────────────────

@dataclass
class PumpStats:
    pump_id:   str
    pa_pct:    float
    ua_pct:    float
    avg_ewh:   float
    avg_debit: float


def _add_stats_box(slide, left, top, width,
                   sump_name: str, pump_stats: list[PumpStats]):
    """Compact right-side KPI card in red/dark palette."""
    height = _stats_box_height(len(pump_stats))

    # Outer border
    _add_rect(slide, left, top, width, height, line=_DGRAY, line_w=Pt(0.75))

    # "SUMP X" header strip
    _add_rect(slide, left, top, width, _SB_HDR, fill=_BLACK)
    _add_label(slide, left + Cm(0.2), top, width, _SB_HDR,
               f"SUMP  {sump_name}", size=8.5, bold=True, color=_WHITE)

    y = top + _SB_HDR
    for pump in pump_stats:
        # Pump ID sub-header
        _add_rect(slide, left, y, width, _SB_PID, fill=_DKRED)
        _add_label(slide, left + Cm(0.2), y, width, _SB_PID,
                   pump.pump_id, size=7.5, bold=True, color=_WHITE)
        y += _SB_PID

        # KPI rows
        for label, value in [
            ("PA",            f": {pump.pa_pct:.0f} %."),
            ("UA",            f": {pump.ua_pct:.0f} %."),
            ("Average EWH",   f": {pump.avg_ewh:.1f} Jam."),
            ("Average Debit", f": {pump.avg_debit:,.0f} M³/ Jam."),
        ]:
            _add_label(slide, left + Cm(0.2), y, width * 0.52, _SB_ROW,
                       label, size=7, color=_BLACK)
            _add_label(slide, left + width * 0.52, y, width * 0.46, _SB_ROW,
                       value, size=7, bold=True, color=_BLACK)
            y += _SB_ROW

        y += _SB_GAP


# ── Slide content builder ─────────────────────────────────────────────────────

def build_slide(
    slide,
    sump_name: str,
    period_label: str,     # e.g. "01 Jun – 30 Jun 2026"
    report_type: str,      # "Historical Review" | "Forecast"
    main_chart_png: bytes,
    pump_chart_pngs: list[bytes],
    pump_stats: list[PumpStats],
    # kept for call-site compatibility — template handles footer
    footer_left: str = "",
    footer_right: str = "",
) -> None:
    """Add content shapes to an already-cloned template slide."""

    # ── Title block ───────────────────────────────────────────────────────────
    _TITLE_T = Cm(1.2)
    _add_label(slide, _CONT_L, _TITLE_T, Cm(16), Cm(1.1),
               sump_name, size=26, bold=True, color=_BLACK)
    _add_label(slide, _CONT_L, _TITLE_T + Cm(1.05), Cm(20), Cm(0.50),
               f"{report_type}  ·  {period_label}", size=8.5, color=_DGRAY)

    # ── Chart area geometry ───────────────────────────────────────────────────
    chart_top   = _CONT_T + Cm(1.45)
    chart_area_h = _FOOT_T - chart_top - _M * 0.5

    n_pumps   = len(pump_chart_pngs)
    pump_rows = math.ceil(n_pumps / 2) if n_pumps > 0 else 0

    # Main chart: 48 %, pump rows share remaining 48 %, 4 % gap
    main_h     = chart_area_h * 0.48
    pump_total = chart_area_h * 0.48
    pump_row_h = pump_total / max(1, pump_rows)
    pump_y0    = chart_top + main_h + chart_area_h * 0.04

    # ── Main rain/elevation chart ─────────────────────────────────────────────
    _add_image(slide, main_chart_png, _CHART_L, chart_top, _CHART_W, main_h)

    # ── Pump charts (2-per-row; lone 3rd chart centred) ───────────────────────
    if n_pumps > 0:
        gap    = _M * 0.6
        each_w = (_CHART_W - gap) / 2

        for i, png in enumerate(pump_chart_pngs):
            row      = i // 2
            col      = i % 2
            is_lone  = (i == n_pumps - 1) and (n_pumps % 2 == 1)
            x = (_CHART_L + (_CHART_W - each_w) / 2) if is_lone \
                else (_CHART_L + col * (each_w + gap))
            y = pump_y0 + row * pump_row_h
            _add_image(slide, png, x, y, each_w, pump_row_h - _M * 0.2)

    # ── Logos inside footer strip (centered vertically) ──────────────────────
    logo_h   = Cm(0.9)
    logo_top = _FOOT_T + (SLIDE_H - _FOOT_T - logo_h) / 2
    bib_bytes = _read_logo(_BIB_LOGO_PATH)
    ppa_bytes = _read_logo(_PPA_LOGO_PATH)
    if bib_bytes:
        slide.shapes.add_picture(io.BytesIO(bib_bytes), Cm(0.4), logo_top,
                                 width=None, height=logo_h)
    if ppa_bytes:
        slide.shapes.add_picture(io.BytesIO(ppa_bytes), SLIDE_W - Cm(7.4), logo_top,
                                 width=None, height=logo_h)

    # ── Stats box (right column, top-aligned) ─────────────────────────────────
    stats_left = _CONT_R - _STATS_W
    _add_stats_box(slide, stats_left, chart_top, _STATS_W,
                   sump_name, pump_stats)


# ── Presentation factory ──────────────────────────────────────────────────────

def create_presentation(slides_kwargs: list[dict]) -> bytes:
    """
    Build a full PPTX from a list of keyword-argument dicts for build_slide().
    Opens the blank-canvas template, clones its slide (with all decorative
    background shapes) for each sump, then drops the original template slide.
    """
    prs = Presentation(_TEMPLATE_PATH)
    prs.slide_width  = SLIDE_W
    prs.slide_height = SLIDE_H

    # Template slide is at index 0 throughout — always clone it
    for kw in slides_kwargs:
        slide = _clone_slide(prs, template_index=0)
        build_slide(slide, **kw)

    # Drop the original blank template slide (it's still at index 0)
    _drop_slide(prs, 0)

    buf = io.BytesIO()
    prs.save(buf)
    buf.seek(0)
    return buf.read()
