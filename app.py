"""CustomTkinter view for the DXF Pipeline Head Loss Calculator.

VIEW layer only (HANDOFF.md §5): draws widgets, reads fields, calls
src.controller.Controller, renders results. No math, no ezdxf — those are
reached only through the controller. May import customtkinter, tkinter,
the controller, units, and preview (preview.py is also view-layer math).
"""

import datetime
import math
import os
import sys
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import customtkinter as ctk

from src import preview as pv
from src import units
from src.controller import Controller
from src.preview import WorldTransform
from src.simulation import (
    DayResult, PumpConfig, SumpConfig, WeatherDay, poly_eval, run_simulation,
    _pump_active, mononobe_inflow,
)
try:
    from src.report_data import (
        load_report_actuals, ReportActuals, PumpDailyActual,
    )
    from src.report_charts import (
        make_rain_elevation_chart, make_pump_chart,
        make_rain_elevation_chart_forecast, make_pump_chart_forecast,
    )
    from src.report_pptx import (
        build_slide, create_presentation, PumpStats,
    )
    _REPORT_DEPS_OK = True
except ImportError:
    _REPORT_DEPS_OK = False

ctk.set_appearance_mode("Light")
ctk.set_default_color_theme("blue")

PAD = 8


# ---------------------------------------------------------------------------
# Runtime directory helpers
# ---------------------------------------------------------------------------

def _app_dir():
    """Return the directory that contains the running executable (or script)."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def _ensure_user_dirs():
    """Create DXF_Input and CSV_Output folders next to the app on first run."""
    base = _app_dir()
    for name in ("DXF_Input", "CSV_Output"):
        path = os.path.join(base, name)
        os.makedirs(path, exist_ok=True)
    return base


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _is_nan(value):
    """Safe NaN check that works for both float and numpy scalar."""
    try:
        return math.isnan(float(value))
    except (TypeError, ValueError):
        return True


# ---------------------------------------------------------------------------
# Pipeline canvas widget
# ---------------------------------------------------------------------------

class PipelineCanvas(ctk.CTkFrame):
    """Canvas panel showing a 2-D plan-view preview of the selected pipeline.

    Rendering modes (_mode):
      "empty"    — placeholder text; no pipeline loaded
      "pipeline" — raw polyline only, shown immediately after DXF load
      "results"  — bend dots coloured by minor loss, arc + angle labels,
                   segment-length / Z / bend tooltips, worst-bend pulse

    Zoom / pan:
      Scroll wheel zooms centred on the cursor.
      +/− buttons zoom centred on the canvas centre.
      Click-drag pans.
      Fit resets to the default fit-all view.
      All annotations (dots, labels) stay fixed pixel size regardless of zoom.
    """

    _PIPE_COLOR   = "#4a90d9"
    _PIPE_WIDTH   = 2
    _BEND_OUTLINE = "#333333"
    _LABEL_COLOR  = "#d32f2f"
    _STRAIGHT_DOT = "#90a4ae"
    _START_COLOR  = "#43a047"
    _END_COLOR    = "#e53935"
    _TITLE_COLOR  = "#888888"
    _LEGEND_COLOR = "#666666"
    _MIN_ZOOM     = 0.1
    _MAX_ZOOM     = 20.0
    _ZOOM_STEP    = 1.3      # each + / scroll-tick multiplies by this

    def __init__(self, master, **kwargs):
        super().__init__(master, **kwargs)
        self.grid_rowconfigure(0, weight=0)   # button bar
        self.grid_rowconfigure(1, weight=1)   # canvas
        self.grid_columnconfigure(0, weight=1)

        # ── button bar ───────────────────────────────────────────────────
        btn_bar = ctk.CTkFrame(self, fg_color="transparent")
        btn_bar.grid(row=0, column=0, sticky="ew", padx=2, pady=(4, 0))
        ctk.CTkButton(btn_bar, text="+",   width=32, height=26,
                      command=self._zoom_step_in).pack(side="left", padx=(2, 1))
        ctk.CTkButton(btn_bar, text="−",   width=32, height=26,
                      command=self._zoom_step_out).pack(side="left", padx=1)
        ctk.CTkButton(btn_bar, text="Fit", width=44, height=26,
                      command=self._fit_view).pack(side="left", padx=1)
        ctk.CTkButton(btn_bar, text="Load Basemap…", width=110, height=26,
                      command=self._on_load_basemap_btn).pack(side="left", padx=(8, 1))

        # ── canvas ───────────────────────────────────────────────────────
        self._canvas = tk.Canvas(self, bg="#ffffff", highlightthickness=0)
        self._canvas.grid(row=1, column=0, sticky="nsew", padx=2, pady=(2, 2))

        # ── data state ───────────────────────────────────────────────────
        self._mode        = "empty"
        self._points      = None   # raw 3-D pipeline points (drawing units)
        self._state_table = None   # pd.DataFrame after calculate()
        self._head_unit   = "m"

        # ── zoom / pan state ─────────────────────────────────────────────
        self._zoom     = 1.0
        self._pan_x    = 0.0
        self._pan_y    = 0.0
        self._base_pts = None      # world_to_canvas output at zoom=1, pan=(0,0)

        # drag bookkeeping
        self._drag_sx  = 0         # screen X at drag start
        self._drag_sy  = 0
        self._drag_px  = 0.0       # pan_x at drag start
        self._drag_py  = 0.0

        # ── animation state ──────────────────────────────────────────────
        self._anim_id  = None
        self._anim_run = False

        # ── tooltip state ────────────────────────────────────────────────
        self._tooltip_ids    = []
        self._resize_after   = None

        # ── world transform (set in _init_view) ──────────────────────────
        self._transform: WorldTransform | None = None

        # ── basemap state ────────────────────────────────────────────────
        self._basemap_path       = None   # str: .tif path
        self._dxf_epsg           = None   # int: UTM EPSG for DXF coords
        self._basemap_pil        = None   # PIL.Image: last read result
        self._basemap_photo      = None   # ImageTk.PhotoImage (keep alive)
        self._basemap_world_bbox = None   # (xmin,ymin,xmax,ymax) world
        self._basemap_read_area  = None   # float: world area at last read
        self._basemap_loading    = False  # True while bg thread is reading
        self._basemap_gen        = 0      # increments per read; skips stale
        self._basemap_reread_after = None

        # ── event bindings ───────────────────────────────────────────────
        self._canvas.bind("<Configure>",     self._on_resize)
        self._canvas.bind("<MouseWheel>",    self._on_scroll)    # Windows / macOS
        self._canvas.bind("<Button-4>",      self._on_scroll)    # Linux scroll up
        self._canvas.bind("<Button-5>",      self._on_scroll)    # Linux scroll down
        self._canvas.bind("<ButtonPress-1>", self._on_pan_start)
        self._canvas.bind("<B1-Motion>",     self._on_pan_drag)
        self._canvas.bind("<ButtonRelease-1>", lambda e: self._canvas.config(cursor=""))

        self._draw_placeholder()

    # ──────────────────────────────────────────────────────────────────────
    # Public API
    # ──────────────────────────────────────────────────────────────────────

    def draw_pipeline(self, points):
        """Draw raw polyline — called after DXF load / pipeline switch."""
        self._cancel_animation()
        self._points      = points
        self._state_table = None
        self._mode        = "pipeline"
        self._init_view()

    def draw_with_results(self, points, state_table, head_unit):
        """Draw annotated view — called after Calculate succeeds."""
        self._cancel_animation()
        self._points      = points
        self._state_table = state_table
        self._head_unit   = head_unit
        self._mode        = "results"
        self._init_view()

    def clear(self):
        """Reset to empty placeholder."""
        self._cancel_animation()
        self._points      = None
        self._state_table = None
        self._base_pts    = None
        self._mode        = "empty"
        self._canvas.delete("all")
        self._draw_placeholder()

    # ──────────────────────────────────────────────────────────────────────
    # Zoom / pan
    # ──────────────────────────────────────────────────────────────────────

    def _canvas_size(self):
        w = self._canvas.winfo_width()
        h = self._canvas.winfo_height()
        return (w if w > 1 else 500), (h if h > 1 else 400)

    def _init_view(self):
        """Compute base pts for current canvas size, reset zoom/pan, redraw."""
        if not self._points:
            return
        w, h = self._canvas_size()
        xy = [(p[0], p[1]) for p in self._points]
        self._transform = WorldTransform.build(xy, w, h, padding=48)
        self._base_pts  = self._transform.to_canvas_pts(xy) if self._transform else []
        self._zoom  = 1.0
        self._pan_x = 0.0
        self._pan_y = 0.0
        self._redraw()

    def _fit_view(self):
        """Fit button / public reset — same as _init_view."""
        self._init_view()

    def _get_screen_pts(self):
        """Apply current zoom/pan to stored base pts → screen coords."""
        if not self._base_pts:
            return []
        z, px, py = self._zoom, self._pan_x, self._pan_y
        return [(x * z + px, y * z + py) for x, y in self._base_pts]

    def _on_resize(self, _event=None):
        if self._resize_after:
            self._canvas.after_cancel(self._resize_after)
        # Resize resets to fit so base pts match new canvas dimensions.
        self._resize_after = self._canvas.after(80, self._fit_view)

    def _on_scroll(self, event):
        if event.num == 4:                        # Linux up
            factor = self._ZOOM_STEP
        elif event.num == 5:                      # Linux down
            factor = 1.0 / self._ZOOM_STEP
        else:                                     # Windows / macOS
            factor = self._ZOOM_STEP if event.delta > 0 else 1.0 / self._ZOOM_STEP

        new_zoom = max(self._MIN_ZOOM, min(self._MAX_ZOOM, self._zoom * factor))
        if new_zoom == self._zoom:
            return

        # Keep the world point under the cursor fixed
        mx, my = event.x, event.y
        bx = (mx - self._pan_x) / self._zoom
        by = (my - self._pan_y) / self._zoom
        self._zoom  = new_zoom
        self._pan_x = mx - bx * self._zoom
        self._pan_y = my - by * self._zoom
        self._redraw()
        self._schedule_basemap_update()

    def _on_pan_start(self, event):
        self._drag_sx = event.x
        self._drag_sy = event.y
        self._drag_px = self._pan_x
        self._drag_py = self._pan_y
        self._canvas.config(cursor="fleur")

    def _on_pan_drag(self, event):
        self._pan_x = self._drag_px + (event.x - self._drag_sx)
        self._pan_y = self._drag_py + (event.y - self._drag_sy)
        self._redraw()
        self._schedule_basemap_update()

    def _zoom_step_in(self):
        self._zoom_around_centre(self._ZOOM_STEP)

    def _zoom_step_out(self):
        self._zoom_around_centre(1.0 / self._ZOOM_STEP)

    def _zoom_around_centre(self, factor):
        new_zoom = max(self._MIN_ZOOM, min(self._MAX_ZOOM, self._zoom * factor))
        if new_zoom == self._zoom:
            return
        w, h = self._canvas_size()
        cx, cy = w / 2.0, h / 2.0
        bx = (cx - self._pan_x) / self._zoom
        by = (cy - self._pan_y) / self._zoom
        self._zoom  = new_zoom
        self._pan_x = cx - bx * self._zoom
        self._pan_y = cy - by * self._zoom
        self._redraw()
        self._schedule_basemap_update()

    # ──────────────────────────────────────────────────────────────────────
    # Redraw dispatcher
    # ──────────────────────────────────────────────────────────────────────

    def _redraw(self):
        self._hide_tooltip()
        self._canvas.delete("all")
        if self._mode == "empty" or self._base_pts is None:
            self._draw_placeholder()
        elif self._mode == "pipeline":
            self._draw_polyline_only()
        elif self._mode == "results":
            self._draw_results_view()

    # ──────────────────────────────────────────────────────────────────────
    # Mode: empty
    # ──────────────────────────────────────────────────────────────────────

    def _draw_placeholder(self):
        w, h = self._canvas_size()
        self._canvas.create_text(
            w / 2, h / 2,
            text="Load a DXF file to see the preview",
            fill="#bbbbbb", font=("Segoe UI", 11), anchor="center",
        )
        self._draw_title()

    # ──────────────────────────────────────────────────────────────────────
    # Mode: pipeline (load-time, no calc data)
    # ──────────────────────────────────────────────────────────────────────

    def _draw_polyline_only(self):
        if not self._points or len(self._points) < 2:
            self._draw_placeholder()
            return

        self._draw_basemap_if_loaded()
        screen_pts = self._get_screen_pts()
        self._draw_title()

        # Single polyline call — no hit areas needed (no lengths pre-calc)
        flat = []
        for cx, cy in screen_pts:
            flat.extend([cx, cy])
        if len(flat) >= 4:
            self._canvas.create_line(
                *flat,
                fill=self._PIPE_COLOR, width=self._PIPE_WIDTH,
                capstyle=tk.ROUND, joinstyle=tk.ROUND,
            )

        for i, (cx, cy) in enumerate(screen_pts):
            if i == 0 or i == len(screen_pts) - 1:
                continue
            r = 3
            self._canvas.create_oval(
                cx - r, cy - r, cx + r, cy + r,
                fill=self._STRAIGHT_DOT, outline="",
            )

        self._draw_endpoint(screen_pts[0],  "IN",  self._START_COLOR)
        self._draw_endpoint(screen_pts[-1], "OUT", self._END_COLOR)

    # ──────────────────────────────────────────────────────────────────────
    # Mode: results (annotated post-calculate view)
    # ──────────────────────────────────────────────────────────────────────

    def _draw_results_view(self):
        if not self._points or self._state_table is None:
            self._draw_polyline_only()
            return

        self._draw_basemap_if_loaded()
        screen_pts = self._get_screen_pts()
        df         = self._state_table
        w, h       = self._canvas_size()
        n          = len(screen_pts)

        self._draw_title()

        # ── pipe segments with segment-length hover ──────────────────────
        for i in range(n - 1):
            x1, y1 = screen_pts[i]
            x2, y2 = screen_pts[i + 1]
            length_m = float(df.iloc[i + 1]["Segment_Length"])

            # Wide invisible hit area (drawn first, below pipe line)
            hit = self._canvas.create_line(
                x1, y1, x2, y2,
                fill="white", width=12, capstyle=tk.ROUND,
            )
            # Visible pipe line on top
            self._canvas.create_line(
                x1, y1, x2, y2,
                fill=self._PIPE_COLOR, width=self._PIPE_WIDTH,
                capstyle=tk.ROUND, joinstyle=tk.ROUND,
            )
            self._bind_segment_tooltip(hit, i, length_m)

        # ── colour / size scaling ────────────────────────────────────────
        ml_col   = df["Minor_Loss"].fillna(0.0)
        max_loss = float(ml_col.max()) if len(ml_col) > 0 else 0.0

        worst_idx  = None
        bend_items = {}
        if max_loss > 0:
            candidates = [
                (i, float(ml_col.iloc[i]))
                for i in range(len(df))
                if float(df["K_Factor"].iloc[i]) > 0
            ]
            if candidates:
                worst_idx = max(candidates, key=lambda t: t[1])[0]

        # ── per-vertex drawing ───────────────────────────────────────────
        for i, (cx, cy) in enumerate(screen_pts):
            row   = df.iloc[i]
            k     = float(row["K_Factor"])
            theta = row["Deflection_Angle"]
            ml    = float(row["Minor_Loss"]) if not _is_nan(row["Minor_Loss"]) else 0.0
            z_val = float(row["Z"])
            is_bend     = k > 0
            is_endpoint = (i == 0 or i == n - 1)

            if is_endpoint:
                continue   # drawn separately below with Z tooltip

            if is_bend:
                color = pv.loss_color(ml, max_loss)
                r     = pv.dot_radius(ml, max_loss)
                dot   = self._canvas.create_oval(
                    cx - r, cy - r, cx + r, cy + r,
                    fill=color, outline=self._BEND_OUTLINE, width=1,
                )
                bend_items[i] = dot

                # Angle arc
                if 0 < i < n - 1:
                    arc = pv.arc_params(
                        screen_pts[i - 1], (cx, cy), screen_pts[i + 1],
                        radius=int(r) + 10,
                    )
                    if arc:
                        x0, y0, x1, y1, start, extent = arc
                        self._canvas.create_arc(
                            x0, y0, x1, y1,
                            start=start, extent=extent,
                            style=tk.ARC, outline="#5c6bc0", width=1.5,
                        )
                    # θ label
                    if not _is_nan(theta):
                        dx, dy = pv.label_offset(
                            screen_pts[i - 1], (cx, cy), screen_pts[i + 1],
                            distance=32,
                        )
                        self._canvas.create_text(
                            cx + dx, cy + dy,
                            text=f"θ = {theta:.0f}°",
                            fill=self._LABEL_COLOR,
                            font=("Segoe UI", 8, "bold"),
                            anchor="center",
                        )

                self._bind_bend_tooltip(dot, row)

            else:
                # Straight interior vertex — small grey dot with Z tooltip
                r   = 3
                dot = self._canvas.create_oval(
                    cx - r, cy - r, cx + r, cy + r,
                    fill=self._STRAIGHT_DOT, outline="",
                )
                self._bind_vertex_tooltip(dot, int(row["Point_ID"]), z_val)

        # ── endpoints with Z tooltips ────────────────────────────────────
        z_start = float(df.iloc[0]["Z"])
        z_end   = float(df.iloc[-1]["Z"])
        self._draw_endpoint(screen_pts[0],  "IN",  self._START_COLOR, z_val=z_start)
        self._draw_endpoint(screen_pts[-1], "OUT", self._END_COLOR,   z_val=z_end)

        # ── legend ───────────────────────────────────────────────────────
        self._draw_legend(w, h)

        # ── worst-bend pulse ─────────────────────────────────────────────
        if worst_idx is not None and worst_idx in bend_items:
            self._start_animation(bend_items[worst_idx])

    # ──────────────────────────────────────────────────────────────────────
    # Shared drawing helpers
    # ──────────────────────────────────────────────────────────────────────

    def _draw_endpoint(self, pt, label, color, z_val=None):
        cx, cy = pt
        r = 7
        oval = self._canvas.create_oval(
            cx - r, cy - r, cx + r, cy + r,
            fill=color, outline="#ffffff", width=1.5,
        )
        self._canvas.create_text(
            cx + r + 4, cy,
            text=label, fill=color,
            font=("Segoe UI", 8, "bold"), anchor="w",
        )
        if z_val is not None:
            prefix = "Start" if label == "IN" else "End"
            tip = f"{prefix}  Z = {z_val:.2f} m"

            def on_enter(event, t=tip):
                self._show_tooltip(event.x, event.y, t)

            def on_leave(_e):
                self._hide_tooltip()

            self._canvas.tag_bind(oval, "<Enter>", on_enter)
            self._canvas.tag_bind(oval, "<Leave>", on_leave)

    def _draw_title(self):
        self._canvas.create_text(
            10, 10,
            text="DXF Preview — Plan view (X·Y)",
            fill=self._TITLE_COLOR, font=("Segoe UI", 9), anchor="nw",
        )

    def _draw_legend(self, w, h):
        entries = [
            ("#4caf50", "Low loss"),
            ("#ffc107", "Medium"),
            ("#f44336", "High loss"),
        ]
        y = h - 10
        for color, label in reversed(entries):
            r = 5
            self._canvas.create_oval(
                10, y - r, 10 + r * 2, y + r,
                fill=color, outline="",
            )
            self._canvas.create_text(
                10 + r * 2 + 5, y,
                text=label, fill=self._LEGEND_COLOR,
                font=("Segoe UI", 8), anchor="w",
            )
            y -= 16

    # ──────────────────────────────────────────────────────────────────────
    # Tooltip helpers
    # ──────────────────────────────────────────────────────────────────────

    def _bind_bend_tooltip(self, item_id, row):
        theta = row["Deflection_Angle"]
        ml    = row["Minor_Loss"]
        z     = float(row["Z"])
        theta_str = f"{theta:.1f}°"       if not _is_nan(theta) else "N/A"
        ml_str    = f"{ml:.4f} {self._head_unit}" if not _is_nan(ml)    else "N/A"
        text = (
            f"Point #{int(row['Point_ID'])}  "
            f"θ = {theta_str}  "
            f"K = {row['K_Factor']:.3f}  "
            f"hm = {ml_str}  "
            f"Z = {z:.2f} m"
        )
        self._tag_tooltip(item_id, text)

    def _bind_vertex_tooltip(self, item_id, point_id, z_val):
        text = f"Point #{point_id}  Z = {z_val:.2f} m"
        self._tag_tooltip(item_id, text)

    def _bind_segment_tooltip(self, hit_id, seg_idx, length_m):
        text = f"Segment {seg_idx} → {seg_idx + 1}:  {length_m:.3f} m"
        self._tag_tooltip(hit_id, text)

    def _tag_tooltip(self, item_id, text):
        def on_enter(event, t=text):
            self._show_tooltip(event.x, event.y, t)

        def on_leave(_e):
            self._hide_tooltip()

        self._canvas.tag_bind(item_id, "<Enter>", on_enter)
        self._canvas.tag_bind(item_id, "<Leave>", on_leave)

    def _show_tooltip(self, x, y, text):
        self._hide_tooltip()
        pad = 5
        tid = self._canvas.create_text(
            x + 12, y - 12, text=text, anchor="sw",
            fill="#1a1a1a", font=("Segoe UI", 9),
        )
        bbox = self._canvas.bbox(tid)
        rid  = self._canvas.create_rectangle(
            bbox[0] - pad, bbox[1] - pad,
            bbox[2] + pad, bbox[3] + pad,
            fill="#fffde7", outline="#fbc02d", width=1,
        )
        self._canvas.tag_raise(tid)
        self._tooltip_ids = [rid, tid]

    def _hide_tooltip(self):
        for iid in self._tooltip_ids:
            try:
                self._canvas.delete(iid)
            except tk.TclError:
                pass
        self._tooltip_ids = []

    # ──────────────────────────────────────────────────────────────────────
    # Worst-bend pulse animation
    # ──────────────────────────────────────────────────────────────────────

    def _start_animation(self, item_id):
        self._anim_run   = True
        self._anim_state = False

        def pulse():
            if not self._anim_run:
                return
            self._anim_state = not self._anim_state
            width   = 3 if self._anim_state else 1
            outline = "#f44336" if self._anim_state else self._BEND_OUTLINE
            try:
                self._canvas.itemconfig(item_id, width=width, outline=outline)
            except tk.TclError:
                return
            self._anim_id = self._canvas.after(600, pulse)

        self._anim_id = self._canvas.after(600, pulse)

    def _cancel_animation(self):
        self._anim_run = False
        if self._anim_id is not None:
            try:
                self._canvas.after_cancel(self._anim_id)
            except Exception:
                pass
            self._anim_id = None

    # ──────────────────────────────────────────────────────────────────────
    # Basemap  (optional GeoTIFF background layer)
    # ──────────────────────────────────────────────────────────────────────

    def _on_load_basemap_btn(self):
        filepath = filedialog.askopenfilename(
            parent=self,
            title="Select GeoTIFF basemap",
            filetypes=[
                ("GeoTIFF files", "*.tif *.tiff"),
                ("All files", "*.*"),
            ],
        )
        if not filepath:
            return

        try:
            from src import basemap as bm
            detected_epsg = bm.detect_tiff_epsg(filepath)
        except ImportError as exc:
            messagebox.showerror("Missing dependency", str(exc))
            return

        def on_confirm(dxf_epsg):
            if self._points:
                xs = [p[0] for p in self._points]
                ys = [p[1] for p in self._points]
                dxf_bbox = (min(xs), min(ys), max(xs), max(ys))
                frac = bm.overlap_fraction(filepath, dxf_epsg, dxf_bbox)
                if frac < 0.10:
                    messagebox.showwarning(
                        "CRS Mismatch",
                        f"Pipeline overlaps only {frac * 100:.0f}% of the basemap.\n\n"
                        "The basemap will still load, but it may not align with the\n"
                        "pipeline.  Check that both files use the same UTM zone.",
                    )

            self._basemap_path  = filepath
            self._dxf_epsg      = dxf_epsg
            self._basemap_pil   = None
            self._basemap_photo = None
            self._basemap_world_bbox = None
            self._basemap_read_area  = None

            if self._points and self._transform:
                w, h = self._canvas_size()
                world_bbox = self._padded_pipeline_bbox(0.15)
                self._load_basemap_window(world_bbox, w, h)

        CrsDialog(self, detected_epsg, on_confirm)

    def _padded_pipeline_bbox(self, pad_frac=0.15):
        xs = [p[0] for p in self._points]
        ys = [p[1] for p in self._points]
        dx = (max(xs) - min(xs)) * pad_frac
        dy = (max(ys) - min(ys)) * pad_frac
        return (min(xs) - dx, min(ys) - dy, max(xs) + dx, max(ys) + dy)

    def _schedule_basemap_update(self):
        if self._basemap_path is None:
            return
        if self._basemap_reread_after:
            self._canvas.after_cancel(self._basemap_reread_after)
        self._basemap_reread_after = self._canvas.after(400, self._check_basemap_reread)

    def _check_basemap_reread(self):
        if self._transform is None or self._basemap_path is None:
            return
        w, h = self._canvas_size()
        vis  = self._transform.visible_world_bbox(self._zoom, self._pan_x, self._pan_y, w, h)
        vis_area = max(1e-9, (vis[2] - vis[0]) * (vis[3] - vis[1]))

        should = False
        if self._basemap_read_area is None:
            should = True
        else:
            ratio = self._basemap_read_area / vis_area
            if ratio < 0.67 or ratio > 1.5:
                should = True

        if not should and self._basemap_world_bbox is not None:
            vis_cx = (vis[0] + vis[2]) / 2
            vis_cy = (vis[1] + vis[3]) / 2
            bm_bbox = self._basemap_world_bbox
            bm_cx = (bm_bbox[0] + bm_bbox[2]) / 2
            bm_cy = (bm_bbox[1] + bm_bbox[3]) / 2
            bm_w  = max(1e-9, bm_bbox[2] - bm_bbox[0])
            bm_h  = max(1e-9, bm_bbox[3] - bm_bbox[1])
            if abs(vis_cx - bm_cx) / bm_w > 0.3 or abs(vis_cy - bm_cy) / bm_h > 0.3:
                should = True

        if not should:
            return

        # Read with 20 % padding around visible area
        vx0, vy0, vx1, vy1 = vis
        px = (vx1 - vx0) * 0.2
        py = (vy1 - vy0) * 0.2
        world_bbox = (vx0 - px, vy0 - py, vx1 + px, vy1 + py)
        self._load_basemap_window(world_bbox, w, h)

    def _load_basemap_window(self, world_bbox, canvas_w, canvas_h):
        """Kick off a background thread to read the GeoTIFF window."""
        import threading
        from src import basemap as bm

        self._basemap_gen += 1
        gen = self._basemap_gen
        self._basemap_loading = True
        self._redraw()   # show "Updating basemap…" indicator

        tiff_path = self._basemap_path
        dxf_epsg  = self._dxf_epsg

        def _read():
            try:
                rgb = bm.read_basemap_window(
                    tiff_path, dxf_epsg, world_bbox, canvas_w, canvas_h,
                )
                if rgb is not None:
                    from PIL import Image
                    pil = Image.fromarray(rgb)
                    self._canvas.after(
                        0, lambda: self._on_basemap_loaded(pil, world_bbox, gen)
                    )
                else:
                    self._canvas.after(0, lambda: self._on_basemap_done(gen))
            except Exception as exc:
                self._canvas.after(
                    0, lambda: self._on_basemap_error(str(exc), gen)
                )

        threading.Thread(target=_read, daemon=True).start()

    def _on_basemap_loaded(self, pil_image, world_bbox, gen):
        if gen != self._basemap_gen:
            return   # superseded by a later read
        self._basemap_pil        = pil_image
        self._basemap_world_bbox = world_bbox
        area = (world_bbox[2] - world_bbox[0]) * (world_bbox[3] - world_bbox[1])
        self._basemap_read_area  = max(1e-9, area)
        self._basemap_loading    = False
        self._redraw()

    def _on_basemap_done(self, gen):
        if gen != self._basemap_gen:
            return
        self._basemap_loading = False
        self._redraw()

    def _on_basemap_error(self, msg, gen):
        if gen != self._basemap_gen:
            return
        self._basemap_loading = False
        self._redraw()
        messagebox.showerror("Basemap error", msg)

    def _draw_basemap_if_loaded(self):
        """Draw the cached basemap image stretched to the current view."""
        if self._basemap_pil is None or self._transform is None:
            if self._basemap_loading:
                self._canvas.create_text(
                    10, 30, text="Loading basemap…",
                    fill="#888888", font=("Segoe UI", 9), anchor="nw",
                )
            return

        try:
            from PIL import Image, ImageTk
        except ImportError:
            return

        bx_min, by_min, bx_max, by_max = self._basemap_world_bbox

        # World corners → base canvas coords (Y-flipped)
        bcx1, bcy1 = self._transform.to_canvas(bx_min, by_max)   # top-left
        bcx2, bcy2 = self._transform.to_canvas(bx_max, by_min)   # bottom-right

        # Base → screen coords
        z, px, py = self._zoom, self._pan_x, self._pan_y
        sx1 = int(bcx1 * z + px)
        sy1 = int(bcy1 * z + py)
        sx2 = int(bcx2 * z + px)
        sy2 = int(bcy2 * z + py)

        img_w = max(1, sx2 - sx1)
        img_h = max(1, sy2 - sy1)

        resized = self._basemap_pil.resize((img_w, img_h), Image.BILINEAR)
        self._basemap_photo = ImageTk.PhotoImage(resized)
        self._canvas.create_image(sx1, sy1, image=self._basemap_photo, anchor="nw")

        if self._basemap_loading:
            self._canvas.create_text(
                10, 30, text="Updating basemap…",
                fill="#888888", font=("Segoe UI", 9), anchor="nw",
            )


# ---------------------------------------------------------------------------
# CRS selection dialog
# ---------------------------------------------------------------------------

class CrsDialog(ctk.CTkToplevel):
    """Modal dialog for choosing the DXF coordinate system (UTM zone).

    Shows the auto-detected GeoTIFF CRS (read-only) at the top and a
    scrollable list of all 120 UTM zones (60S → 60N) for the user to
    select the matching zone for their DXF file.  Calls *on_confirm* with
    the selected EPSG integer when the user clicks 'Load Basemap'.
    """

    def __init__(self, master, detected_epsg, on_confirm):
        super().__init__(master)
        self.title("Basemap Coordinate System")
        self.geometry("540x480")
        self.resizable(False, False)
        self.grab_set()
        self.focus_set()

        from src import basemap as bm
        self._zones    = bm.UTM_ZONES
        self._on_confirm = on_confirm
        self._selected_epsg = self._zones[bm.DEFAULT_ZONE_INDEX]["epsg"]
        self._current_lb_idx = bm.DEFAULT_ZONE_INDEX + 1   # +1 for S-separator

        self._build_ui(detected_epsg, bm)

    def _build_ui(self, detected_epsg, bm):
        # ── GeoTIFF CRS (read-only) ──────────────────────────────────────
        ctk.CTkLabel(
            self, text="Basemap Coordinate System",
            font=ctk.CTkFont(size=14, weight="bold"),
        ).pack(padx=16, pady=(16, 4), anchor="w")

        detected_text = (
            f"EPSG {detected_epsg} — "
            + next(
                (z["label"] for z in self._zones if z["epsg"] == detected_epsg),
                "UTM zone",
            )
            if detected_epsg is not None
            else "Not embedded in file — cannot auto-detect"
        )
        info_frame = ctk.CTkFrame(self)
        info_frame.pack(fill="x", padx=16, pady=(0, 8))
        ctk.CTkLabel(
            info_frame, text="GeoTIFF CRS (auto-detected):",
            font=ctk.CTkFont(size=11),
        ).pack(anchor="w", padx=8, pady=(8, 2))
        ctk.CTkLabel(
            info_frame, text=detected_text,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).pack(anchor="w", padx=8, pady=(0, 8))

        # ── DXF zone picker ──────────────────────────────────────────────
        ctk.CTkLabel(
            self, text="DXF / Pipeline CRS (UTM zone):",
        ).pack(padx=16, anchor="w")

        list_frame = ctk.CTkFrame(self)
        list_frame.pack(fill="both", expand=True, padx=16, pady=4)

        appearance = ctk.get_appearance_mode().lower()
        is_dark = appearance == "dark"
        lb_bg  = "#2b2b2b" if is_dark else "#f0f0f0"
        lb_fg  = "#e0e0e0" if is_dark else "#1a1a1a"
        sep_fg = "#666666" if is_dark else "#999999"

        scrollbar = tk.Scrollbar(list_frame)
        scrollbar.pack(side="right", fill="y")

        self._listbox = tk.Listbox(
            list_frame,
            yscrollcommand=scrollbar.set,
            font=("Segoe UI", 10),
            selectmode="single",
            activestyle="dotbox",
            height=12,
            bg=lb_bg,
            fg=lb_fg,
            selectbackground="#1f6aa5",
            selectforeground="#ffffff",
            borderwidth=0,
            highlightthickness=0,
        )
        self._listbox.pack(side="left", fill="both", expand=True)
        scrollbar.config(command=self._listbox.yview)

        # Row 0: Southern separator
        self._listbox.insert("end", "── Southern Hemisphere ──")
        # Rows 1-60: south zones (zones[0..59])
        for i, z in enumerate(self._zones):
            if i == bm.NORTH_SEPARATOR_INDEX:
                # Row 61: Northern separator
                self._listbox.insert("end", "── Northern Hemisphere ──")
            self._listbox.insert("end", f"  {z['label']}")

        # Style the two separator rows
        self._listbox.itemconfig(0,  fg=sep_fg, selectforeground=sep_fg,
                                 selectbackground=lb_bg)
        self._listbox.itemconfig(61, fg=sep_fg, selectforeground=sep_fg,
                                 selectbackground=lb_bg)

        # Pre-select default zone
        self._listbox.selection_set(self._current_lb_idx)
        self._listbox.see(self._current_lb_idx)
        self._listbox.bind("<<ListboxSelect>>", self._on_select)

        # ── selected EPSG display ────────────────────────────────────────
        self._epsg_var = tk.StringVar(value=f"Selected: EPSG {self._selected_epsg}")
        ctk.CTkLabel(self, textvariable=self._epsg_var,
                     font=ctk.CTkFont(size=11)).pack(padx=16, pady=(4, 0), anchor="w")

        # ── buttons ──────────────────────────────────────────────────────
        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(pady=12)
        ctk.CTkButton(btn_frame, text="Cancel",       width=100,
                      command=self.destroy).pack(side="left", padx=8)
        ctk.CTkButton(btn_frame, text="Load Basemap", width=120,
                      command=self._confirm).pack(side="left", padx=8)

    def _on_select(self, _event):
        sel = self._listbox.curselection()
        if not sel:
            return
        idx = sel[0]

        # Skip separator rows (0 = south, 61 = north)
        if idx in (0, 61):
            self._listbox.selection_clear(0, "end")
            self._listbox.selection_set(self._current_lb_idx)
            return

        # Map listbox index → UTM_ZONES index
        # idx 1-60  → zones[0-59]   (south, offset −1 for S-separator)
        # idx 62-121 → zones[60-119] (north, offset −2 for both separators)
        if 1 <= idx <= 60:
            zone_idx = idx - 1
        elif 62 <= idx <= 121:
            zone_idx = idx - 2
        else:
            return

        self._current_lb_idx = idx
        self._selected_epsg  = self._zones[zone_idx]["epsg"]
        self._epsg_var.set(f"Selected: EPSG {self._selected_epsg}  —  {self._zones[zone_idx]['label']}")

    def _confirm(self):
        self._on_confirm(self._selected_epsg)
        self.destroy()


# ---------------------------------------------------------------------------
# Calculation breakdown panel
# ---------------------------------------------------------------------------

class BreakdownPanel(ctk.CTkFrame):
    """Per-segment loss breakdown: metric cards + formula strip + table.

    Shows the velocity head (v²/2g) and friction factor as shared constants,
    the Darcy-Weisbach formula with those constants filled in, then a scrollable
    row per segment listing L, major loss, θ°, K, and minor loss.
    """

    _COLS  = ("Seg", "L (m)", "Major loss", "θ°", "K", "Minor loss")
    _WIDTHS = (60, 60, 105, 36, 52, 105)

    def __init__(self, master, **kwargs):
        kwargs.setdefault("fg_color", ("white", "#242424"))
        kwargs.setdefault("corner_radius", 8)
        kwargs.setdefault("border_width", 1)
        kwargs.setdefault("border_color", ("gray85", "gray30"))
        super().__init__(master, **kwargs)

        # Navy accent bar + card title
        ctk.CTkFrame(self, height=3, fg_color="#1A2B4A", corner_radius=0).pack(fill="x")
        ctk.CTkLabel(self, text="BREAKDOWN",
                     font=ctk.CTkFont(size=10, weight="bold"),
                     text_color="#1A2B4A").pack(anchor="w", padx=10, pady=(6, 0))

        inner = ctk.CTkFrame(self, fg_color="transparent")
        inner.pack(fill="both", expand=True, padx=PAD, pady=PAD)

        # ── metric cards ─────────────────────────────────────────────────
        cards = ctk.CTkFrame(inner, fg_color="transparent")
        cards.pack(fill="x", pady=(0, 6))
        cards.grid_columnconfigure((0, 1, 2), weight=1)

        self._vel_var = tk.StringVar(value="—")
        self._v2g_var = tk.StringVar(value="—")
        self._f_var   = tk.StringVar(value="—")

        for col, (lbl, var) in enumerate([
            ("velocity", self._vel_var),
            ("v² / 2g", self._v2g_var),
            ("f  (friction)", self._f_var),
        ]):
            c = ctk.CTkFrame(cards, fg_color="#F5F7FA",
                             corner_radius=6, border_width=1, border_color="#D1D9E6")
            c.grid(row=0, column=col, sticky="ew", padx=(0 if col == 0 else 4, 0))
            ctk.CTkLabel(c, text=lbl, font=ctk.CTkFont(size=9),
                         text_color="gray55").pack(anchor="w", padx=8, pady=(6, 0))
            ctk.CTkLabel(c, textvariable=var,
                         font=ctk.CTkFont(size=13, weight="bold"),
                         text_color="#1A2B4A").pack(anchor="w", padx=8, pady=(0, 6))

        # ── formula strip ────────────────────────────────────────────────
        fs = ctk.CTkFrame(inner, fg_color=("#fefce8", "#2d2a1a"), corner_radius=6)
        fs.pack(fill="x", pady=(0, 6))

        self._lbl_major = ctk.CTkLabel(
            fs,
            text="MAJOR   h_f  =  f  ×  (L / D)  ×  (v² / 2g)",
            font=ctk.CTkFont(size=11, family="Courier New"),
            text_color=("#78350f", "#fde68a"), anchor="w")
        self._lbl_major.pack(fill="x", padx=8, pady=(5, 1))

        self._lbl_minor = ctk.CTkLabel(
            fs,
            text="MINOR   h_m  =  K  ×  (v² / 2g)",
            font=ctk.CTkFont(size=11, family="Courier New"),
            text_color=("#6d28d9", "#a78bfa"), anchor="w")
        self._lbl_minor.pack(fill="x", padx=8, pady=(1, 5))

        # ── table header (fixed) ─────────────────────────────────────────
        hdr = ctk.CTkFrame(inner, fg_color="#1A2B4A", corner_radius=4)
        hdr.pack(fill="x", pady=(0, 1))
        for col, (name, w) in enumerate(zip(self._COLS, self._WIDTHS)):
            ctk.CTkLabel(
                hdr, text=name, font=ctk.CTkFont(size=11, weight="bold"),
                text_color="white", width=w, anchor="center", fg_color="transparent",
            ).pack(side="left", padx=1, pady=4)

        # ── scrollable table body ─────────────────────────────────────────
        self._body = ctk.CTkScrollableFrame(inner, fg_color="transparent")
        self._body.pack(fill="both", expand=True)
        self._row_count = 0

    # ── public API ────────────────────────────────────────────────────────

    def update_data(self, state_table, velocity_ms, friction_f, diameter_m, head_unit):
        """Populate the table from a completed calculation."""
        self._clear_rows()

        v2g = velocity_ms ** 2 / (2.0 * 9.81)

        self._vel_var.set(f"{velocity_ms:.4f} m/s")
        self._v2g_var.set(f"{v2g:.4f} m")
        self._f_var.set(f"{friction_f:.6f}")

        self._lbl_major.configure(
            text=f"MAJOR   h_f  =  {friction_f:.5f}  ×  (L / {diameter_m:.3f})  ×  {v2g:.4f}"
        )
        self._lbl_minor.configure(
            text=f"MINOR   h_m  =  K  ×  {v2g:.4f}"
        )

        df = state_table
        n  = len(df)
        total_major = 0.0
        total_minor = 0.0
        hu = head_unit

        for i in range(1, n):
            row   = df.iloc[i]
            L     = float(row["Segment_Length"])
            major = units.head_si_to(friction_f * (L / diameter_m) * v2g, hu)
            total_major += major

            k     = float(row["K_Factor"])
            ml_m  = float(row["Minor_Loss"]) if not _is_nan(row["Minor_Loss"]) else 0.0
            minor = units.head_si_to(ml_m, hu)
            total_minor += minor

            theta      = row["Deflection_Angle"]
            theta_str  = f"{theta:.1f}°" if not _is_nan(theta) and k > 0 else "—"
            k_str      = f"{k:.3f}"      if k > 0 else "—"
            minor_str  = f"{minor:.4f} {hu}" if k > 0 else "—"

            self._add_row([
                f"{i - 1}→{i}",
                f"{L:.2f}",
                f"{major:.4f} {hu}",
                theta_str,
                k_str,
                minor_str,
            ], is_total=False)

        self._add_row(
            ["Total", "", f"{total_major:.4f} {hu}", "", "", f"{total_minor:.4f} {hu}"],
            is_total=True,
        )

    def clear(self):
        """Reset to empty state (headers remain visible)."""
        self._clear_rows()
        self._vel_var.set("—")
        self._v2g_var.set("—")
        self._f_var.set("—")
        self._lbl_major.configure(text="MAJOR   h_f  =  f  ×  (L / D)  ×  (v² / 2g)")
        self._lbl_minor.configure(text="MINOR   h_m  =  K  ×  (v² / 2g)")

    # ── private helpers ───────────────────────────────────────────────────

    def _clear_rows(self):
        for w in self._body.winfo_children():
            w.destroy()
        self._row_count = 0

    def _add_row(self, values, is_total=False):
        r   = self._row_count
        bg  = ("gray90", "gray20") if r % 2 == 0 else ("gray94", "gray17")
        if is_total:
            bg = ("gray82", "gray28")

        row_frame = ctk.CTkFrame(self._body, fg_color=bg, corner_radius=0)
        row_frame.pack(fill="x", pady=(0, 1))

        for j, (val, w) in enumerate(zip(values, self._WIDTHS)):
            if j == 2 and not is_total and val != "—":
                color = ("#059669", "#34d399")   # major loss — green
            elif j == 5 and not is_total and val != "—":
                color = ("#7c3aed", "#a78bfa")   # minor loss — purple
            else:
                color = ("gray10", "gray90")

            ctk.CTkLabel(
                row_frame, text=str(val),
                font=ctk.CTkFont(size=14, weight="bold" if is_total else "normal"),
                width=w, anchor="e" if j > 0 else "w",
                text_color=color, fg_color="transparent",
            ).pack(side="left", padx=1)

        self._row_count += 1


# ---------------------------------------------------------------------------
# Calendar date picker
# ---------------------------------------------------------------------------

class _CalendarDialog(ctk.CTkToplevel):
    """Simple month-grid calendar date picker."""

    def __init__(self, master, initial_date=None, on_select=None):
        super().__init__(master)
        self.title("Pick a date")
        self.geometry("260x260")
        self.resizable(False, False)
        self.grab_set()
        self._on_select = on_select
        today = datetime.date.today()
        self._year  = initial_date.year  if initial_date else today.year
        self._month = initial_date.month if initial_date else today.month
        self._selected = initial_date
        self._build()
        self._draw()

    def _build(self):
        nav = ctk.CTkFrame(self, fg_color="transparent")
        nav.pack(fill="x", padx=8, pady=(8, 2))
        ctk.CTkButton(nav, text="◀", width=28, height=26,
                      command=self._prev).pack(side="left")
        self._lbl = ctk.CTkLabel(nav, text="", width=160,
                                  font=ctk.CTkFont(size=13, weight="bold"))
        self._lbl.pack(side="left", expand=True)
        ctk.CTkButton(nav, text="▶", width=28, height=26,
                      command=self._next).pack(side="right")

        day_row = ctk.CTkFrame(self, fg_color="transparent")
        day_row.pack(fill="x", padx=8)
        for d in ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"):
            ctk.CTkLabel(day_row, text=d, width=30,
                         font=ctk.CTkFont(size=11, weight="bold"),
                         text_color="gray60").pack(side="left", expand=True)

        self._grid_frame = ctk.CTkFrame(self, fg_color="transparent")
        self._grid_frame.pack(fill="both", expand=True, padx=8, pady=(2, 8))

    def _draw(self):
        import calendar
        for w in self._grid_frame.winfo_children():
            w.destroy()
        self._lbl.configure(
            text=datetime.date(self._year, self._month, 1).strftime("%B %Y"))
        for week in calendar.monthcalendar(self._year, self._month):
            row = ctk.CTkFrame(self._grid_frame, fg_color="transparent")
            row.pack(fill="x")
            for day in week:
                if day == 0:
                    ctk.CTkLabel(row, text="", width=30).pack(side="left", expand=True)
                else:
                    d = datetime.date(self._year, self._month, day)
                    is_sel = (d == self._selected)
                    ctk.CTkButton(
                        row, text=str(day), width=30, height=26,
                        fg_color=("#2563eb", "#1d4ed8") if is_sel else "transparent",
                        text_color="white" if is_sel else ("#111111", "#eeeeee"),
                        hover_color=("#dbeafe", "#1e3a5f"),
                        command=lambda dt=d: self._pick(dt),
                    ).pack(side="left", expand=True, padx=1, pady=1)

    def _prev(self):
        self._month -= 1
        if self._month == 0:
            self._month, self._year = 12, self._year - 1
        self._draw()

    def _next(self):
        self._month += 1
        if self._month == 13:
            self._month, self._year = 1, self._year + 1
        self._draw()

    def _pick(self, d):
        self._selected = d
        if self._on_select:
            self._on_select(d)
        self.destroy()


# ---------------------------------------------------------------------------
# Canvas-based summary table (SUMMARY FORECAST PUMPING)
# ---------------------------------------------------------------------------

class _SummaryCanvas(tk.Frame):
    """Multi-level-header summary table drawn on a tk.Canvas."""

    _RH   = 28   # data row height
    _HG   = 24   # group header row height
    _HSG  = 22   # sub-group header row height
    _HCN  = 22   # column-name row height

    # Column widths
    _W = dict(sump=100, act=68, top_mud=70, bot_mud=76, final=62,
              air=88, mud=80, kandas_air=78, kandas_lum=88)

    def __init__(self, master, **kwargs):
        super().__init__(master, bg="", **kwargs)
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self._c = tk.Canvas(self, highlightthickness=0)
        vsb = ttk.Scrollbar(self, orient="vertical",   command=self._c.yview)
        hsb = ttk.Scrollbar(self, orient="horizontal", command=self._c.xview)
        self._c.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self._c.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")

    def populate(self, sumps, initial_elevations, sim_results, on_sump_click=None):
        self._on_sump_click = on_sump_click
        c = self._c
        c.delete("all")
        if not sumps:
            return

        is_dark = ctk.get_appearance_mode() == "Dark"
        BG1  = "#1e40af" if is_dark else "#2563eb"  # group header
        BG2  = "#1e3a8a" if is_dark else "#4472C4"  # sub-group
        BG3  = "#1e3370" if is_dark else "#6890D0"  # column name
        ROW0 = "#1e1e1e" if is_dark else "#ffffff"
        ROW1 = "#2a2a2a" if is_dark else "#dce6f1"
        FG_H = "#ffffff"
        FG_D = "#e0e0e0" if is_dark else "#1a1a1a"
        FG_K = "#86efac" if is_dark else "#166534"   # Kandas Air highlight
        BD   = "#374151" if is_dark else "#9dc3e6"
        c.configure(bg=ROW0)

        scenario_names = list(sim_results.keys())
        W = self._W

        # Build ordered column list: key → (x_start, width)
        base_cols = [
            ("act",     W["act"]),
            ("top_mud", W["top_mud"]),
            ("bot_mud", W["bot_mud"]),
            ("final",   W["final"]),
            ("air",     W["air"]),
            ("mud",     W["mud"]),
        ]
        sc_cols = []
        for sc in scenario_names:
            sc_cols.append((f"{sc}_ka", W["kandas_air"]))
            sc_cols.append((f"{sc}_kl", W["kandas_lum"]))

        all_cols = [("sump", W["sump"])] + base_cols + sc_cols
        xs: dict[str, int] = {}
        x = 0
        for key, w in all_cols:
            xs[key] = x
            x += w
        total_w = x

        # Header row y positions
        y0 = 0
        y1 = y0 + self._HG
        y2 = y1 + self._HSG
        y3 = y2 + self._HCN
        y_data = y3

        def cell(x, y, w, h, txt, bg, fg, bold=False, anchor="c"):
            c.create_rectangle(x, y, x+w, y+h, fill=bg, outline=BD, width=1)
            font = ("Segoe UI", 11, "bold") if bold else ("Segoe UI", 11)
            tx = x + w//2 if anchor == "c" else x + 6
            anc = "center" if anchor == "c" else "w"
            c.create_text(tx, y + h//2, text=txt, fill=fg, font=font, anchor=anc)

        # Row 0 — "Sump" spanning all 3 header rows
        sump_w = W["sump"]
        cell(0, y0, sump_w, y_data - y0, "Sump", BG2, FG_H, bold=True)

        # "Aktual" group
        w_akt = sum(W[k] for k in ("act","top_mud","bot_mud","final","air","mud"))
        cell(xs["act"], y0, w_akt, self._HG, "Aktual", BG1, FG_H, bold=True)

        # "Forecast" group
        w_fc = len(scenario_names) * (W["kandas_air"] + W["kandas_lum"])
        if w_fc:
            cell(xs["act"] + w_akt, y0, w_fc, self._HG, "Forecast", BG1, FG_H, bold=True)

        # Row 1 — sub-groups
        w_elv = sum(W[k] for k in ("act","top_mud","bot_mud","final"))
        w_vol = W["air"] + W["mud"]
        cell(xs["act"],          y1, w_elv, self._HSG, "Elv",              BG2, FG_H, bold=True)
        cell(xs["air"],          y1, w_vol, self._HSG, "Volume (Pumping)", BG2, FG_H, bold=True)
        x_sc = xs["act"] + w_akt
        w_sc = W["kandas_air"] + W["kandas_lum"]
        for sc in scenario_names:
            cell(x_sc, y1, w_sc, self._HSG, sc, BG2, FG_H, bold=True)
            x_sc += w_sc

        # Row 2 — column names
        for key, lbl in [
            ("act","Act"), ("top_mud","Top Mud"), ("bot_mud","Bottom Mud"),
            ("final","Final"), ("air","Water (m³)"), ("mud","Mud (m³)"),
        ]:
            cell(xs[key], y2, W[key], self._HCN, lbl, BG3, FG_H)
        for sc in scenario_names:
            cell(xs[f"{sc}_ka"], y2, W["kandas_air"], self._HCN, "Water", BG3, FG_H)
            cell(xs[f"{sc}_kl"], y2, W["kandas_lum"], self._HCN, "Mud",   BG3, FG_H)

        # Data rows
        for ri, sump in enumerate(sumps):
            bg = ROW1 if ri % 2 == 0 else ROW0
            y  = y_data + ri * self._RH

            tag = f"row_{ri}"
            row_rect = c.create_rectangle(0, y, total_w, y + self._RH,
                                          fill="", outline="", tags=tag)
            if on_sump_click:
                sn = sump.name
                c.tag_bind(tag, "<Button-1>", lambda e, n=sn: on_sump_click(n))
                c.tag_bind(tag, "<Enter>",
                           lambda e, t=tag: c.itemconfig(t, fill="#3b82f680"))
                c.tag_bind(tag, "<Leave>",
                           lambda e, t=tag: c.itemconfig(t, fill=""))

            cell(xs["sump"], y, W["sump"], self._RH, sump.name, bg, FG_D, bold=True, anchor="w")

            init_elv  = initial_elevations.get(sump.name, sump.top_mud_m)
            v_init    = max(0.0, poly_eval(sump.poly_vol_coefs, init_elv))
            v_top_mud = max(0.0, poly_eval(sump.poly_vol_coefs, sump.top_mud_m))
            v_bot_mud = max(0.0, poly_eval(sump.poly_vol_coefs, sump.bottom_mud_m))
            water_vol = max(0.0, v_init - v_top_mud)
            mud_vol   = max(0.0, v_top_mud - v_bot_mud)

            for key, val in [
                ("act",     f"{init_elv:.3f}"),
                ("top_mud", f"{sump.top_mud_m:.2f}"),
                ("bot_mud", f"{sump.bottom_mud_m:.1f}"),
                ("final",   f"{sump.final_elv_m:.1f}"),
                ("air",     f"{water_vol:,.1f}"),
                ("mud",     f"{mud_vol:,.1f}"),
            ]:
                cell(xs[key], y, W[key], self._RH, val, bg, FG_D)

            for sc in scenario_names:
                days = sim_results.get(sc, {}).get(sump.name, [])
                ka = next((d for d in days if d.kandas), None)
                kl = next((d for d in days if d.kandas_lumpur), None)
                ka_str = ka.date.strftime("%d %b") if ka else "—"
                kl_str = kl.date.strftime("%d %b") if kl else "—"
                cell(xs[f"{sc}_ka"], y, W["kandas_air"], self._RH, ka_str, bg, FG_K if ka else FG_D)
                cell(xs[f"{sc}_kl"], y, W["kandas_lum"], self._RH, kl_str, bg, FG_D)

        total_h = y_data + len(sumps) * self._RH
        c.configure(scrollregion=(0, 0, total_w, total_h))

    def clear(self):
        """Wipe the canvas back to an empty state."""
        self._c.delete("all")
        self._c.configure(scrollregion=(0, 0, 0, 0))


# ---------------------------------------------------------------------------
# Pump-simulation dialogs
# ---------------------------------------------------------------------------

class _SumpDialog(ctk.CTkToplevel):
    """Modal dialog to add or edit a sump with polynomial constants."""

    def __init__(self, master, on_save, sump: SumpConfig = None):
        super().__init__(master)
        self.title("Edit sump" if sump else "Add sump")
        self.geometry("480x620")
        self.resizable(False, True)
        self.grab_set()
        self._on_save = on_save
        self._sump = sump
        self._build()
        if sump:
            self._prefill(sump)

    def _build(self):
        sf = ctk.CTkScrollableFrame(self)
        sf.pack(fill="both", expand=True, padx=12, pady=12)
        sf.grid_columnconfigure(1, weight=1)

        def _row(r, label, placeholder=""):
            ctk.CTkLabel(sf, text=label, anchor="w").grid(
                row=r, column=0, sticky="w", pady=3, padx=(0, 8))
            e = ctk.CTkEntry(sf, placeholder_text=placeholder)
            e.grid(row=r, column=1, sticky="ew", pady=3)
            return e

        self._name       = _row(0, "Name:", "e.g. Sump A")
        self._catchment  = _row(1, "Catchment (Ha):", "e.g. 12.4")
        self._top_mud    = _row(2, "Top mud elv (m):", "e.g. 52.00")
        self._bot_mud    = _row(3, "Bottom mud elv (m):", "e.g. 50.00")
        self._final_elv  = _row(4, "Final elv (m):", "e.g. 49.50")

        ctk.CTkLabel(sf, text="V(h) polynomial — V = A0 + A1·h + … + A6·h⁶",
                     font=ctk.CTkFont(size=11), text_color="gray60").grid(
            row=5, column=0, columnspan=2, sticky="w", pady=(10, 2))
        self._vol_coefs = [_row(6 + i, f"A{i}:", "0.0") for i in range(7)]

        ctk.CTkLabel(sf, text="h(V) polynomial — h = B0 + B1·V + … + B6·V⁶",
                     font=ctk.CTkFont(size=11), text_color="gray60").grid(
            row=13, column=0, columnspan=2, sticky="w", pady=(10, 2))
        self._h_coefs = [_row(14 + i, f"B{i}:", "0.0") for i in range(7)]

        ctk.CTkButton(self, text="Save sump", command=self._save).pack(
            fill="x", padx=12, pady=8)

    def _prefill(self, s: SumpConfig):
        def _set(e, v): e.delete(0, "end"); e.insert(0, str(v))
        _set(self._name, s.name)
        _set(self._catchment, s.catchment_ha)
        _set(self._top_mud, s.top_mud_m)
        _set(self._bot_mud, s.bottom_mud_m)
        _set(self._final_elv, s.final_elv_m)
        for e, v in zip(self._vol_coefs, s.poly_vol_coefs):
            _set(e, v)
        for e, v in zip(self._h_coefs, s.poly_h_coefs):
            _set(e, v)

    def _save(self):
        try:
            name = self._name.get().strip()
            if not name:
                raise ValueError("Name is required.")
            sump = SumpConfig(
                name=name,
                catchment_ha=float(self._catchment.get()),
                top_mud_m=float(self._top_mud.get()),
                bottom_mud_m=float(self._bot_mud.get()),
                final_elv_m=float(self._final_elv.get()),
                poly_vol_coefs=[float(e.get() or "0") for e in self._vol_coefs],
                poly_h_coefs=[float(e.get() or "0") for e in self._h_coefs],
            )
        except ValueError as exc:
            messagebox.showerror("Invalid input", str(exc), parent=self)
            return
        self._on_save(sump)
        self.destroy()


class _PumpDialog(ctk.CTkToplevel):
    """Modal dialog to add or edit a pump."""

    def __init__(self, master, sump_names, on_save, pump: PumpConfig = None,
                 schedule_pump_ids: list = None,
                 preset_pump_id: str = None, preset_sump: str = None):
        super().__init__(master)
        self.title("Edit pump" if pump else "Add pump")
        self.geometry("420x500")
        self.resizable(False, False)
        self.grab_set()
        self._sump_names = sump_names
        self._on_save = on_save
        self._pump = pump
        self._schedule_ids = schedule_pump_ids or []
        self._build()
        if pump:
            self._prefill(pump)
        else:
            if preset_pump_id:
                if isinstance(self._pump_id, ctk.CTkComboBox):
                    self._pump_id.set(preset_pump_id)
                else:
                    self._pump_id.delete(0, "end")
                    self._pump_id.insert(0, preset_pump_id)
            if preset_sump and preset_sump in sump_names:
                self._sump_combo.set(preset_sump)

    def _build(self):
        f = ctk.CTkFrame(self, fg_color="transparent")
        f.pack(fill="both", expand=True, padx=12, pady=12)
        f.grid_columnconfigure(1, weight=1)

        def _row(r, label, placeholder=""):
            ctk.CTkLabel(f, text=label, anchor="w").grid(
                row=r, column=0, sticky="w", pady=4, padx=(0, 8))
            e = ctk.CTkEntry(f, placeholder_text=placeholder)
            e.grid(row=r, column=1, sticky="ew", pady=4)
            return e

        # Pump ID: combobox if schedule loaded, else free-text entry
        ctk.CTkLabel(f, text="Pump ID:", anchor="w").grid(
            row=0, column=0, sticky="w", pady=4, padx=(0, 8))
        if self._schedule_ids:
            self._pump_id = ctk.CTkComboBox(f, values=self._schedule_ids)
            self._pump_id.set(self._schedule_ids[0])
            hint = ctk.CTkLabel(f, text="from schedule",
                                 font=ctk.CTkFont(size=10), text_color="gray60")
            hint.grid(row=0, column=2, sticky="w", padx=(4, 0))
        else:
            self._pump_id = ctk.CTkEntry(f, placeholder_text="e.g. WP02")
        self._pump_id.grid(row=0, column=1, sticky="ew", pady=4)

        self._plan_hrs   = _row(1, "Plan hours/day:", "e.g. 20")
        self._plan_debit = _row(2, "Plan debit (m³/h):", "e.g. 350")

        ctk.CTkLabel(f, text="Assigned sump:", anchor="w").grid(
            row=3, column=0, sticky="w", pady=4, padx=(0, 8))
        self._sump_combo = ctk.CTkComboBox(f, values=self._sump_names)
        self._sump_combo.set(self._sump_names[0] if self._sump_names else "")
        self._sump_combo.grid(row=3, column=1, sticky="ew", pady=4)

        # Pump type
        ctk.CTkLabel(f, text="Pump type:", anchor="w").grid(
            row=4, column=0, sticky="w", pady=4, padx=(0, 8))
        self._pump_type_var = tk.StringVar(value="water")
        type_frame = ctk.CTkFrame(f, fg_color="transparent")
        type_frame.grid(row=4, column=1, sticky="w", pady=4)
        ctk.CTkRadioButton(type_frame, text="Water pump", variable=self._pump_type_var,
                           value="water", command=self._toggle_pump_type).pack(side="left", padx=(0, 12))
        ctk.CTkRadioButton(type_frame, text="Slurry pump", variable=self._pump_type_var,
                           value="slurry", command=self._toggle_pump_type).pack(side="left")

        # Slurry fields (shown only for slurry)
        self._slurry_lbl = ctk.CTkLabel(f, text="Water % in slurry:", anchor="w")
        self._slurry_lbl.grid(row=5, column=0, sticky="w", pady=4, padx=(0, 8))
        self._slurry_pct = ctk.CTkEntry(f, placeholder_text="e.g. 40")
        self._slurry_pct.insert(0, "40")
        self._slurry_pct.grid(row=5, column=1, sticky="ew", pady=4)
        self._slurry_lbl.grid_remove()
        self._slurry_pct.grid_remove()

        self._restart_lbl = ctk.CTkLabel(f, text="Restart threshold (m³):", anchor="w")
        self._restart_lbl.grid(row=6, column=0, sticky="w", pady=4, padx=(0, 8))
        self._restart_threshold = ctk.CTkEntry(f, placeholder_text="e.g. 1000")
        self._restart_threshold.insert(0, "1000")
        self._restart_threshold.grid(row=6, column=1, sticky="ew", pady=4)
        self._restart_lbl.grid_remove()
        self._restart_threshold.grid_remove()

        self._is_transfer = ctk.CTkCheckBox(f, text="Transfer pump (pumps to another sump)",
                                             command=self._toggle_transfer)
        self._is_transfer.grid(row=7, column=0, columnspan=2, sticky="w", pady=4)

        ctk.CTkLabel(f, text="Transfer to sump:", anchor="w").grid(
            row=8, column=0, sticky="w", pady=4, padx=(0, 8))
        self._transfer_to = ctk.CTkComboBox(f, values=self._sump_names, state="disabled")
        self._transfer_to.grid(row=8, column=1, sticky="ew", pady=4)

        # Active date range
        ctk.CTkLabel(f, text="Active start:", anchor="w").grid(
            row=9, column=0, sticky="w", pady=4, padx=(0, 8))
        r8 = ctk.CTkFrame(f, fg_color="transparent")
        r8.grid(row=9, column=1, sticky="ew", pady=4)
        r8.grid_columnconfigure(0, weight=1)
        self._active_start = ctk.CTkEntry(r8, placeholder_text="blank = sim start")
        self._active_start.grid(row=0, column=0, sticky="ew")
        ctk.CTkButton(r8, text="📅", width=28, height=26,
                      command=lambda: self._pick_date(self._active_start)).grid(
            row=0, column=1, padx=(4, 0))

        ctk.CTkLabel(f, text="Active end:", anchor="w").grid(
            row=10, column=0, sticky="w", pady=4, padx=(0, 8))
        r9 = ctk.CTkFrame(f, fg_color="transparent")
        r9.grid(row=10, column=1, sticky="ew", pady=4)
        r9.grid_columnconfigure(0, weight=1)
        self._active_end = ctk.CTkEntry(r9, placeholder_text="blank = until kandas")
        self._active_end.grid(row=0, column=0, sticky="ew")
        ctk.CTkButton(r9, text="📅", width=28, height=26,
                      command=lambda: self._pick_date(self._active_end)).grid(
            row=0, column=1, padx=(4, 0))

        ctk.CTkButton(self, text="Save pump", command=self._save).pack(
            fill="x", padx=12, pady=8)

    def _pick_date(self, entry: ctk.CTkEntry):
        raw = entry.get().strip()
        try:
            initial = datetime.date.fromisoformat(raw)
        except ValueError:
            initial = None
        def _on_select(d):
            entry.delete(0, "end")
            entry.insert(0, d.isoformat())
        _CalendarDialog(self, initial_date=initial, on_select=_on_select)

    def _toggle_pump_type(self):
        if self._pump_type_var.get() == "slurry":
            self._slurry_lbl.grid()
            self._slurry_pct.grid()
            self._restart_lbl.grid()
            self._restart_threshold.grid()
        else:
            self._slurry_lbl.grid_remove()
            self._slurry_pct.grid_remove()
            self._restart_lbl.grid_remove()
            self._restart_threshold.grid_remove()

    def _prefill(self, p: PumpConfig):
        def _set(e, v): e.delete(0, "end"); e.insert(0, str(v))
        _set(self._pump_id, p.pump_id)
        _set(self._plan_hrs, p.plan_hours)
        _set(self._plan_debit, p.plan_debit_m3h)
        self._sump_combo.set(p.sump_name)
        self._pump_type_var.set(p.pump_type)
        _set(self._slurry_pct, p.slurry_water_pct)
        _set(self._restart_threshold, p.restart_threshold_m3)
        self._toggle_pump_type()
        if p.is_transfer:
            self._is_transfer.select()
            self._transfer_to.configure(state="normal")
            self._transfer_to.set(p.transfer_to_sump)
        if p.active_start:
            _set(self._active_start, p.active_start.isoformat())
        if p.active_end:
            _set(self._active_end, p.active_end.isoformat())

    def _toggle_transfer(self):
        state = "normal" if self._is_transfer.get() else "disabled"
        self._transfer_to.configure(state=state)

    def _save(self):
        def _parse_date(e):
            raw = e.get().strip()
            if not raw:
                return None
            try:
                return datetime.date.fromisoformat(raw)
            except ValueError:
                raise ValueError(f"Invalid date '{raw}'. Use YYYY-MM-DD.")
        try:
            is_slurry = self._pump_type_var.get() == "slurry"
            slurry_pct = float(self._slurry_pct.get() or "40") if is_slurry else 40.0
            restart_thr = float(self._restart_threshold.get() or "1000") if is_slurry else 1000.0
            pump = PumpConfig(
                pump_id=self._pump_id.get().strip() or "P-??",
                sump_name=self._sump_combo.get(),
                plan_hours=float(self._plan_hrs.get()),
                plan_debit_m3h=float(self._plan_debit.get()),
                is_transfer=bool(self._is_transfer.get()),
                transfer_to_sump=self._transfer_to.get() if self._is_transfer.get() else "",
                pump_type=self._pump_type_var.get(),
                slurry_water_pct=slurry_pct,
                restart_threshold_m3=restart_thr,
                active_start=_parse_date(self._active_start),
                active_end=_parse_date(self._active_end),
            )
        except ValueError as exc:
            messagebox.showerror("Invalid input", str(exc), parent=self)
            return
        self._on_save(pump)
        self.destroy()


class _WeatherRowDialog(ctk.CTkToplevel):
    """Modal dialog to manually add one weather day."""

    def __init__(self, master, on_save):
        super().__init__(master)
        self.title("Add weather day")
        self.geometry("320x200")
        self.resizable(False, False)
        self.grab_set()
        self._on_save = on_save
        self._build()

    def _build(self):
        f = ctk.CTkFrame(self, fg_color="transparent")
        f.pack(fill="both", expand=True, padx=12, pady=12)
        f.grid_columnconfigure(1, weight=1)

        def _row(r, label, placeholder=""):
            ctk.CTkLabel(f, text=label, anchor="w").grid(
                row=r, column=0, sticky="w", pady=4, padx=(0, 8))
            e = ctk.CTkEntry(f, placeholder_text=placeholder)
            e.grid(row=r, column=1, sticky="ew", pady=4)
            return e

        self._date      = _row(0, "Date:", "YYYY-MM-DD")
        self._rain_hrs  = _row(1, "Rain hours:", "e.g. 6")
        self._intensity = _row(2, "Intensity (mm):", "e.g. 42")

        ctk.CTkButton(self, text="Add", command=self._save).pack(
            fill="x", padx=12, pady=8)

    def _save(self):
        try:
            d = datetime.date.fromisoformat(self._date.get().strip())
            wd = WeatherDay(
                date=d,
                rain_hours=float(self._rain_hrs.get()),
                intensity_mm=float(self._intensity.get()),
            )
        except ValueError as exc:
            messagebox.showerror("Invalid input", str(exc), parent=self)
            return
        self._on_save(wd)
        self.destroy()


# ---------------------------------------------------------------------------
# Pump simulation tab
# ---------------------------------------------------------------------------

class PumpSimulationTab(ctk.CTkFrame):
    """Pump simulation tab — sumps, pumps, weather scenarios, forecast output."""

    _DEFAULT_SCENARIOS = ["SPO R1", "AccuWeather", "BMKG", "Kering"]

    def __init__(self, master, **kwargs):
        super().__init__(master, fg_color="transparent", **kwargs)
        self._sumps: list[SumpConfig] = []
        self._pumps: list[PumpConfig] = []
        self._weather: dict[str, list[WeatherDay]] = {s: [] for s in self._DEFAULT_SCENARIOS}
        # maintenance_schedule: {pump_id: {date: maintenance_hours}}
        self._maintenance_schedule: dict[str, dict] = {}
        self._schedule_pump_ids: list[str] = []   # ordered IDs from last import
        self._schedule_label_text: str = ""        # shown in Pumps panel
        self._active_scenario: str = self._DEFAULT_SCENARIOS[0]
        self._sim_results: dict = {}
        self._last_init_elvs: dict = {}
        self._detail_sump_var: str = ""
        self._detail_scenario_var: str = ""
        self._detail_tv = None   # reference to current detail treeview
        self._ac_win: tk.Toplevel | None = None
        self._ac_lb:  tk.Listbox  | None = None
        self._autosave_cb = None  # set by App after construction

        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, minsize=520)
        self.grid_columnconfigure(1, weight=1)

        self._build_left_panel()
        self._build_right_panel()

    # ── Reset (New Session) ───────────────────────────────────────────────

    def reset(self):
        """Clear all state back to blank — called by App._new_session()."""
        # Data
        self._sumps.clear()
        self._pumps.clear()
        self._weather = {s: [] for s in self._DEFAULT_SCENARIOS}
        self._maintenance_schedule.clear()
        self._schedule_pump_ids.clear()
        self._sim_results.clear()
        self._last_init_elvs.clear()
        self._active_scenario = self._DEFAULT_SCENARIOS[0]

        # Sump / weather treeviews
        for tv in (self._sumps_tv, self._weather_tv):
            for item in tv.get_children():
                tv.delete(item)

        # Chip display
        self._refresh_pumps_by_sump()

        # Schedule label
        self._schedule_lbl.configure(text="No schedule loaded.")

        # Simulation period entries
        if hasattr(self, "_start_date_entry"):
            self._start_date_entry.delete(0, "end")
        if hasattr(self, "_sim_end_entry"):
            self._sim_end_entry.delete(0, "end")

        # "Last run" indicator
        if hasattr(self, "_last_run_lbl"):
            self._last_run_lbl.configure(text="")

        # Initial elevation entries
        for e in self._init_elv_entries.values():
            try:
                e.delete(0, "end")
            except Exception:
                pass

        # Summary forecast canvas + title
        if hasattr(self, "_summary_canvas"):
            self._summary_canvas.clear()
        if hasattr(self, "_forecast_title"):
            self._forecast_title.configure(text="Summary forecast pumping")

        # Detail view dropdowns
        if hasattr(self, "_detail_sump_cb"):
            self._detail_sump_cb.configure(values=[])
            self._detail_sump_cb.set("")
        if hasattr(self, "_detail_scenario_cb"):
            self._detail_scenario_cb.configure(values=[])
            self._detail_scenario_cb.set("")

        # Detail period entries
        if hasattr(self, "_detail_period_start"):
            self._detail_period_start.delete(0, "end")
        if hasattr(self, "_detail_period_end"):
            self._detail_period_end.delete(0, "end")

        # Detail table — destroy all children and restore placeholder
        self._detail_tv = None
        if hasattr(self, "_detail_tv_frame"):
            for w in self._detail_tv_frame.winfo_children():
                try:
                    w.destroy()
                except Exception:
                    pass
            ctk.CTkLabel(self._detail_tv_frame,
                         text="Run a simulation to see results here.",
                         text_color="gray60").grid(row=0, column=0)

    # ── Session serialization ─────────────────────────────────────────────

    def serialize(self) -> dict:
        """Return all state as a JSON-compatible dict."""
        def _date(d):
            return d.isoformat() if d else None

        init_elvs = {}
        for name, entry in self._init_elv_entries.items():
            try:
                v = entry.get().strip()
                if v:
                    init_elvs[name] = float(v)
            except Exception:
                pass

        sim_out = {}
        for sc, sump_dict in self._sim_results.items():
            sim_out[sc] = {}
            for sname, days in sump_dict.items():
                sim_out[sc][sname] = [
                    {"date": _date(d.date),
                     "elevation": d.elevation,
                     "volume": d.volume,
                     "mud_volume": d.mud_volume,
                     "inflow_m3": d.inflow_m3,
                     "outflow_m3": d.outflow_m3,
                     "mud_outflow_m3": d.mud_outflow_m3,
                     "kandas": d.kandas,
                     "kandas_lumpur": d.kandas_lumpur,
                     "adjusted_hours": d.adjusted_hours,
                     "pump_ewh": d.pump_ewh}
                    for d in days
                ]

        return {
            "version": 1,
            "sumps": [
                {"name": s.name, "catchment_ha": s.catchment_ha,
                 "top_mud_m": s.top_mud_m, "bottom_mud_m": s.bottom_mud_m,
                 "final_elv_m": s.final_elv_m,
                 "poly_vol_coefs": list(s.poly_vol_coefs),
                 "poly_h_coefs":   list(s.poly_h_coefs)}
                for s in self._sumps
            ],
            "pumps": [
                {"pump_id": p.pump_id, "sump_name": p.sump_name,
                 "plan_hours": p.plan_hours, "plan_debit_m3h": p.plan_debit_m3h,
                 "pump_type": p.pump_type, "is_transfer": p.is_transfer,
                 "transfer_to_sump": p.transfer_to_sump,
                 "slurry_water_pct": p.slurry_water_pct,
                 "restart_threshold_m3": p.restart_threshold_m3,
                 "active_start": _date(p.active_start),
                 "active_end":   _date(p.active_end)}
                for p in self._pumps
            ],
            "weather": {
                sc: [{"date": _date(w.date), "rain_hours": w.rain_hours,
                      "intensity_mm": w.intensity_mm}
                     for w in days]
                for sc, days in self._weather.items()
            },
            "schedule_pump_ids": list(self._schedule_pump_ids),
            "schedule_label": (self._schedule_lbl.cget("text")
                               if hasattr(self, "_schedule_lbl") else ""),
            "start_date": (self._start_date_entry.get()
                           if hasattr(self, "_start_date_entry") else ""),
            "end_date":   (self._sim_end_entry.get()
                           if hasattr(self, "_sim_end_entry") else ""),
            "initial_elevations": init_elvs,
            "last_init_elvs": dict(self._last_init_elvs),
            "active_scenario": self._active_scenario,
            "sim_results": sim_out,
        }

    def deserialize(self, data: dict):
        """Restore all state from a serialized dict (produced by serialize())."""
        import datetime as _dt

        def _d(s):
            return _dt.date.fromisoformat(s) if s else None

        # ── data structures ──────────────────────────────────────────────
        self._sumps.clear()
        for sd in data.get("sumps", []):
            self._sumps.append(SumpConfig(
                name=sd["name"], catchment_ha=sd["catchment_ha"],
                top_mud_m=sd["top_mud_m"], bottom_mud_m=sd["bottom_mud_m"],
                final_elv_m=sd["final_elv_m"],
                poly_vol_coefs=sd.get("poly_vol_coefs", []),
                poly_h_coefs=sd.get("poly_h_coefs", []),
            ))

        self._pumps.clear()
        for pd in data.get("pumps", []):
            self._pumps.append(PumpConfig(
                pump_id=pd["pump_id"], sump_name=pd["sump_name"],
                plan_hours=pd.get("plan_hours", pd.get("plan_hrs_day", 22.0)),
                plan_debit_m3h=pd["plan_debit_m3h"],
                pump_type=pd.get("pump_type", "water"),
                is_transfer=pd.get("is_transfer", False),
                transfer_to_sump=pd.get("transfer_to_sump", pd.get("transfer_to", "")),
                slurry_water_pct=pd.get("slurry_water_pct", 40.0),
                restart_threshold_m3=pd.get("restart_threshold_m3", 1000.0),
                active_start=_d(pd.get("active_start")),
                active_end=_d(pd.get("active_end")),
            ))

        self._weather = {s: [] for s in self._DEFAULT_SCENARIOS}
        for sc, days in data.get("weather", {}).items():
            if sc in self._weather:
                self._weather[sc] = [
                    WeatherDay(date=_d(w["date"]),
                               rain_hours=w["rain_hours"],
                               intensity_mm=w["intensity_mm"])
                    for w in days
                ]

        self._schedule_pump_ids = list(data.get("schedule_pump_ids", []))
        self._last_init_elvs    = dict(data.get("last_init_elvs", {}))

        sim_raw = data.get("sim_results", {})
        self._sim_results.clear()
        for sc, sump_dict in sim_raw.items():
            self._sim_results[sc] = {}
            for sname, days in sump_dict.items():
                self._sim_results[sc][sname] = [
                    DayResult(
                        date=_d(d["date"]),
                        elevation=d.get("elevation", 0.0),
                        volume=d.get("volume", d.get("remain_water", 0.0)),
                        mud_volume=d.get("mud_volume", d.get("remain_mud", 0.0)),
                        inflow_m3=d.get("inflow_m3", d.get("water_in", 0.0)),
                        outflow_m3=d.get("outflow_m3", d.get("pump_out_water", 0.0)),
                        mud_outflow_m3=d.get("mud_outflow_m3", d.get("mud_in", 0.0)),
                        kandas=d.get("kandas", False),
                        kandas_lumpur=d.get("kandas_lumpur", False),
                        adjusted_hours=d.get("adjusted_hours"),
                        pump_ewh=d.get("pump_ewh", {}),
                    )
                    for d in days
                ]

        # ── UI refresh ───────────────────────────────────────────────────
        # Sump treeview
        for item in self._sumps_tv.get_children():
            self._sumps_tv.delete(item)
        for s in self._sumps:
            self._sumps_tv.insert("", "end",
                values=(s.name, s.catchment_ha, s.top_mud_m, s.bottom_mud_m, s.final_elv_m))

        self._rebuild_init_elv_entries()
        self._refresh_pumps_by_sump()

        # Schedule label
        lbl = data.get("schedule_label", "")
        if hasattr(self, "_schedule_lbl"):
            if lbl and lbl != "No schedule loaded.":
                self._schedule_lbl.configure(text=lbl, text_color=("gray30", "gray80"))
            else:
                self._schedule_lbl.configure(text="No schedule loaded.",
                                             text_color=("gray50", "gray60"))

        # Weather
        sc_active = data.get("active_scenario", self._DEFAULT_SCENARIOS[0])
        self._active_scenario = sc_active
        if hasattr(self, "_scenario_seg"):
            self._scenario_seg.set(sc_active)
        self._refresh_weather_table()

        # Dates
        if hasattr(self, "_start_date_entry"):
            self._start_date_entry.delete(0, "end")
            sd = data.get("start_date", "")
            if sd:
                self._start_date_entry.insert(0, sd)
        if hasattr(self, "_sim_end_entry"):
            self._sim_end_entry.delete(0, "end")
            ed = data.get("end_date", "")
            if ed:
                self._sim_end_entry.insert(0, ed)

        # Initial elevations
        init_elvs = data.get("initial_elevations", {})
        for name, val in init_elvs.items():
            if name in self._init_elv_entries:
                e = self._init_elv_entries[name]
                e.delete(0, "end")
                e.insert(0, str(val))

        # Sim results → canvas + selectors
        if self._sim_results:
            active_sumps = [s for s in self._sumps
                            if any(s.name in sd for sd in self._sim_results.values())]
            if not active_sumps:
                active_sumps = self._sumps
            self._summary_canvas.populate(
                active_sumps, self._last_init_elvs, self._sim_results,
                on_sump_click=self.show_detail_for_sump)
            self._after_simulation(active_sumps)

    # ── layout ───────────────────────────────────────────────────────────

    # SUMPLEX colours
    _C_NAVY  = "#1A2B4A"
    _C_TEAL  = "#00BDB0"
    _C_SLATE = "#4A7FB5"
    _C_PANEL = "#F5F7FA"

    def _make_card(self, parent, title: str) -> ctk.CTkFrame:
        """Return a white card frame with a small uppercase title, packed into parent."""
        card = ctk.CTkFrame(parent, fg_color=("white", "#242424"),
                            corner_radius=8, border_width=1,
                            border_color=("gray85", "gray30"))
        card.pack(fill="x", padx=8, pady=(0, 8))
        ctk.CTkLabel(card, text=title,
                     font=ctk.CTkFont(size=10, weight="bold"),
                     text_color=self._C_NAVY).pack(anchor="w", padx=10, pady=(8, 2))
        return card

    def _outline_btn(self, parent, text, command, width=60, height=24,
                     danger=False) -> ctk.CTkButton:
        """Small outlined button — secondary action style."""
        tc = "#C0392B" if danger else (self._C_NAVY, "white")
        bc = "#C0392B" if danger else ("gray65", "gray50")
        return ctk.CTkButton(
            parent, text=text, width=width, height=height,
            fg_color="transparent", border_width=1,
            border_color=bc, text_color=tc,
            hover_color=("gray90", "gray35"),
            command=command)

    def _build_left_panel(self):
        outer = ctk.CTkFrame(self, fg_color=self._C_PANEL, corner_radius=0,
                             border_width=0)
        outer.grid(row=0, column=0, sticky="nsew")
        # Right-edge separator
        tk.Frame(outer, bg="#D1D9E6", width=1).place(relx=1.0, rely=0,
                                                      anchor="ne", relheight=1.0)
        outer.grid_rowconfigure(0, weight=1)
        outer.grid_columnconfigure(0, weight=1)

        scroll = ctk.CTkScrollableFrame(outer, fg_color="transparent",
                                        corner_radius=0)
        scroll.grid(row=0, column=0, sticky="nsew")
        scroll.grid_columnconfigure(0, weight=1)

        # Top spacer
        ctk.CTkFrame(scroll, height=8, fg_color="transparent").pack()

        self._build_sumps_card(scroll)
        self._build_pumps_by_sump_card(scroll)
        self._build_weather_card(scroll)

    def _build_sumps_card(self, parent):
        card = self._make_card(parent, "SUMP DATA")

        btn_row = ctk.CTkFrame(card, fg_color="transparent")
        btn_row.pack(fill="x", padx=10, pady=(2, 6))
        self._outline_btn(btn_row, "⬆ Import", self._import_sumps, width=68).pack(side="left")
        self._outline_btn(btn_row, "✏ Edit",   self._edit_sump,    width=55).pack(side="left", padx=(4, 0))
        self._outline_btn(btn_row, "🗑",        self._delete_sump,  width=30, danger=True).pack(side="left", padx=(4, 0))
        ctk.CTkButton(btn_row, text="+ Add", width=55, height=24,
                      fg_color=self._C_NAVY, hover_color="#0F1E35", text_color="white",
                      command=self._add_sump).pack(side="right")

        tv_wrap = tk.Frame(card, bg="")
        tv_wrap.pack(fill="x", padx=10, pady=(0, 10))
        tv_wrap.grid_rowconfigure(0, weight=1)
        tv_wrap.grid_columnconfigure(0, weight=1)

        s_name = "SimLeft.Treeview"
        self._style_treeview(s_name)
        cols = ("Name", "Ctch (Ha)", "Top (m)", "Bot (m)", "Final (m)")
        self._sumps_tv = ttk.Treeview(tv_wrap, columns=cols, show="headings",
                                       height=4, style=s_name)
        for col, w in zip(cols, (68, 55, 58, 58, 52)):
            self._sumps_tv.heading(col, text=col)
            self._sumps_tv.column(col, width=w,
                                   anchor="w" if col == cols[0] else "center",
                                   minwidth=40, stretch=True)
        vsb = ttk.Scrollbar(tv_wrap, orient="vertical", command=self._sumps_tv.yview)
        self._sumps_tv.configure(yscrollcommand=vsb.set)
        self._sumps_tv.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")

        # Initial elevations — compact 2-col grid below treeview
        ctk.CTkFrame(card, height=1, fg_color=("gray85", "gray35"),
                     corner_radius=0).pack(fill="x", padx=10, pady=(4, 0))
        ctk.CTkLabel(card, text="INITIAL ELEVATION (mdpl)",
                     font=ctk.CTkFont(size=9, weight="bold"),
                     text_color=("gray50", "gray60")).pack(anchor="w", padx=10, pady=(4, 2))
        self._init_elv_frame = ctk.CTkFrame(card, fg_color="transparent")
        self._init_elv_frame.pack(fill="x", padx=10, pady=(0, 10))
        self._init_elv_entries: dict[str, ctk.CTkEntry] = {}

    def _build_pumps_by_sump_card(self, parent):
        card = self._make_card(parent, "PUMPS BY SUMP")

        # Schedule row
        sched_row = ctk.CTkFrame(card, fg_color="transparent")
        sched_row.pack(fill="x", padx=10, pady=(2, 6))
        self._schedule_lbl = ctk.CTkLabel(
            sched_row, text="No schedule loaded.",
            font=ctk.CTkFont(size=10), text_color="gray60", anchor="w")
        self._schedule_lbl.pack(side="left", fill="x", expand=True)
        ctk.CTkButton(sched_row, text="📋 Schedule", width=90, height=24,
                      fg_color="transparent", border_width=1,
                      border_color=self._C_SLATE, text_color=self._C_SLATE,
                      hover_color=("gray92", "gray35"),
                      command=self._import_maintenance_schedule).pack(side="right")

        # Chip area (rebuilt by _refresh_pumps_by_sump)
        self._pbs_chips_frame = ctk.CTkFrame(card, fg_color="transparent")
        self._pbs_chips_frame.pack(fill="x", padx=10, pady=(0, 8))
        self._pbs_chips_frame.grid_columnconfigure(0, weight=1)
        self._pump_add_entries: dict[str, ctk.CTkEntry] = {}
        self._refresh_pumps_by_sump()

    # ── Pump entry autocomplete ───────────────────────────────────────────

    def _on_pump_ac_type(self, event, entry: ctk.CTkEntry, sump_name: str):
        text = entry.get().strip()
        if not text or not self._schedule_pump_ids:
            self._hide_pump_ac()
            return
        matches = [p for p in self._schedule_pump_ids
                   if text.upper() in p.upper()][:12]
        if not matches:
            self._hide_pump_ac()
            return
        self._show_pump_ac(matches, entry, sump_name)

    def _show_pump_ac(self, matches: list, entry: ctk.CTkEntry, sump_name: str):
        x = entry.winfo_rootx()
        y = entry.winfo_rooty() + entry.winfo_height() + 2
        w = entry.winfo_width()
        h = min(len(matches) * 22, 160)

        if self._ac_win is None or not self._ac_win.winfo_exists():
            self._ac_win = tk.Toplevel(self)
            self._ac_win.overrideredirect(True)
            self._ac_win.attributes("-topmost", True)
            self._ac_lb = tk.Listbox(
                self._ac_win, selectbackground="#00BDB0",
                selectforeground="white", activestyle="none",
                font=("Segoe UI", 11), relief="solid", borderwidth=1,
                highlightthickness=0)
            self._ac_lb.pack(fill="both", expand=True)
        else:
            self._ac_win.deiconify()

        self._ac_win.geometry(f"{w}x{h}+{x}+{y}")
        self._ac_lb.delete(0, "end")
        for m in matches:
            self._ac_lb.insert("end", m)

        def _pick(e=None, sn=sump_name, ent=entry):
            sel = self._ac_lb.curselection()
            if sel:
                self._pick_pump_ac(self._ac_lb.get(sel[0]), sn, ent)

        self._ac_lb.bind("<ButtonRelease-1>", _pick)
        self._ac_lb.bind("<Return>", _pick)
        entry.bind("<Down>", lambda e: self._ac_lb.focus_set())
        self._ac_lb.bind("<Up>",
            lambda e: entry.focus_set() if self._ac_lb.curselection() == (0,) else None)

    def _hide_pump_ac(self):
        if self._ac_win and self._ac_win.winfo_exists():
            self._ac_win.withdraw()

    def _pick_pump_ac(self, pump_id: str, sump_name: str, entry: ctk.CTkEntry):
        self._hide_pump_ac()
        entry.delete(0, "end")
        names = [s.name for s in self._sumps]
        _PumpDialog(self, sump_names=names,
                    schedule_pump_ids=self._schedule_pump_ids,
                    on_save=self._on_pump_saved,
                    preset_pump_id=pump_id,
                    preset_sump=sump_name)

    def _on_pump_entry_return(self, sump_name: str, entry: ctk.CTkEntry):
        if (self._ac_win and self._ac_win.winfo_exists()
                and self._ac_lb and self._ac_lb.curselection()):
            sel = self._ac_lb.curselection()
            self._pick_pump_ac(self._ac_lb.get(sel[0]), sump_name, entry)
        else:
            self._add_pump_from_chip(sump_name, entry)

    def _refresh_pumps_by_sump(self):
        """Rebuild the chip display grouped by sump."""
        for w in self._pbs_chips_frame.winfo_children():
            w.destroy()
        self._pump_add_entries = {}

        if not self._sumps:
            ctk.CTkLabel(self._pbs_chips_frame,
                         text="Add a sump first to assign pumps.",
                         font=ctk.CTkFont(size=11), text_color="gray60").pack(anchor="w")
            return

        for sump in self._sumps:
            pumps_here = [p for p in self._pumps if p.sump_name == sump.name]
            active_color = self._C_TEAL if pumps_here else ("gray65", "gray45")

            block_outer = ctk.CTkFrame(self._pbs_chips_frame,
                                        fg_color=("gray92", "#1e1e1e"),
                                        corner_radius=6)
            block_outer.pack(fill="x", pady=(0, 6))

            border = tk.Frame(block_outer, bg=self._C_TEAL if pumps_here else "#CBD5E1",
                               width=3)
            border.pack(side="left", fill="y")

            inner = ctk.CTkFrame(block_outer, fg_color="transparent")
            inner.pack(side="left", fill="both", expand=True, padx=8, pady=6)

            # Sump name + count
            hdr = ctk.CTkFrame(inner, fg_color="transparent")
            hdr.pack(fill="x")
            ctk.CTkLabel(hdr, text=sump.name,
                         font=ctk.CTkFont(size=12, weight="bold"),
                         text_color=self._C_NAVY).pack(side="left")
            n = len(pumps_here)
            ctk.CTkLabel(hdr, text=f"{n} pump{'s' if n != 1 else ''}",
                         font=ctk.CTkFont(size=10), text_color="gray60").pack(
                side="left", padx=(6, 0))

            # Chips
            if pumps_here:
                chip_wrap = ctk.CTkFrame(inner, fg_color="transparent")
                chip_wrap.pack(fill="x", pady=(4, 0))
                for pump in pumps_here:
                    self._make_pump_chip(chip_wrap, pump)

            # Add entry
            entry = ctk.CTkEntry(inner,
                                  placeholder_text="Pump ID + Enter (opens specs)…",
                                  height=26, font=ctk.CTkFont(size=11))
            entry.pack(fill="x", pady=(4, 0))
            entry.bind("<Return>",
                       lambda e, sn=sump.name, ent=entry: self._on_pump_entry_return(sn, ent))
            entry.bind("<KeyRelease>",
                       lambda e, ent=entry, sn=sump.name: self._on_pump_ac_type(e, ent, sn))
            entry.bind("<FocusOut>",
                       lambda e: self.after(200, self._hide_pump_ac))
            entry.bind("<Escape>", lambda e: self._hide_pump_ac())
            self._pump_add_entries[sump.name] = entry

    def _make_pump_chip(self, parent, pump):
        chip = ctk.CTkFrame(parent, fg_color="#E6F7F5", corner_radius=4,
                             border_width=1, border_color="#9FE1CB")
        chip.pack(side="left", padx=(0, 4), pady=2)
        lbl = ctk.CTkLabel(chip, text=pump.pump_id,
                            font=ctk.CTkFont(size=11), text_color="#0F6E56",
                            cursor="hand2")
        lbl.pack(side="left", padx=(6, 2), pady=2)
        lbl.bind("<Button-1>", lambda e, p=pump: self._edit_pump_by_config(p))
        x_lbl = ctk.CTkLabel(chip, text="×",
                              font=ctk.CTkFont(size=13), text_color="gray55",
                              cursor="hand2")
        x_lbl.pack(side="left", padx=(0, 5), pady=2)
        x_lbl.bind("<Button-1>", lambda e, p=pump: self._remove_pump_chip(p))

    def _add_pump_from_chip(self, sump_name: str, entry: ctk.CTkEntry):
        typed = entry.get().strip()
        entry.delete(0, "end")
        names = [s.name for s in self._sumps]
        _PumpDialog(self, sump_names=names,
                    schedule_pump_ids=self._schedule_pump_ids,
                    on_save=self._on_pump_saved,
                    preset_pump_id=typed or None,
                    preset_sump=sump_name)

    def _edit_pump_by_config(self, pump):
        try:
            idx = self._pumps.index(pump)
        except ValueError:
            return
        names = [s.name for s in self._sumps]
        def _on_edited(new_pump):
            self._pumps[idx] = new_pump
            self._refresh_pumps_by_sump()
        _PumpDialog(self, sump_names=names,
                    schedule_pump_ids=self._schedule_pump_ids,
                    on_save=_on_edited, pump=pump)

    def _remove_pump_chip(self, pump):
        if not messagebox.askyesno("Delete pump", f"Delete '{pump.pump_id}'?"):
            return
        try:
            self._pumps.remove(pump)
        except ValueError:
            pass
        self._refresh_pumps_by_sump()
        self._trigger_autosave()

    def _build_weather_card(self, parent):
        card = self._make_card(parent, "WEATHER SCENARIOS")

        self._scenario_seg = ctk.CTkSegmentedButton(
            card, values=self._DEFAULT_SCENARIOS, command=self._select_scenario,
            height=28, font=ctk.CTkFont(size=11))
        self._scenario_seg.set(self._DEFAULT_SCENARIOS[0])
        self._scenario_seg.pack(fill="x", padx=10, pady=(2, 6))

        btn_row = ctk.CTkFrame(card, fg_color="transparent")
        btn_row.pack(fill="x", padx=10, pady=(0, 6))
        self._outline_btn(btn_row, "⬆ Import CSV/Excel", self._import_weather,
                          width=130).pack(side="left")
        self._outline_btn(btn_row, "+ Add row", self._add_weather_row,
                          width=75).pack(side="left", padx=(4, 0))

        tv_wrap = tk.Frame(card, bg="")
        tv_wrap.pack(fill="x", padx=10, pady=(0, 10))
        tv_wrap.grid_rowconfigure(0, weight=1)
        tv_wrap.grid_columnconfigure(0, weight=1)

        s_name = "SimWx.Treeview"
        self._style_treeview(s_name)
        cols = ("Date", "Rain hrs", "Intensity (mm)")
        self._weather_tv = ttk.Treeview(tv_wrap, columns=cols, show="headings",
                                         height=5, style=s_name)
        for col, w in zip(cols, (100, 62, 88)):
            self._weather_tv.heading(col, text=col)
            self._weather_tv.column(col, width=w, anchor="center", minwidth=40, stretch=True)
        vsb = ttk.Scrollbar(tv_wrap, orient="vertical", command=self._weather_tv.yview)
        self._weather_tv.configure(yscrollcommand=vsb.set)
        self._weather_tv.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        self._refresh_weather_table()

    def _build_right_panel(self):
        right = ctk.CTkFrame(self, fg_color="transparent", corner_radius=0)
        right.grid(row=0, column=1, sticky="nsew")
        right.grid_rowconfigure(3, weight=0)  # summary canvas
        right.grid_rowconfigure(6, weight=1)  # detail table
        right.grid_columnconfigure(0, weight=1)

        # ── Control bar ──────────────────────────────────────────────────
        ctrl = ctk.CTkFrame(right, fg_color=("gray95", "gray18"), corner_radius=0)
        ctrl.grid(row=0, column=0, sticky="ew")
        ctrl.grid_columnconfigure(0, weight=1)

        # Row 0: period + run
        period_row = ctk.CTkFrame(ctrl, fg_color="transparent")
        period_row.grid(row=0, column=0, sticky="ew", padx=PAD, pady=(PAD // 2, 2))

        ctk.CTkLabel(period_row, text="Simulation period:",
                     font=ctk.CTkFont(size=12),
                     text_color=("gray40", "gray65")).pack(side="left")
        self._start_date_entry = ctk.CTkEntry(period_row, width=104, height=28,
                                               placeholder_text="YYYY-MM-DD")
        self._start_date_entry.pack(side="left", padx=(8, 2))
        ctk.CTkButton(period_row, text="📅", width=28, height=28,
                      fg_color="transparent", border_width=1,
                      border_color=("gray65", "gray50"), text_color=("gray20", "white"),
                      hover_color=("gray88", "gray35"),
                      command=self._pick_start_date).pack(side="left", padx=(0, 6))
        ctk.CTkLabel(period_row, text="—",
                     font=ctk.CTkFont(size=12)).pack(side="left")
        self._sim_end_entry = ctk.CTkEntry(period_row, width=104, height=28,
                                            placeholder_text="auto from weather")
        self._sim_end_entry.pack(side="left", padx=(6, 2))
        ctk.CTkButton(period_row, text="📅", width=28, height=28,
                      fg_color="transparent", border_width=1,
                      border_color=("gray65", "gray50"), text_color=("gray20", "white"),
                      hover_color=("gray88", "gray35"),
                      command=lambda: self._pick_detail_date(self._sim_end_entry)
                      ).pack(side="left", padx=(0, 10))
        self._last_run_lbl = ctk.CTkLabel(period_row, text="",
                                           font=ctk.CTkFont(size=11),
                                           text_color=self._C_TEAL)
        self._last_run_lbl.pack(side="right", padx=(8, 0))
        self._run_btn = ctk.CTkButton(
            period_row, text="▶  Run simulation", width=140, height=30,
            fg_color=self._C_NAVY, hover_color="#0F1E35", text_color="white",
            command=self._run_simulation)
        self._run_btn.pack(side="right", padx=(0, 8))

        # (Initial elevations live in the Sump card on the left panel)

        # ── Separator ────────────────────────────────────────────────────
        ctk.CTkFrame(right, height=1, fg_color=("gray82", "gray28"),
                     corner_radius=0).grid(row=1, column=0, sticky="ew")

        # ── Summary forecast header ───────────────────────────────────────
        sum_hdr = ctk.CTkFrame(right, fg_color="transparent")
        sum_hdr.grid(row=2, column=0, sticky="ew", padx=PAD, pady=(6, 2))
        self._forecast_title = ctk.CTkLabel(
            sum_hdr, text="Summary forecast pumping",
            font=ctk.CTkFont(size=13, weight="bold"))
        self._forecast_title.pack(side="left")
        self._export_btn = ctk.CTkButton(
            sum_hdr, text="↓ Export XLSX", width=110, height=26,
            fg_color=self._C_TEAL, hover_color="#009E92", text_color="white",
            command=self._export_forecast)
        self._export_btn.pack(side="right")
        ctk.CTkButton(sum_hdr, text="📷 Copy table", width=100, height=26,
                      fg_color="transparent", border_width=1,
                      border_color=(self._C_NAVY, "gray50"), text_color=(self._C_NAVY, "white"),
                      hover_color=("gray90", "gray35"),
                      command=self._copy_summary_image).pack(side="right", padx=(0, 6))

        # Summary canvas
        self._summary_canvas = _SummaryCanvas(right)
        self._summary_canvas.grid(row=3, column=0, sticky="nsew", padx=PAD, pady=(0, 4))

        # ── Separator ────────────────────────────────────────────────────
        ctk.CTkFrame(right, height=1, fg_color=("gray82", "gray28"),
                     corner_radius=0).grid(row=4, column=0, sticky="ew")

        # ── Detail selectors ─────────────────────────────────────────────
        sel_row = ctk.CTkFrame(right, fg_color="transparent")
        sel_row.grid(row=5, column=0, sticky="ew", padx=PAD, pady=(4, 2))

        ctk.CTkLabel(sel_row, text="Detail view:", font=ctk.CTkFont(size=12)).pack(side="left")
        self._detail_sump_cb = ctk.CTkComboBox(
            sel_row, values=[], width=180, height=26,
            command=self._on_detail_sump_changed)
        self._detail_sump_cb.pack(side="left", padx=(6, 12))

        ctk.CTkLabel(sel_row, text="Scenario:", font=ctk.CTkFont(size=12)).pack(side="left")
        self._detail_scenario_cb = ctk.CTkComboBox(
            sel_row, values=[], width=130, height=26,
            command=self._on_detail_scenario_changed)
        self._detail_scenario_cb.pack(side="left", padx=(6, 12))

        ctk.CTkLabel(sel_row, text="Period:", font=ctk.CTkFont(size=12)).pack(side="left")
        self._detail_period_start = ctk.CTkEntry(sel_row, width=90, height=26,
                                                   placeholder_text="Start")
        self._detail_period_start.pack(side="left", padx=(6, 2))
        ctk.CTkButton(sel_row, text="📅", width=28, height=26,
                      fg_color="transparent", border_width=1,
                      border_color=("gray65", "gray50"), text_color=("gray20", "white"),
                      hover_color=("gray88", "gray35"),
                      command=lambda: self._pick_detail_date(self._detail_period_start)
                      ).pack(side="left", padx=(0, 4))
        ctk.CTkLabel(sel_row, text="—", font=ctk.CTkFont(size=12)).pack(side="left")
        self._detail_period_end = ctk.CTkEntry(sel_row, width=90, height=26,
                                                 placeholder_text="End")
        self._detail_period_end.pack(side="left", padx=(4, 2))
        ctk.CTkButton(sel_row, text="📅", width=28, height=26,
                      fg_color="transparent", border_width=1,
                      border_color=("gray65", "gray50"), text_color=("gray20", "white"),
                      hover_color=("gray88", "gray35"),
                      command=lambda: self._pick_detail_date(self._detail_period_end)
                      ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(sel_row, text="Apply", width=55, height=26,
                      fg_color=self._C_NAVY, hover_color="#0F1E35", text_color="white",
                      command=self._build_detail_table).pack(side="left", padx=(0, 12))

        ctk.CTkButton(sel_row, text="↓ Export XLSX", width=110, height=26,
                      fg_color=self._C_TEAL, hover_color="#009E92", text_color="white",
                      command=self._export_detail_xlsx).pack(side="right", padx=(4, 0))
        ctk.CTkButton(sel_row, text="📷 Capture", width=90, height=26,
                      fg_color="transparent", border_width=1,
                      border_color=(self._C_NAVY, "gray50"), text_color=(self._C_NAVY, "white"),
                      hover_color=("gray90", "gray35"),
                      command=self._capture_detail_image).pack(side="right", padx=(0, 4))

        # ── Detail treeview frame ─────────────────────────────────────────
        self._detail_tv_frame = ctk.CTkFrame(right, fg_color="transparent")
        self._detail_tv_frame.grid(row=6, column=0, sticky="nsew", padx=PAD, pady=(0, PAD))
        self._detail_tv_frame.grid_rowconfigure(0, weight=1)
        self._detail_tv_frame.grid_columnconfigure(0, weight=1)

        self._detail_placeholder = ctk.CTkLabel(
            self._detail_tv_frame,
            text="Run a simulation to see results here.",
            text_color="gray60")
        self._detail_placeholder.grid(row=0, column=0)

    # ── treeview factory ─────────────────────────────────────────────────

    def _make_tv(self, parent, columns, col_widths, row):
        """Create a styled ttk.Treeview inside parent at the given grid row."""
        container = tk.Frame(parent, bg="")
        container.grid(row=row, column=0, sticky="nsew", padx=PAD, pady=(0, PAD))
        container.grid_rowconfigure(0, weight=1)
        container.grid_columnconfigure(0, weight=1)

        style_name = "Sim.Treeview"
        self._style_treeview(style_name)

        tv = ttk.Treeview(container, columns=columns, show="headings",
                          height=5, style=style_name)
        for col, w in zip(columns, col_widths):
            tv.heading(col, text=col)
            tv.column(col, width=w, anchor="center" if col != columns[0] else "w",
                      minwidth=40, stretch=True)

        vsb = ttk.Scrollbar(container, orient="vertical", command=tv.yview)
        tv.configure(yscrollcommand=vsb.set)
        tv.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        return tv

    def _style_treeview(self, name, borders=False):
        is_dark = ctk.get_appearance_mode() == "Dark"
        bg  = "#2b2b2b" if is_dark else "#f9f9f9"
        fg  = "#e0e0e0" if is_dark else "#1a1a1a"
        hdr = "#3a3a3a" if is_dark else "#e4e4e4"
        sel = "#1f6aa5" if is_dark else "#2563eb"
        bw  = 1 if borders else 0
        s = ttk.Style()
        s.theme_use("default")
        s.configure(name, background=bg, foreground=fg, fieldbackground=bg,
                    borderwidth=bw, rowheight=28, font=("Segoe UI", 13))
        s.configure(f"{name}.Heading", background=hdr, foreground=fg,
                    borderwidth=bw, relief="groove", font=("Segoe UI", 13, "bold"))
        s.map(name, background=[("selected", sel)], foreground=[("selected", "#ffffff")])

    # ── data actions: sumps ───────────────────────────────────────────────

    def _add_sump(self):
        _SumpDialog(self, on_save=self._on_sump_saved)

    def _on_sump_saved(self, sump: SumpConfig):
        self._sumps.append(sump)
        self._sumps_tv.insert("", "end",
                               values=(sump.name, sump.catchment_ha,
                                       sump.top_mud_m, sump.bottom_mud_m,
                                       sump.final_elv_m))
        self._rebuild_init_elv_entries()
        self._refresh_pumps_by_sump()
        if self._autosave_cb:
            self._autosave_cb()

    def _rebuild_init_elv_entries(self):
        for w in self._init_elv_frame.winfo_children():
            w.destroy()
        self._init_elv_entries.clear()
        self._init_elv_frame.grid_columnconfigure(1, weight=1)
        self._init_elv_frame.grid_columnconfigure(3, weight=1)
        col = 0
        for i, sump in enumerate(self._sumps):
            row = i // 2
            col = (i % 2) * 2
            ctk.CTkLabel(self._init_elv_frame, text=f"{sump.name}:",
                         font=ctk.CTkFont(size=11), anchor="w").grid(
                row=row, column=col, sticky="w", padx=(0, 4), pady=2)
            e = ctk.CTkEntry(self._init_elv_frame,
                              placeholder_text="e.g. 20.00", width=100, height=26)
            e.grid(row=row, column=col + 1, sticky="ew", padx=(0, 10), pady=2)
            self._init_elv_entries[sump.name] = e

    def _import_sumps(self):
        """Import all sump specs from the standard polynomial Excel file."""
        import pandas as pd

        fp = filedialog.askopenfilename(
            parent=self,
            title="Import sump polynomial data",
            filetypes=[("Excel files", "*.xlsx *.xls"), ("All files", "*.*")])
        if not fp:
            return
        try:
            raw = pd.read_excel(fp, header=None)
            raw = raw.where(pd.notna(raw), other=None)

            def _find_section(keyword):
                """Return the row index of the data-header row below `keyword`."""
                for i, row in raw.iterrows():
                    cell = str(row.iloc[0]).strip().lower()
                    if keyword.lower() in cell:
                        # next row should be the column header (Sump, A0, A1 …)
                        return i + 1
                return None

            def _parse_section(header_row):
                """Return dict {name_lower: [A0..A6]} starting at header_row+1."""
                data = {}
                for i in range(header_row + 1, len(raw)):
                    row = raw.iloc[i]
                    name = str(row.iloc[0]).strip() if row.iloc[0] is not None else ""
                    if not name or name.lower() == "nan":
                        break
                    coefs = []
                    for j in range(1, 8):
                        try:
                            coefs.append(float(row.iloc[j]))
                        except (TypeError, ValueError):
                            coefs.append(0.0)
                    data[name.lower()] = coefs
                return data

            def _parse_info(header_row):
                """Return dict {name_lower: (catchment, top_mud, final_elv)}."""
                data = {}
                for i in range(header_row + 1, len(raw)):
                    row = raw.iloc[i]
                    name = str(row.iloc[0]).strip() if row.iloc[0] is not None else ""
                    if not name or name.lower() == "nan":
                        break
                    try:
                        catchment = float(row.iloc[1])
                        top_mud   = float(row.iloc[2])
                        final_elv = float(row.iloc[3])
                    except (TypeError, ValueError):
                        continue
                    data[name.lower()] = (catchment, top_mud, final_elv)
                return data

            vol_hdr  = _find_section("volume")
            elv_hdr  = _find_section("elevasi")
            info_hdr = _find_section("sump") if None not in (vol_hdr, ) else None

            # Find the info section (has "Catchment" in the header row)
            info_hdr = None
            for i, row in raw.iterrows():
                cells = [str(v).strip().lower() for v in row if v is not None]
                if "catchment" in cells or "top mud" in " ".join(cells):
                    info_hdr = i
                    break

            if vol_hdr is None or elv_hdr is None or info_hdr is None:
                messagebox.showerror("Import error",
                    "Could not find required sections.\n"
                    "Expected: 'Volume', 'Elevasi', and a Sump/Catchment table.")
                return

            vol_coefs  = _parse_section(vol_hdr)
            h_coefs    = _parse_section(elv_hdr)
            sump_info  = _parse_info(info_hdr)

            # Match by case-insensitive name
            imported = []
            unmatched = []
            for name_low, (catchment, top_mud, final_elv) in sump_info.items():
                vc = vol_coefs.get(name_low)
                hc = h_coefs.get(name_low)
                if vc is None or hc is None:
                    # Try partial match
                    vc = next((v for k, v in vol_coefs.items() if k in name_low or name_low in k), None)
                    hc = next((v for k, v in h_coefs.items()   if k in name_low or name_low in k), None)
                if vc is None or hc is None:
                    unmatched.append(name_low)
                    continue
                # Display name: use original casing from info section
                orig_row = next(
                    (raw.iloc[i].iloc[0] for i in range(info_hdr + 1, len(raw))
                     if str(raw.iloc[i].iloc[0]).strip().lower() == name_low), name_low)
                display_name = str(orig_row).strip()

                if not catchment or catchment <= 0:
                    unmatched.append(f"{display_name} (no catchment)")
                    continue

                sump = SumpConfig(
                    name=display_name,
                    catchment_ha=catchment,
                    top_mud_m=top_mud,
                    bottom_mud_m=final_elv,   # Elevasi Final = bottom mud
                    final_elv_m=final_elv,
                    poly_vol_coefs=vc,
                    poly_h_coefs=hc,
                )
                imported.append(sump)

            if not imported:
                messagebox.showerror("Import error", "No sumps could be parsed.")
                return

            # Append (skip duplicates by name)
            existing_names = {s.name.lower() for s in self._sumps}
            added = 0
            for sump in imported:
                if sump.name.lower() not in existing_names:
                    self._sumps.append(sump)
                    self._sumps_tv.insert("", "end", values=(
                        sump.name, sump.catchment_ha,
                        sump.top_mud_m, sump.bottom_mud_m, sump.final_elv_m))
                    existing_names.add(sump.name.lower())
                    added += 1

            self._rebuild_init_elv_entries()
            self._refresh_pumps_by_sump()

            msg = f"Imported {added} sump(s)."
            if unmatched:
                msg += f"\nSkipped ({len(unmatched)}): {', '.join(unmatched)}"
            messagebox.showinfo("Import complete", msg)
            self._trigger_autosave()

        except Exception as exc:
            messagebox.showerror("Import error", str(exc))

    def _edit_sump(self):
        sel = self._sumps_tv.selection()
        if not sel:
            messagebox.showinfo("Select a sump", "Click a sump row first, then Edit.")
            return
        idx = self._sumps_tv.index(sel[0])
        sump = self._sumps[idx]
        def _on_edited(new_sump: SumpConfig):
            self._sumps[idx] = new_sump
            self._sumps_tv.item(sel[0], values=(
                new_sump.name, new_sump.catchment_ha,
                new_sump.top_mud_m, new_sump.bottom_mud_m, new_sump.final_elv_m))
            self._rebuild_init_elv_entries()
            self._refresh_pumps_by_sump()
            self._trigger_autosave()
        _SumpDialog(self, on_save=_on_edited, sump=sump)

    def _delete_sump(self):
        sel = self._sumps_tv.selection()
        if not sel:
            messagebox.showinfo("Select a sump", "Click a sump row first, then Delete.")
            return
        idx = self._sumps_tv.index(sel[0])
        name = self._sumps[idx].name
        if not messagebox.askyesno("Delete sump", f"Delete '{name}'?"):
            return
        del self._sumps[idx]
        self._sumps_tv.delete(sel[0])
        self._rebuild_init_elv_entries()
        self._refresh_pumps_by_sump()
        self._trigger_autosave()

    # ── data actions: pumps ───────────────────────────────────────────────

    def _import_maintenance_schedule(self):
        """Parse a weekly/monthly/quarterly maintenance schedule Excel."""
        import pandas as pd
        import calendar, re, os, math

        fp = filedialog.askopenfilename(
            parent=self,
            title="Import maintenance schedule",
            filetypes=[("Excel files", "*.xlsx *.xls"), ("All files", "*.*")])
        if not fp:
            return

        try:
            raw = pd.read_excel(fp, header=None, sheet_name=0)

            # Safe cell reader — always returns Python scalar or None
            def _cell(v):
                try:
                    if v is None:
                        return None
                    if isinstance(v, float) and math.isnan(v):
                        return None
                    return v
                except Exception:
                    return None

            def _safe_float(v):
                try:
                    f = float(v)
                    return 0.0 if math.isnan(f) else f
                except (TypeError, ValueError):
                    return None  # not a number at all

            def _safe_int_day(v):
                """Return int 1-31 if v looks like a day number, else None."""
                f = _safe_float(v)
                if f is None:
                    return None
                d = int(f)
                return d if 1 <= d <= 31 else None

            # ── 1. Find date-header row ───────────────────────────────────
            date_header_row = None
            for i in range(len(raw)):
                row = raw.iloc[i]
                day_count = sum(1 for v in row if _safe_int_day(_cell(v)) is not None)
                if day_count >= 5:
                    date_header_row = i
                    break

            if date_header_row is None:
                messagebox.showerror("Parse error",
                    "Could not find a date-header row (row with ≥5 day numbers 1–31).")
                return

            # ── 2. Resolve month/year for each date column ────────────────
            month_abbrs = {m.lower(): idx for idx, m in enumerate(calendar.month_abbr) if m}
            month_names = {m.lower(): idx for idx, m in enumerate(calendar.month_name) if m}

            year_val = datetime.date.today().year
            m = re.search(r'\b(20\d{2})\b', fp)
            if m:
                year_val = int(m.group(1))

            month_row_vals: dict[int, int] = {}  # col_index → month number
            for ri in range(max(0, date_header_row - 6), date_header_row):
                for ci in range(len(raw.columns)):
                    v = _cell(raw.iloc[ri, ci])
                    if v is None:
                        continue
                    s = str(v).strip().lower()
                    for abbr, mn in month_abbrs.items():
                        if abbr in s and mn > 0:
                            month_row_vals[ci] = mn
                    for name, mn in month_names.items():
                        if name in s and mn > 0:
                            month_row_vals[ci] = mn
                    m2 = re.search(r'\b(20\d{2})\b', str(v))
                    if m2:
                        year_val = int(m2.group(1))

            month_anchors = sorted(month_row_vals.items())

            def _month_for_col(ci):
                if not month_anchors:
                    return datetime.date.today().month
                best = month_anchors[0][1]
                for ac, am in month_anchors:
                    if ac <= ci:
                        best = am
                    else:
                        break
                return best

            col_to_date: dict[int, datetime.date] = {}
            hdr_row = raw.iloc[date_header_row]
            for ci in range(len(hdr_row)):
                day = _safe_int_day(_cell(hdr_row.iloc[ci]))
                if day is None:
                    continue
                month = _month_for_col(ci)
                try:
                    col_to_date[ci] = datetime.date(year_val, month, day)
                except ValueError:
                    pass

            if not col_to_date:
                messagebox.showerror("Parse error",
                    "Could not map any columns to calendar dates.")
                return

            # ── 3. Find category column and unit-number column ────────────
            # Category column: contains repeated UPPERCASE words like
            # WATERPUMP, WATERFILL, STANDBY (same value repeating in a column)
            PUMP_KEYWORDS = {"pump", "fill", "water", "standby", "slurry", "dewater"}
            unit_pattern = re.compile(r'^[A-Z]{1,5}\d{2,6}(-[A-Z0-9]+)?$', re.IGNORECASE)

            cat_col  = None
            unit_col = None

            for ci in range(min(8, len(raw.columns))):
                col_vals = [str(_cell(raw.iloc[ri, ci])).strip()
                            for ri in range(len(raw))
                            if _cell(raw.iloc[ri, ci]) is not None]
                upper_vals = [v for v in col_vals if v.isupper() and len(v) > 3]
                unit_matches = sum(1 for v in col_vals if unit_pattern.match(v))

                if unit_col is None and unit_matches >= 3:
                    unit_col = ci
                if cat_col is None and len(upper_vals) >= 3:
                    # Confirm it has pump-related keywords
                    combined = " ".join(upper_vals).lower()
                    if any(kw in combined for kw in PUMP_KEYWORDS):
                        cat_col = ci

            if unit_col is None:
                messagebox.showerror("Parse error",
                    "Could not find the Unit Number column.")
                return

            # ── 4. Parse rows, filtering by category ─────────────────────
            date_cols = sorted(col_to_date.keys())
            schedule: dict[str, dict] = {}
            current_cat = ""

            for ri in range(date_header_row + 1, len(raw)):
                # Track current category (for rows where category cell is filled)
                if cat_col is not None:
                    cat_v = _cell(raw.iloc[ri, cat_col])
                    if cat_v is not None:
                        s = str(cat_v).strip()
                        if s.isupper() and len(s) > 2:
                            current_cat = s.lower()

                unit_v = _cell(raw.iloc[ri, unit_col])
                if unit_v is None:
                    continue
                unit = str(unit_v).strip()
                if not unit_pattern.match(unit):
                    continue
                if unit.upper().startswith("WT"):   # Water Truck — excluded
                    continue

                # Category filter: include if cat contains a pump keyword,
                # OR if cat_col not found (no filtering, Option C fallback)
                if cat_col is not None:
                    if not any(kw in current_cat for kw in PUMP_KEYWORDS):
                        continue

                day_map: dict = {}
                for ci in date_cols:
                    v = _cell(raw.iloc[ri, ci]) if ci < len(raw.columns) else None
                    hrs = _safe_float(v) or 0.0
                    day_map[col_to_date[ci]] = hrs
                schedule[unit] = day_map

            if not schedule:
                messagebox.showerror("Parse error",
                    "No pump unit rows found after category filtering.\n"
                    "Check that category column contains keywords like "
                    "WATERPUMP, WATERFILL, STANDBY.")
                return

            self._maintenance_schedule = schedule
            # Keep natural order from file (preserves category grouping)
            self._schedule_pump_ids = list(dict.fromkeys(schedule.keys()))

            dates = list(col_to_date.values())
            date_range = (f"{min(dates).strftime('%d %b %Y')}"
                          f" – {max(dates).strftime('%d %b %Y')}")
            fname = os.path.basename(fp)
            self._schedule_lbl.configure(
                text=f"Schedule: {fname}  |  {date_range}  |  {len(schedule)} units",
                text_color=("gray30", "gray80"))

            messagebox.showinfo("Schedule imported",
                f"Loaded {len(schedule)} pump units covering {date_range}.")
            self._trigger_autosave()

        except Exception as exc:
            messagebox.showerror("Import error", str(exc))

    def _add_pump(self):
        names = [s.name for s in self._sumps]
        if not names:
            messagebox.showwarning("No sumps", "Add at least one sump first.")
            return
        _PumpDialog(self, sump_names=names,
                    schedule_pump_ids=self._schedule_pump_ids,
                    on_save=self._on_pump_saved)

    def _trigger_autosave(self):
        if self._autosave_cb:
            self._autosave_cb()

    def _on_pump_saved(self, pump: PumpConfig):
        self._pumps.append(pump)
        self._refresh_pumps_by_sump()
        self._trigger_autosave()

    def _edit_pump(self):
        """Legacy entry point kept for compatibility — delegates to chip-based edit."""
        if self._pumps:
            self._edit_pump_by_config(self._pumps[0])

    def _delete_pump(self):
        """Legacy entry point kept for compatibility."""
        pass

    # ── data actions: weather ─────────────────────────────────────────────

    def _select_scenario(self, name):
        self._active_scenario = name
        self._refresh_weather_table()

    def _refresh_weather_table(self):
        for row in self._weather_tv.get_children():
            self._weather_tv.delete(row)
        for wd in self._weather.get(self._active_scenario, []):
            self._weather_tv.insert("", "end", values=(
                wd.date.strftime("%d %b %Y"), wd.rain_hours, wd.intensity_mm))

    def _add_weather_row(self):
        _WeatherRowDialog(self, on_save=self._on_weather_row_saved)

    def _on_weather_row_saved(self, wd: WeatherDay):
        self._weather[self._active_scenario].append(wd)
        self._weather[self._active_scenario].sort(key=lambda x: x.date)
        self._refresh_weather_table()
        self._trigger_autosave()

    # Fuzzy-match an Excel scenario header to one of our scenario names.
    _SC_ALIASES = {
        "SPO R1":       ("spo",),
        "AccuWeather":  ("accu",),
        "BMKG":         ("bmkg",),
        "Kering":       ("ker", "dry", "kering"),
    }

    def _match_scenario_name(self, raw: str) -> str:
        low = str(raw).lower().strip()
        for sc, aliases in self._SC_ALIASES.items():
            if any(a in low for a in aliases):
                return sc
        return raw.strip()

    def _import_weather(self):
        import pandas as pd
        fp = filedialog.askopenfilename(
            parent=self,
            title="Import weather data",
            filetypes=[("CSV / Excel", "*.csv *.xlsx *.xls"), ("All files", "*.*")])
        if not fp:
            return
        try:
            # Read raw (no header) so we can detect multi-scenario layout
            raw = (pd.read_excel(fp, header=None)
                   if fp.lower().endswith((".xlsx", ".xls"))
                   else pd.read_csv(fp, header=None))

            # Find the row whose cells contain column-header words
            _DATE_WORDS  = ("tanggal", "date")
            _HRS_WORDS   = ("rain", "hour", "jam", "hrs")
            _INT_WORDS   = ("intensitas", "intensity", "mm", "rainfall")

            header_row_idx = None
            for i, row in raw.iterrows():
                cells = [str(v).strip().lower() for v in row]
                if any(c in _DATE_WORDS for c in cells):
                    header_row_idx = i
                    break

            if header_row_idx is None:
                messagebox.showerror("Import error",
                    "Cannot find a header row with date/Tanggal columns.\n"
                    "Expected columns: Tanggal (or Date), Rain (hrs), Intensitas (mm).")
                return

            scenario_row_idx = header_row_idx - 1 if header_row_idx > 0 else None
            col_labels = [str(v).strip().lower() for v in raw.iloc[header_row_idx]]
            sc_labels  = (list(raw.iloc[scenario_row_idx])
                          if scenario_row_idx is not None else [None] * len(col_labels))
            data = raw.iloc[header_row_idx + 1:].reset_index(drop=True)

            # Find start positions of each scenario group (every "tanggal"/"date" column)
            date_positions = [i for i, c in enumerate(col_labels) if c in _DATE_WORDS]

            if not date_positions:
                messagebox.showerror("Import error",
                    "No date/Tanggal column found in the header row.")
                return

            imported: dict[str, list[WeatherDay]] = {}

            for dp in date_positions:
                # Scenario name from row above (if any)
                sc_raw = sc_labels[dp]
                if sc_raw and str(sc_raw).strip() and str(sc_raw).lower() != "nan":
                    sc_name = self._match_scenario_name(str(sc_raw))
                else:
                    sc_name = self._active_scenario

                # Next two columns should be rain hours and intensity
                if dp + 2 >= len(col_labels):
                    continue
                hrs_label = col_labels[dp + 1]
                int_label = col_labels[dp + 2]
                if (not any(w in hrs_label for w in _HRS_WORDS) or
                        not any(w in int_label for w in _INT_WORDS)):
                    continue

                days: list[WeatherDay] = []
                for _, row in data.iterrows():
                    try:
                        d = pd.to_datetime(row.iloc[dp]).date()
                        days.append(WeatherDay(
                            date=d,
                            rain_hours=float(row.iloc[dp + 1]),
                            intensity_mm=float(row.iloc[dp + 2]),
                        ))
                    except Exception:
                        continue
                if days:
                    imported[sc_name] = days

            if not imported:
                messagebox.showerror("Import error",
                    "Could not parse any weather data.\n"
                    "Check that columns follow: Tanggal | Rain | Intensitas (mm).")
                return

            for sc_name, days in imported.items():
                if sc_name in self._weather:
                    self._weather[sc_name] = days
                else:
                    # Unknown scenario name — store under active scenario
                    self._weather[self._active_scenario] = days

            self._refresh_weather_table()
            total_days = sum(len(v) for v in imported.values())
            sc_list = ", ".join(imported.keys())
            messagebox.showinfo("Import complete",
                f"Imported {len(imported)} scenario(s): {sc_list}\n"
                f"{total_days} day-entries total.")

        except Exception as exc:
            messagebox.showerror("Import error", str(exc))

    # ── calendar picker ───────────────────────────────────────────────────

    def _pick_start_date(self):
        cur = self._start_date_entry.get().strip()
        try:
            initial = datetime.date.fromisoformat(cur)
        except ValueError:
            initial = None
        def _on_select(d: datetime.date):
            self._start_date_entry.delete(0, "end")
            self._start_date_entry.insert(0, d.isoformat())
        _CalendarDialog(self, initial_date=initial, on_select=_on_select)

    # ── simulation run ────────────────────────────────────────────────────

    def _run_simulation(self):
        if not self._sumps:
            messagebox.showwarning("No sumps", "Add at least one sump first.")
            return

        # Parse start date
        start_date = None
        raw_date = self._start_date_entry.get().strip()
        if raw_date:
            try:
                start_date = datetime.date.fromisoformat(raw_date)
            except ValueError:
                messagebox.showerror("Input error",
                                     f"Invalid start date '{raw_date}'. Use YYYY-MM-DD.")
                return

        # Filter weather days to >= start_date
        raw_scenarios = {k: v for k, v in self._weather.items() if v}
        if start_date:
            scenarios = {
                k: [d for d in v if d.date >= start_date]
                for k, v in raw_scenarios.items()
            }
        else:
            scenarios = raw_scenarios
        scenarios = {k: v for k, v in scenarios.items() if v}
        if not scenarios:
            messagebox.showwarning("No weather data",
                                   "Add weather data to at least one scenario.")
            return
        init_elvs: dict[str, float] = {}
        for sump in self._sumps:
            e = self._init_elv_entries.get(sump.name)
            raw = e.get().strip() if e else ""
            if not raw:
                continue
            try:
                init_elvs[sump.name] = float(raw)
            except ValueError:
                messagebox.showerror("Input error",
                                     f"Invalid initial elevation for {sump.name}.")
                return

        active_sumps = [s for s in self._sumps if s.name in init_elvs]
        if not active_sumps:
            messagebox.showwarning("No elevation data",
                                   "Enter an initial elevation for at least one sump.")
            return

        self._sim_results = run_simulation(
            sumps=active_sumps,
            pumps=self._pumps,
            weather_scenarios=scenarios,
            initial_elevations=init_elvs,
            sim_start_date=start_date,
            maintenance_schedule=self._maintenance_schedule or None,
        )
        self._last_init_elvs = dict(init_elvs)
        self._summary_canvas.populate(
            active_sumps, self._last_init_elvs, self._sim_results,
            on_sump_click=self.show_detail_for_sump)
        self._last_run_lbl.configure(
            text=f"● Last run: {datetime.datetime.now().strftime('%H:%M')}")
        self._after_simulation(active_sumps)
        self._trigger_autosave()

    # ── after-simulation wiring ───────────────────────────────────────────

    def _after_simulation(self, active_sumps):
        """Populate selectors and show first sump's detail after a run."""
        sump_names    = [s.name for s in active_sumps]
        scenario_names = list(self._sim_results.keys())

        self._detail_sump_cb.configure(values=sump_names)
        self._detail_scenario_cb.configure(values=scenario_names)

        first_sump = sump_names[0] if sump_names else ""
        first_sc   = scenario_names[0] if scenario_names else ""
        self._detail_sump_cb.set(first_sump)
        self._detail_scenario_cb.set(first_sc)
        self._detail_sump_var     = first_sump
        self._detail_scenario_var = first_sc

        n_sumps = len(sump_names)
        n_sc    = len(scenario_names)
        self._forecast_title.configure(
            text=f"Summary forecast pumping  ·  {n_sumps} sumps  ·  {n_sc} scenarios")

        self._build_detail_table()

    def _on_detail_sump_changed(self, value):
        self._detail_sump_var = value
        self._build_detail_table()

    def _on_detail_scenario_changed(self, value):
        self._detail_scenario_var = value
        self._build_detail_table()

    def show_detail_for_sump(self, sump_name: str):
        """Called when user clicks a sump row in the summary canvas."""
        if not self._sim_results:
            return
        self._detail_sump_cb.set(sump_name)
        self._detail_sump_var = sump_name
        self._build_detail_table()

    def _pick_detail_date(self, entry_widget):
        try:
            initial = datetime.date.fromisoformat(entry_widget.get().strip())
        except ValueError:
            initial = datetime.date.today()
        def on_picked(d: datetime.date):
            entry_widget.delete(0, "end")
            entry_widget.insert(0, d.isoformat())
        _CalendarDialog(self, initial_date=initial, on_select=on_picked)

    def _capture_detail_image(self):
        """Capture visible portion of detail treeview to clipboard."""
        try:
            from PIL import ImageGrab
        except ImportError:
            messagebox.showerror("Missing dependency", "pip install pillow")
            return
        import tempfile, os, subprocess

        tv = getattr(self, "_detail_tv", None)
        if tv is None:
            messagebox.showwarning("No table", "Run a simulation first.")
            return

        # Scroll to top so capture starts from row 1, not mid-scroll
        tv.yview_moveto(0)
        self._detail_tv_frame.update_idletasks()

        # Use actual widget screen coordinates — avoids style-constant guessing
        title_lbl = getattr(self, "_detail_title_lbl", None)
        hsb       = getattr(self, "_detail_hsb", None)

        y_top = (title_lbl.winfo_rooty()
                 if (title_lbl and title_lbl.winfo_ismapped())
                 else tv.winfo_rooty())

        y_bot = tv.winfo_rooty() + tv.winfo_height()
        if hsb and hsb.winfo_ismapped():
            y_bot = hsb.winfo_rooty() + hsb.winfo_height()

        # Tighten bottom edge using actual last-row bbox (relative to tv data area)
        children = tv.get_children()
        if children:
            tv.see(children[-1])
            self._detail_tv_frame.update_idletasks()
            bbox = tv.bbox(children[-1])
            if bbox:
                HEADING_H = 28  # heading row sits above the data area
                last_bottom = tv.winfo_rooty() + HEADING_H + bbox[1] + bbox[3]
                y_bot = (last_bottom + hsb.winfo_height()
                         if (hsb and hsb.winfo_ismapped())
                         else last_bottom)

        x  = self._detail_tv_frame.winfo_rootx()
        y  = y_top
        x2 = x + self._detail_tv_frame.winfo_width()
        y2 = y_bot
        img = ImageGrab.grab(bbox=(x, y, x2, y2))
        # mkstemp closes the handle immediately so PowerShell can open the file
        fd, tmp_path = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        try:
            img.save(tmp_path)
            ps = ("Add-Type -AssemblyName System.Windows.Forms;"
                  "Add-Type -AssemblyName System.Drawing;"
                  f"$img=[System.Drawing.Image]::FromFile('{tmp_path}');"
                  "[System.Windows.Forms.Clipboard]::SetImage($img);"
                  "$img.Dispose()")
            subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, timeout=10)
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        messagebox.showinfo("Captured", "Detail table copied to clipboard.")

    def _export_detail_xlsx(self):
        """Export visible detail table to XLSX with full formatting."""
        if not hasattr(self, "_detail_tv") or self._detail_tv is None:
            messagebox.showwarning("No table", "Run a simulation first.")
            return
        try:
            import openpyxl
            from openpyxl.styles import PatternFill, Font, Alignment, Border, Side
        except ImportError:
            messagebox.showerror("Missing dependency",
                                 "pip install openpyxl")
            return

        fp = filedialog.asksaveasfilename(
            parent=self,
            defaultextension=".xlsx",
            filetypes=[("Excel files", "*.xlsx")],
            initialfile="detail_table.xlsx")
        if not fp:
            return

        tv   = self._detail_tv
        cols = list(tv["columns"])
        # Skip separator columns (s0, s1, ...)
        data_cols = [c for c in cols if not c.startswith("s")]

        # Collect rows from treeview
        rows_data = []
        rows_tags = []
        for iid in tv.get_children():
            item = tv.item(iid)
            tags = item["tags"]
            vals = item["values"]
            row = []
            for c in data_cols:
                idx = cols.index(c)
                row.append(str(vals[idx]) if idx < len(vals) else "")
            rows_data.append(row)
            rows_tags.append(tags)

        # Headers
        headers = [tv.heading(c)["text"] for c in data_cols]

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = f"{self._detail_sump_var} - {self._detail_scenario_var}"

        def _fill(hex_color):
            return PatternFill("solid", fgColor=hex_color.lstrip("#"))

        def _font(color="#000000", bold=False, size=11):
            return Font(name="Segoe UI", size=size, bold=bold,
                        color=color.lstrip("#"))

        def _border():
            s = Side(style="thin", color="AAAAAA")
            return Border(left=s, right=s, top=s, bottom=s)

        CENTER = Alignment(horizontal="center", vertical="center", wrap_text=False)
        LEFT   = Alignment(horizontal="left",   vertical="center")

        # Color map matching treeview tags
        TAG_STYLE = {
            "title":       ("1F497D", "FFFFFF", True,  12),
            "section":     ("4472C4", "FFFFFF", True,  11),
            "pump_hdr":    ("6890D0", "FFFFFF", False, 11),
            "alt":         ("DCE6F1", "1A1A1A", False, 11),
            "target":      ("DCE6F1", "1A1A1A", True,  11),
            "kandas_water":("FFD700", "1A1A1A", False, 11),
            "kandas_mud":  ("FFD700", "1A1A1A", False, 11),
        }
        DEFAULT_STYLE = ("FFFFFF", "1A1A1A", False, 11)

        # Row 1: merged title spanning all columns
        n_cols = len(headers)
        title_text = f"PLAN DEWATERING SUMP - {self._detail_sump_var}"
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=n_cols)
        tc = ws.cell(1, 1, title_text)
        tc.fill = _fill("1F497D"); tc.font = _font("#FFFFFF", bold=True, size=12)
        tc.alignment = LEFT; tc.border = _border()
        ws.row_dimensions[1].height = 22

        # Row 2: column headers
        header_row_idx = 2
        for ci, h in enumerate(headers, start=1):
            cell = ws.cell(row=header_row_idx, column=ci, value=h)
            cell.fill    = _fill("4472C4")
            cell.font    = _font("FFFFFF", bold=True)
            cell.alignment = CENTER if ci > 2 else LEFT
            cell.border  = _border()

        # Write data rows (start from row 3)
        for ri, (row_vals, tags) in enumerate(zip(rows_data, rows_tags), start=3):
            tag = tags[0] if tags else ""
            bg, fg, bold, fsize = TAG_STYLE.get(tag, DEFAULT_STYLE)
            for ci, val in enumerate(row_vals, start=1):
                cell = ws.cell(row=ri, column=ci, value=val)
                cell.fill      = _fill(bg)
                cell.font      = _font(f"#{fg}", bold=bold, size=fsize)
                cell.alignment = CENTER if ci > 2 else LEFT
                cell.border    = _border()

        # Column widths
        ws.column_dimensions[openpyxl.utils.get_column_letter(1)].width = 28
        ws.column_dimensions[openpyxl.utils.get_column_letter(2)].width = 10
        for ci in range(3, len(headers) + 1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(ci)].width = 12
        ws.row_dimensions[1].height = 20

        wb.save(fp)
        messagebox.showinfo("Exported", f"Saved to {fp}")

    # ── per-sump detail table ─────────────────────────────────────────────

    def _build_detail_table(self):
        self._detail_tv = None
        for w in self._detail_tv_frame.winfo_children():
            w.destroy()

        sump_name = self._detail_sump_var
        sc_name   = self._detail_scenario_var
        if not sump_name or not sc_name or not self._sim_results:
            ctk.CTkLabel(self._detail_tv_frame,
                         text="Run a simulation to see results here.",
                         text_color="gray60").grid(row=0, column=0)
            return

        all_days: list[DayResult] = self._sim_results.get(sc_name, {}).get(sump_name, [])
        if not all_days:
            ctk.CTkLabel(self._detail_tv_frame,
                         text=f"No data for {sump_name} / {sc_name}.",
                         text_color="gray60").grid(row=0, column=0)
            return

        # Apply period filter
        try:
            ps = self._detail_period_start.get().strip()
            pe = self._detail_period_end.get().strip()
            p_start = datetime.date.fromisoformat(ps) if ps else None
            p_end   = datetime.date.fromisoformat(pe) if pe else None
        except ValueError:
            p_start = p_end = None

        days = [d for d in all_days
                if (p_start is None or d.date >= p_start)
                and (p_end   is None or d.date <= p_end)]
        if not days:
            ctk.CTkLabel(self._detail_tv_frame,
                         text="No data in selected period.",
                         text_color="gray60").grid(row=0, column=0)
            return

        sump  = next((s for s in self._sumps if s.name == sump_name), None)
        pumps = [p for p in self._pumps if p.sump_name == sump_name and not p.is_transfer]
        transfer_in_pumps  = [p for p in self._pumps
                              if p.is_transfer and p.transfer_to_sump == sump_name]
        transfer_out_pumps = [p for p in self._pumps
                              if p.sump_name == sump_name and p.is_transfer]

        weather_map: dict = {}
        for wd in self._weather.get(sc_name, []):
            weather_map[wd.date] = wd

        # Column IDs: safe non-numeric prefix, interleaved with 1px separator columns
        nd           = len(days)
        date_labels  = [d.date.strftime("%d-%b") for d in days]
        date_col_ids = [f"d{i}" for i in range(nd)]
        sep_col_ids  = [f"s{i}" for i in range(nd)]
        columns = ["Items", "Unit"] + [x for pair in zip(sep_col_ids, date_col_ids) for x in pair]

        style_name = "Detail.Treeview"
        self._style_treeview(style_name, borders=True)
        is_dark = ctk.get_appearance_mode() == "Dark"

        BG_TITLE  = "#1e3a8a" if is_dark else "#1F497D"
        BG_SEC    = "#2563eb" if is_dark else "#4472C4"
        BG_PUMP   = "#1e40af" if is_dark else "#6890D0"
        BG_ALT    = "#2a2a2a" if is_dark else "#dce6f1"
        BG_YELLOW = "#856404" if is_dark else "#FFD700"  # kandas highlight
        FG_YELLOW = "#fff3cd" if is_dark else "#1a1a1a"

        container = tk.Frame(self._detail_tv_frame, bg="")
        container.grid(row=0, column=0, sticky="nsew")
        # Row 0 = title label, row 1 = treeview+vsb, row 2 = hsb
        container.grid_rowconfigure(1, weight=1)
        container.grid_columnconfigure(0, weight=1)
        self._detail_tv_frame.grid_rowconfigure(0, weight=1)
        self._detail_tv_frame.grid_columnconfigure(0, weight=1)

        # ── Title label (spans full visible width, centered) ───────────────
        title_lbl = tk.Label(
            container,
            text=f"PLAN DEWATERING SUMP - {sump_name}",
            bg=BG_TITLE, fg="#ffffff",
            font=("Segoe UI", 12, "bold"),
            anchor="center", pady=4)
        title_lbl.grid(row=0, column=0, columnspan=2, sticky="ew")
        self._detail_title_lbl = title_lbl
        self._detail_container  = container

        tv = ttk.Treeview(container, columns=columns, show="headings", style=style_name)
        self._detail_tv = tv

        tv.tag_configure("section",  background=BG_SEC,   foreground="#ffffff")
        tv.tag_configure("pump_hdr", background=BG_PUMP,  foreground="#ffffff")
        tv.tag_configure("alt",      background=BG_ALT)
        tv.tag_configure("target",   background=BG_ALT,
                         font=("Segoe UI", 11, "bold"))

        tv.column("Items", width=190, anchor="w",      minwidth=160, stretch=False)
        tv.column("Unit",  width=60,  anchor="center", minwidth=50,  stretch=False)
        for sid in sep_col_ids:
            tv.column(sid, width=1, minwidth=1, stretch=False)
        for cid in date_col_ids:
            tv.column(cid, width=78, anchor="center", minwidth=60, stretch=False)
        tv.heading("Items", text="Items")
        tv.heading("Unit",  text="Unit")
        for sid in sep_col_ids:
            tv.heading(sid, text="")
        for cid, label in zip(date_col_ids, date_labels):
            tv.heading(cid, text=label)

        blank = ["", ""] * nd  # interleaved blanks for section/header rows

        def _interleave(vals):
            out = []
            for v in vals:
                out.append("")
                out.append(v)
            return out

        def _row(label, unit, vals, tag=()):
            tv.insert("", "end", values=[label, unit] + _interleave(vals), tags=tag)

        def _sec(label):
            tv.insert("", "end", values=[label, ""] + blank, tags=("section",))

        def _pump_hdr(label):
            tv.insert("", "end", values=[label, ""] + blank, tags=("pump_hdr",))

        # ── Inflow ─────────────────────────────────────────────────────────
        _sec("Inflow")
        _row("Rainfall",  "mm",
             [f"{weather_map[d.date].intensity_mm:.2f}" if d.date in weather_map else "—"
              for d in days])
        _row("Rain",      "hours",
             [f"{weather_map[d.date].rain_hours:.2f}" if d.date in weather_map else "—"
              for d in days])
        _row("Catchment", "Ha", [f"{sump.catchment_ha:.2f}" if sump else "—"] * nd)

        _sec("In Flow")
        _row("  Water",               "m³", [f"{d.inflow_m3:,.0f}" for d in days], ("alt",))
        if transfer_in_pumps:
            tr_in_vol = sum(p.plan_hours * p.plan_debit_m3h for p in transfer_in_pumps)
            _row("  Overflow (Transfer In)", "m³",
                 [f"{tr_in_vol:,.0f}" if not d.kandas else "—" for d in days])
        _row("  Mud (Asmp. 5% Water)", "m³",
             [f"{d.inflow_m3 * 0.05:,.0f}" for d in days], ("alt",))
        _row("  Total", "m³",
             [f"{d.inflow_m3 * 1.05:,.0f}" for d in days])

        # ── Pompa ──────────────────────────────────────────────────────────
        try:
            sim_start = datetime.date.fromisoformat(
                self._start_date_entry.get().strip())
        except ValueError:
            sim_start = days[0].date if days else datetime.date.today()

        def _ewh_vals(p):
            vals = []
            for d in days:
                if not _pump_active(p, d.date, sim_start):
                    vals.append("0")
                elif p.pump_id in d.pump_ewh:
                    vals.append(f"{d.pump_ewh[p.pump_id]:.1f}")
                else:
                    vals.append(f"{p.plan_hours:.1f}")
            return vals

        def _debit_vals(p):
            return [
                f"{p.plan_debit_m3h:,.0f}"
                if _pump_active(p, d.date, sim_start) else "0"
                for d in days
            ]

        _sec("Pompa")
        for p in pumps:
            ptype = "Slurry" if p.pump_type == "slurry" else "Water"
            _pump_hdr(f"  {p.pump_id}  [{ptype}]")
            _row("    EWH",   "hours",    _ewh_vals(p), ("alt",))
            _row("    Debit", "m³/hours", _debit_vals(p))
        for p in transfer_out_pumps:
            _pump_hdr(f"  {p.pump_id}  [Transfer →{p.transfer_to_sump}]")
            _row("    EWH",   "hours",    _ewh_vals(p), ("alt",))
            _row("    Debit", "m³/hours", _debit_vals(p))

        # ── Outflow ────────────────────────────────────────────────────────
        _sec("Outflow")
        # In kandas_air mode (adjusted_hours set), pumps still run for ratio=1
        # Mud outflow "—" when kandas_lumpur
        def _water_out(d):
            return f"{d.outflow_m3:,.0f}"

        def _mud_out(d):
            if d.kandas_lumpur:
                return "—"
            return f"{d.mud_outflow_m3:,.0f}"

        def _total_out(d):
            mud = d.mud_outflow_m3 if not d.kandas_lumpur else 0.0
            return f"{d.outflow_m3 + mud:,.0f}"

        def _ratio(d):
            total_in = d.inflow_m3 * 1.05  # water + 5% mud inflow
            if total_in <= 0:
                return "—"
            mud = d.mud_outflow_m3 if not d.kandas_lumpur else 0.0
            return f"{(d.outflow_m3 + mud) / total_in:.2f}"

        _row("Water", "m³", [_water_out(d) for d in days], ("alt",))
        _row("Mud",   "m³", [_mud_out(d)   for d in days])
        _row("Total", "m³", [_total_out(d) for d in days], ("alt",))
        _row("Ratio Pemompaan", "", [_ratio(d) for d in days])

        # ── Remain Volume ──────────────────────────────────────────────────
        _sec("Remain Volume")

        # Build per-cell values; yellow tag applied via separate single-value rows
        # Since ttk tags are row-level, we insert each Remain Volume row normally
        # and mark "Kandas" text with yellow background tag on those specific rows.
        vol_air_vals = []
        vol_mud_vals = []
        vol_tot_vals = []
        air_kandas_cols = []
        mud_kandas_cols = []

        for i, d in enumerate(days):
            if d.kandas:
                vol_air_vals.append("Kandas")
                air_kandas_cols.append(i)
            else:
                vol_air_vals.append(f"{d.volume:,.0f}")

            if d.kandas_lumpur:
                vol_mud_vals.append("Kandas")
                mud_kandas_cols.append(i)
            else:
                vol_mud_vals.append(f"{d.mud_volume:,.0f}")

            if d.kandas and d.kandas_lumpur:
                vol_tot_vals.append("—")
            elif d.kandas:
                vol_tot_vals.append(f"{d.mud_volume:,.0f}")
            else:
                vol_tot_vals.append(f"{d.volume + d.mud_volume:,.0f}")

        # Yellow tag only when ALL date cells in that row are "Kandas"
        # (ttk.Treeview only supports row-level tags, not per-cell background)
        water_tag = ("alt", "kandas_water") if len(air_kandas_cols) == nd else ("alt",)
        mud_tag   = ("kandas_mud",) if len(mud_kandas_cols) == nd else ()

        tv.tag_configure("kandas_water", background=BG_YELLOW, foreground=FG_YELLOW)
        tv.tag_configure("kandas_mud",   background=BG_YELLOW, foreground=FG_YELLOW)

        _row("Volume Water", "m³", vol_air_vals, water_tag)
        _row("Volume Mud",   "m³", vol_mud_vals, mud_tag)
        _row("Total",        "m³", vol_tot_vals, ("alt",))

        elv_vals = [
            "Kandas" if d.kandas else f"{d.elevation:.3f}" for d in days
        ]
        _row("Daily Plan Elevasi Sump", "mdpl", elv_vals)

        target = f"{sump.final_elv_m:.1f}" if sump else "—"
        _row("Target Final Elevasi Sump", "mdpl",
             [target] + [""] * (nd - 1), ("target",))

        vsb = ttk.Scrollbar(container, orient="vertical",   command=tv.yview)
        hsb = ttk.Scrollbar(container, orient="horizontal", command=tv.xview)
        tv.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        tv.grid(row=1, column=0, sticky="nsew")
        vsb.grid(row=1, column=1, sticky="ns")
        hsb.grid(row=2, column=0, sticky="ew")
        self._detail_hsb = hsb

        # Constrain container width so title ends at the last date column
        # Items(190) + Unit(60) + nd × (sep=1 + date=78) + vsb(~16)
        container.update_idletasks()
        vsb_w = vsb.winfo_reqwidth() or 16
        total_col_w = 190 + 60 + nd * 79 + vsb_w
        container.grid(row=0, column=0, sticky="ns")   # no horizontal stretch
        container.configure(width=total_col_w)
        container.grid_propagate(False)

        # ── Water Reservation Advisory ────────────────────────────────────
        self._build_advisory_footer(sump, sump_name, days)

    def _build_advisory_footer(self, sump, sump_name: str, days: list):
        """Add advisory label below the detail table if conditions are met."""
        # Need both water and slurry pumps on this sump
        sump_pumps_all = [p for p in self._pumps if p.sump_name == sump_name]
        water_pumps  = [p for p in sump_pumps_all if p.pump_type == "water"  and not p.is_transfer]
        slurry_pumps = [p for p in sump_pumps_all if p.pump_type == "slurry" and not p.is_transfer]
        if not water_pumps or not slurry_pumps or not days:
            return

        # Daily water volume consumed by slurry pumps (plan values)
        daily_slurry_water = sum(
            p.plan_debit_m3h * (p.slurry_water_pct / 100.0) * p.plan_hours
            for p in slurry_pumps
        )
        if daily_slurry_water <= 0:
            return

        # Find the first kandas air day in displayed range
        kandas_idx = next((i for i, d in enumerate(days) if d.kandas), None)

        if kandas_idx is not None and kandas_idx > 0:
            # Use water volume the day before kandas
            pre_kandas_day = days[kandas_idx - 1]
            water_avail = pre_kandas_day.volume
            kandas_air_date = days[kandas_idx].date
        elif kandas_idx == 0:
            water_avail = 0.0
            kandas_air_date = days[0].date
        else:
            # Kandas not reached in displayed period — use last day's water vol
            pre_kandas_day = days[-1]
            water_avail = pre_kandas_day.volume
            kandas_air_date = None

        days_can_sustain = int(water_avail / daily_slurry_water) if daily_slurry_water > 0 else 0

        if kandas_air_date is not None:
            import datetime as _dt
            switch_date = kandas_air_date - _dt.timedelta(days=days_can_sustain)
            # Show water volume ON the switch date (not the pre-kandas day)
            switch_day = next((d for d in days if d.date == switch_date), None)
            water_on_switch = switch_day.volume if switch_day else water_avail
            switch_str = switch_date.strftime("%d %b %Y")
            kandas_str = kandas_air_date.strftime("%d %b %Y")
            # Build ratio string from slurry pumps (use first pump's ratio as representative)
            water_pct = slurry_pumps[0].slurry_water_pct
            mud_pct   = 100.0 - water_pct
            ratio_str = f"{water_pct:.0f}% water : {mud_pct:.0f}% mud mix"
            advisory_text = (
                f"Stop water pump(s) by  {switch_str}  to reserve water for slurry pump operation.\n"
                f"Remaining water (~{water_on_switch:,.0f} m³) sustains slurry for ~{days_can_sustain} day(s) "
                f"at {ratio_str} until est. kandas air: {kandas_str}.\n"
                f"Advisory based on slurry water need: {daily_slurry_water:,.0f} m³/day "
                f"({', '.join(p.pump_id for p in slurry_pumps)})."
            )
        else:
            advisory_text = (
                f"At end of displayed period, water volume ~{water_avail:,.0f} m³ "
                f"can sustain slurry pump for ~{days_can_sustain} day(s) after water pump stops.\n"
                f"Slurry water need: {daily_slurry_water:,.0f} m³/day "
                f"({', '.join(p.pump_id for p in slurry_pumps)})."
            )

        is_dark = ctk.get_appearance_mode().lower() == "dark"
        adv_bg   = "#0F2030" if is_dark else "#EBF5FF"
        adv_fg   = "#A8D8F0" if is_dark else "#1A4A6A"
        border_c = "#00BDB0"

        adv_outer = tk.Frame(self._detail_tv_frame, bg=border_c, bd=0)
        adv_outer.grid(row=1, column=0, sticky="w", pady=(16, 4), padx=0)

        adv_inner = tk.Frame(adv_outer, bg=adv_bg, bd=0)
        adv_inner.pack(padx=(3, 1), pady=1)

        tk.Label(
            adv_inner,
            text="Water Reservation Advisory",
            bg=adv_bg, fg=border_c,
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        ).pack(anchor="w", padx=10, pady=(8, 2))

        tk.Label(
            adv_inner,
            text=advisory_text,
            bg=adv_bg, fg=adv_fg,
            font=("Segoe UI", 9),
            anchor="w", justify="left",
        ).pack(anchor="w", padx=10, pady=(0, 8))

    # ── export ────────────────────────────────────────────────────────────

    def _copy_summary_image(self):
        """Capture the summary canvas widget to clipboard as an image."""
        try:
            from PIL import ImageGrab
        except ImportError:
            messagebox.showerror(
                "Missing dependency",
                "Pillow is required for screenshot capture.\n"
                "Run: pip install pillow")
            return

        import tempfile, os, subprocess

        self._summary_canvas.update_idletasks()
        c = self._summary_canvas

        # Use the canvas scrollregion to get actual content dimensions,
        # not the full (possibly larger) widget size.
        sr = self._summary_canvas._c.cget("scrollregion")  # "0 0 W H"
        try:
            _, _, content_w, content_h = (int(float(v)) for v in str(sr).split())
        except Exception:
            content_w = c.winfo_width()
            content_h = c.winfo_height()

        x  = c.winfo_rootx()
        y  = c.winfo_rooty()
        # Add 2px for the canvas border/scrollbar; cap at widget size
        x2 = x + min(content_w + 2, c.winfo_width())
        y2 = y + min(content_h + 2, c.winfo_height())

        try:
            img = ImageGrab.grab(bbox=(x, y, x2, y2))
        except Exception as exc:
            messagebox.showerror("Capture failed", str(exc))
            return

        # Save to temp PNG, then use PowerShell to push into clipboard
        tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        tmp.close()
        try:
            img.save(tmp.name, format="PNG")
            ps = (
                "Add-Type -AssemblyName System.Windows.Forms;"
                "Add-Type -AssemblyName System.Drawing;"
                f"$img=[System.Drawing.Image]::FromFile('{tmp.name}');"
                "[System.Windows.Forms.Clipboard]::SetImage($img);"
                "$img.Dispose()"
            )
            result = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                capture_output=True, timeout=10)
            if result.returncode != 0:
                raise RuntimeError(result.stderr.decode(errors="replace"))
        except Exception as exc:
            messagebox.showerror("Copy failed", str(exc))
            return
        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass

        messagebox.showinfo("Copied", "Summary table copied — paste with Ctrl+V.")

    def _export_forecast(self):
        """Export summary forecast pumping table to XLSX with full formatting."""
        if not self._sim_results:
            messagebox.showwarning("No results", "Run a simulation first.")
            return
        try:
            import openpyxl
            from openpyxl.styles import PatternFill, Font, Alignment, Border, Side
            from openpyxl.utils import get_column_letter
        except ImportError:
            messagebox.showerror("Missing dependency", "pip install openpyxl")
            return

        fp = filedialog.asksaveasfilename(
            parent=self,
            title="Export summary forecast",
            defaultextension=".xlsx",
            filetypes=[("Excel files", "*.xlsx")],
            initialfile="summary_forecast.xlsx")
        if not fp:
            return

        try:
            sumps          = self._last_init_elvs and [s for s in self._sumps
                             if s.name in self._last_init_elvs] or self._sumps
            scenario_names = list(self._sim_results.keys())
            init_elvs      = self._last_init_elvs or {}

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Summary Forecast"

            def _fill(hex_color):
                return PatternFill("solid", fgColor=hex_color.lstrip("#"))

            def _font(color="000000", bold=False, size=11):
                return Font(name="Segoe UI", size=size, bold=bold,
                            color=color.lstrip("#"))

            def _border():
                s = Side(style="thin", color="9DC3E6")
                return Border(left=s, right=s, top=s, bottom=s)

            C = Alignment(horizontal="center", vertical="center")
            L = Alignment(horizontal="left",   vertical="center")

            fixed_hdrs  = ["Act", "Top Mud", "Bottom Mud", "Final", "Water (m³)", "Mud (m³)"]
            sc_col_hdrs = []
            for sc in scenario_names:
                sc_col_hdrs += ["Water", "Mud"]

            all_col_hdrs = ["Sump"] + fixed_hdrs + sc_col_hdrs

            n_fixed  = len(fixed_hdrs)
            n_sc_tot = len(scenario_names) * 2

            ws.merge_cells(start_row=1, start_column=1, end_row=3, end_column=1)
            _c = ws.cell(1, 1, "Sump")
            _c.fill = _fill("4472C4"); _c.font = _font("FFFFFF", bold=True)
            _c.alignment = C; _c.border = _border()

            ws.merge_cells(start_row=1, start_column=2, end_row=1, end_column=1 + n_fixed)
            _c = ws.cell(1, 2, "Aktual")
            _c.fill = _fill("2563EB"); _c.font = _font("FFFFFF", bold=True)
            _c.alignment = C; _c.border = _border()

            fc_start = 2 + n_fixed
            fc_end   = 1 + n_fixed + n_sc_tot
            if scenario_names:
                ws.merge_cells(start_row=1, start_column=fc_start, end_row=1, end_column=fc_end)
                _c = ws.cell(1, fc_start, "Forecast")
                _c.fill = _fill("2563EB"); _c.font = _font("FFFFFF", bold=True)
                _c.alignment = C; _c.border = _border()

            ws.merge_cells(start_row=2, start_column=2, end_row=2, end_column=5)
            _c = ws.cell(2, 2, "Elv")
            _c.fill = _fill("1E3A8A"); _c.font = _font("FFFFFF", bold=True)
            _c.alignment = C; _c.border = _border()

            ws.merge_cells(start_row=2, start_column=6, end_row=2, end_column=7)
            _c = ws.cell(2, 6, "Volume (Pumping)")
            _c.fill = _fill("1E3A8A"); _c.font = _font("FFFFFF", bold=True)
            _c.alignment = C; _c.border = _border()

            ci = 8
            for sc in scenario_names:
                ws.merge_cells(start_row=2, start_column=ci, end_row=2, end_column=ci + 1)
                _c = ws.cell(2, ci, sc)
                _c.fill = _fill("1E3A8A"); _c.font = _font("FFFFFF", bold=True)
                _c.alignment = C; _c.border = _border()
                ci += 2

            for ci, lbl in enumerate(all_col_hdrs, start=1):
                if ci == 1:   # already merged (row 1–3, col 1) — skip
                    continue
                _c = ws.cell(3, ci, lbl)
                _c.fill = _fill("6890D0"); _c.font = _font("FFFFFF", bold=False)
                _c.alignment = C; _c.border = _border()

            for ri, sump in enumerate(sumps):
                row = 4 + ri
                bg = "DCE6F1" if ri % 2 == 0 else "FFFFFF"

                init_elv  = init_elvs.get(sump.name, sump.top_mud_m)
                v_init    = max(0.0, poly_eval(sump.poly_vol_coefs, init_elv))
                v_top_mud = max(0.0, poly_eval(sump.poly_vol_coefs, sump.top_mud_m))
                v_bot_mud = max(0.0, poly_eval(sump.poly_vol_coefs, sump.bottom_mud_m))
                water_vol = max(0.0, v_init - v_top_mud)
                mud_vol   = max(0.0, v_top_mud - v_bot_mud)

                data_vals = [
                    sump.name,
                    f"{init_elv:.3f}",
                    f"{sump.top_mud_m:.2f}",
                    f"{sump.bottom_mud_m:.1f}",
                    f"{sump.final_elv_m:.1f}",
                    f"{water_vol:,.1f}",
                    f"{mud_vol:,.1f}",
                ]
                for sc in scenario_names:
                    days = self._sim_results.get(sc, {}).get(sump.name, [])
                    ka = next((d for d in days if d.kandas),        None)
                    kl = next((d for d in days if d.kandas_lumpur), None)
                    data_vals.append(ka.date.strftime("%d %b") if ka else "—")
                    data_vals.append(kl.date.strftime("%d %b") if kl else "—")

                for ci, val in enumerate(data_vals, start=1):
                    _c = ws.cell(row, ci, val)
                    _c.fill = _fill(bg)
                    _c.font = _font("1A1A1A", bold=(ci == 1))
                    _c.alignment = L if ci == 1 else C
                    _c.border = _border()

            col_widths = [18, 8, 10, 14, 8, 13, 11] + [13, 15] * len(scenario_names)
            for ci, cw in enumerate(col_widths, start=1):
                ws.column_dimensions[get_column_letter(ci)].width = cw
            for r in [1, 2, 3]:
                ws.row_dimensions[r].height = 18

            wb.save(fp)
            messagebox.showinfo("Export complete", f"Saved:\n{fp}")
        except Exception as exc:
            messagebox.showerror("Export failed", f"Error:\n{exc}")


# ---------------------------------------------------------------------------
# Main application window
# ---------------------------------------------------------------------------

class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.controller = Controller()

        base = _ensure_user_dirs()
        self._dxf_dir = os.path.join(base, "DXF_Input")
        self._csv_dir = os.path.join(base, "CSV_Output")

        self.title("SUMPLEX — Multi-Sump Hydraulic Simulation")
        self.geometry("1340x780")
        self.minsize(1100, 660)

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=0)  # topbar fixed
        self.grid_rowconfigure(1, weight=1)  # tab content expands

        # ── IEA-style top bar ─────────────────────────────────────────────
        _NAVY  = "#1A2B4A"
        _TEAL  = "#00BDB0"
        _LIGHT = "#8FA8C8"

        topbar = tk.Frame(self, bg=_NAVY, height=96)
        topbar.grid(row=0, column=0, sticky="ew")
        topbar.grid_propagate(False)
        topbar.grid_columnconfigure(1, weight=1)

        # Logo — embedded PNG (132×72 px, base64-encoded)
        _LOGO_B64 = (
            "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"
            "8ydR/7Fn8D9gDTb9HzoJXgAAAABJRU5ErkJggg=="
        )
        # tk.PhotoImage supports PNG natively in Tk 8.6+ — no Pillow needed
        try:
            self._logo_photo = tk.PhotoImage(data=_LOGO_B64)
            logo_f = tk.Frame(topbar, bg=_NAVY)
            logo_f.grid(row=0, column=0, padx=(18, 0), pady=0, sticky="nsw")
            tk.Label(logo_f, image=self._logo_photo, bg=_NAVY,
                     anchor="center").pack(side="left", pady=12)
            _sub_f = tk.Frame(logo_f, bg=_NAVY)
            _sub_f.pack(side="left", fill="y", padx=(8, 0))
            tk.Label(_sub_f, text="MULTI-SUMP SIMULATION  by Patrick WL",
                     bg=_NAVY, fg=_LIGHT, font=("Segoe UI", 9)).pack(side="top", anchor="w", pady=(24, 0))
        except Exception:
            # Fallback: text logo
            logo_f = tk.Frame(topbar, bg=_NAVY)
            logo_f.grid(row=0, column=0, padx=(18, 0), pady=0, sticky="nsw")
            inner = tk.Frame(logo_f, bg=_NAVY)
            inner.pack(side="left", fill="y")
            row1 = tk.Frame(inner, bg=_NAVY)
            row1.pack(side="top", pady=(20, 0))
            lm = tk.Frame(row1, bg=_TEAL, width=36, height=36)
            lm.pack_propagate(False)
            lm.pack(side="left")
            tk.Label(lm, text="S", bg=_TEAL, fg=_NAVY,
                     font=("Segoe UI", 18, "bold")).place(relx=0.5, rely=0.5, anchor="center")
            tk.Label(row1, text="  SUMPLEX", bg=_NAVY, fg="white",
                     font=("Segoe UI", 22, "bold")).pack(side="left")
            tk.Label(inner, text="MULTI-SUMP SIMULATION  by Patrick WL",
                     bg=_NAVY, fg=_LIGHT, font=("Segoe UI", 9)).pack(side="top", anchor="w", padx=2)

        # Session status label — placed under New Session button (built later below)

        # Tab buttons (underline style)
        tabs_f = tk.Frame(topbar, bg=_NAVY)
        tabs_f.grid(row=0, column=1, sticky="")

        self._current_tab  = "Head Loss Calculator"
        self._tab_canvases = {}
        self._tab_wraps    = {}

        _TAB_W = {"Head Loss Calculator": 320, "Pump Simulation": 250, "Report": 150}

        for tn in ["Head Loss Calculator", "Pump Simulation", "Report"]:
            wrap = tk.Frame(tabs_f, bg=_NAVY)
            wrap.pack(side="left", fill="y")
            cv = tk.Canvas(wrap, bg=_NAVY, highlightthickness=0,
                           cursor="hand2", width=_TAB_W[tn], height=96)
            cv.pack(fill="both", expand=True)
            cv.bind("<Button-1>",  lambda e, t=tn: self._switch_tab(t))
            cv.bind("<Configure>", lambda e, c=cv, t=tn: self._redraw_tab(c, t))
            self._tab_canvases[tn] = cv
            self._tab_wraps[tn]    = wrap

        # New Session button + session-restored label (right column)
        ns_f = tk.Frame(topbar, bg=_NAVY)
        ns_f.grid(row=0, column=2, padx=14, pady=(30, 8), sticky="ne")
        self._new_session_btn = ctk.CTkButton(
            ns_f, text="↺  New Session",
            width=126, height=28,
            fg_color="#C00000", hover_color="#8B0000",
            font=ctk.CTkFont(size=10, weight="bold"),
            command=self._new_session)
        self._new_session_btn.pack()
        self._autosave_lbl = tk.Label(ns_f, text="", bg=_NAVY, fg="#5A7A9A",
                                      font=("Segoe UI", 8), anchor="e", justify="right")
        self._autosave_lbl.pack(pady=(4, 0))

        # Activate default tab styling
        self._switch_tab_style("Head Loss Calculator")

        # ── Tab content (CTkTabview with hidden built-in tab bar) ─────────
        self._tabview = ctk.CTkTabview(self, fg_color="white", border_width=0)
        self._tabview.grid(row=1, column=0, sticky="nsew", padx=0, pady=0)
        # Hide CTkTabview's built-in segmented button tab bar
        self._tabview.after(10, lambda: (
            self._tabview._segmented_button.grid_remove(),
            self._tabview.grid_rowconfigure(0, minsize=0, weight=0),
        ))

        hl_tab = self._tabview.add("Head Loss Calculator")
        hl_tab.grid_columnconfigure(0, weight=1)
        hl_tab.grid_rowconfigure(0, weight=1)

        ps_tab = self._tabview.add("Pump Simulation")
        ps_tab.grid_columnconfigure(0, weight=1)
        ps_tab.grid_rowconfigure(0, weight=1)

        rp_tab = self._tabview.add("Report")
        rp_tab.grid_columnconfigure(0, weight=1)
        rp_tab.grid_rowconfigure(0, weight=1)

        self._build_main_section(hl_tab)
        self._build_status_bar()

        self._pump_sim = PumpSimulationTab(ps_tab)
        self._pump_sim.grid(row=0, column=0, sticky="nsew")

        self._report_tab = ReportTab(rp_tab, get_pump_sim=lambda: self._pump_sim)
        self._report_tab.grid(row=0, column=0, sticky="nsew")

        self._set_calculation_controls_enabled(False)
        self._set_export_enabled(False)

        # ── Session persistence ───────────────────────────────────────────
        self._pump_sim._autosave_cb = self._autosave
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(300, self._autoload)   # load after UI is fully rendered

    # ── Tab switching ─────────────────────────────────────────────────────

    def _switch_tab(self, tab_name: str):
        self._tabview.set(tab_name)
        self._current_tab = tab_name
        self._switch_tab_style(tab_name)
        self._refresh_status_label()

    def _refresh_status_label(self):
        """Show 'Session restored' only for tabs that had data restored; else blank."""
        tab = self._current_tab
        restored = getattr(self, "_tab_restored", {})
        if tab in restored:
            self._autosave_lbl.configure(text=f"● Session restored {restored[tab]}")
        else:
            self._autosave_lbl.configure(text="")

    def _switch_tab_style(self, active: str):
        for tn, cv in self._tab_canvases.items():
            self._redraw_tab(cv, tn)

    def _redraw_tab(self, canvas, tab_name: str):
        w = canvas.winfo_width()
        h = canvas.winfo_height()
        if w <= 1 or h <= 1:
            return
        _NAVY  = "#1A2B4A"
        _TEAL  = "#00BDB0"
        _LIGHT = "#8FA8C8"
        is_active = tab_name == self._current_tab
        canvas.delete("all")
        if is_active:
            r   = 10
            top = h - 86   # 10px navy gap at the top
            # Rounded-top rectangle: flat bottom, rounded top-left + top-right
            canvas.create_rectangle(r,       top,     w - r, h, fill=_TEAL, outline=_TEAL)
            canvas.create_rectangle(0,       top + r, w,     h, fill=_TEAL, outline=_TEAL)
            canvas.create_arc(0,       top,         2*r,     top + 2*r, start=90, extent=90,
                              fill=_TEAL, outline=_TEAL)
            canvas.create_arc(w - 2*r, top, w,       top + 2*r, start=0,  extent=90,
                              fill=_TEAL, outline=_TEAL)
            canvas.create_text(w // 2, (top + h) // 2, text=tab_name,
                               font=("Segoe UI", 22, "bold"),
                               fill="white", anchor="center")
        else:
            canvas.create_text(w // 2, h // 2, text=tab_name,
                               font=("Segoe UI", 18),
                               fill=_LIGHT, anchor="center")

    # ── New Session ───────────────────────────────────────────────────────

    def _new_session(self):
        tab_name = self._current_tab
        if not messagebox.askyesno(
            "New Session",
            f"Clear everything in the  '{tab_name}'  tab?\n\n"
            "All loaded files, entries, and results will be removed.\n"
            "This cannot be undone.",
            icon="warning",
        ):
            return

        if tab_name == "Head Loss Calculator":
            self._reset_head_loss()
        elif tab_name == "Pump Simulation":
            self._pump_sim.reset()
            self._autosave()
        elif tab_name == "Report":
            self._report_tab.reset()

    # ── Session persistence ───────────────────────────────────────────────

    @staticmethod
    def _session_path() -> str:
        appdata = os.environ.get("APPDATA", os.path.expanduser("~"))
        folder  = os.path.join(appdata, "SUMPLEX")
        os.makedirs(folder, exist_ok=True)
        return os.path.join(folder, "session.json")

    def _serialize_head_loss(self) -> dict:
        """Capture Tab 1 input state. DXF path is absolute — gracefully skipped on reload if missing."""
        def _numeric(entry):
            """Save only if value is a real number, not a placeholder or empty string."""
            v = entry.get().strip()
            try:
                float(v)
                return v
            except (ValueError, TypeError):
                return None

        return {
            "dxf_path":      getattr(self.controller, "filepath", None),
            "flow":          _numeric(self.flow_entry),
            "flow_unit":     self.flow_unit.get() or None,
            "diameter":      _numeric(self.diameter_entry),
            "diameter_unit": self.diameter_unit.get() or None,
            "roughness":     _numeric(self.roughness_entry),
            "dxf_unit":      self.dxf_unit.get() or None,
            "head_unit":     self.head_unit.get() or None,
            "k90":           _numeric(self.k90_entry),
            "unit_system":   self.system_segment.get(),
            "pipeline_name": self.pipeline_combo.get(),
        }

    def _deserialize_head_loss(self, d: dict):
        """Restore Tab 1 inputs. Skips DXF reload silently if file no longer exists."""
        def _set(entry, val):
            if val is None:
                return
            # Entries may be in disabled state at startup — briefly enable so insert works
            entry.configure(state="normal")
            entry.delete(0, "end")
            entry.insert(0, str(val))

        sys = d.get("unit_system", "metric")
        self.system_segment.set(sys)
        self.on_system_changed(sys)   # sets unit combo defaults before overriding below

        _set(self.flow_entry,      d.get("flow"))
        _set(self.diameter_entry,  d.get("diameter"))
        _set(self.roughness_entry, d.get("roughness"))
        _set(self.k90_entry,       d.get("k90"))

        if d.get("flow_unit"):     self.flow_unit.set(d["flow_unit"])
        if d.get("diameter_unit"): self.diameter_unit.set(d["diameter_unit"])
        if d.get("dxf_unit"):      self.dxf_unit.set(d["dxf_unit"])
        if d.get("head_unit"):     self.head_unit.set(d["head_unit"])

        # Reload DXF only if the file still exists on this machine
        dxf_path = d.get("dxf_path")
        _dxf_ready = False
        if dxf_path and os.path.isfile(dxf_path):
            try:
                self.controller.load_dxf(dxf_path)
                self.file_label.configure(text=os.path.basename(dxf_path))
                names = [name for _, name in self.controller.list_pipelines()]
                if names:
                    self.pipeline_combo.configure(values=names)
                    target = d.get("pipeline_name")
                    self.pipeline_combo.set(target if target in names else names[0])
                    self.on_pipeline_selected(self.pipeline_combo.get())
                    self._set_calculation_controls_enabled(True)
                    _dxf_ready = True
            except Exception:
                pass   # DXF unreadable — start fresh for this field only

        # Re-run calculation to restore canvas, metric cards, results, and breakdown.
        # Guard: only fire if all required fields are valid numbers.
        if _dxf_ready:
            def _is_numeric(entry):
                try:
                    float(entry.get().strip())
                    return True
                except (ValueError, TypeError):
                    return False
            if _is_numeric(self.flow_entry) and _is_numeric(self.diameter_entry) \
                    and _is_numeric(self.roughness_entry):
                self.after(150, self.on_calculate)

    def _autosave(self):
        import json
        try:
            data = self._pump_sim.serialize()
            data["head_loss"] = self._serialize_head_loss()
            data["saved_at"]  = datetime.datetime.now().isoformat()
            with open(self._session_path(), "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            ts = datetime.datetime.now().strftime("%H:%M")
            self._tab_restored = {}   # clear restored state — session is now freshly saved
            self._autosave_lbl.configure(text=f"● Autosaved {ts}")
        except Exception:
            self._autosave_lbl.configure(text="● Save failed")

    def _autoload(self):
        import json
        path = self._session_path()
        if not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)

            # Suspend autosave during restore — pump_sim.deserialize triggers
            # _trigger_autosave internally, which would overwrite the session with
            # an empty head_loss state before the head_loss entries are restored.
            saved_cb = self._pump_sim._autosave_cb
            self._pump_sim._autosave_cb = None
            try:
                # Restore Tab 2 (pump simulation)
                if data.get("sumps") or data.get("sim_results"):
                    self._pump_sim.deserialize(data)

                # Restore Tab 1 (head loss calculator)
                if data.get("head_loss"):
                    self._deserialize_head_loss(data["head_loss"])
            finally:
                self._pump_sim._autosave_cb = saved_cb   # always re-enable

            # Track which tabs had data restored so the status label is tab-aware
            self._tab_restored = {}
            ts = data.get("saved_at", "")
            ts_str = "Session restored"
            if ts:
                try:
                    dt = datetime.datetime.fromisoformat(ts)
                    ts_str = dt.strftime("%d %b %H:%M")
                except Exception:
                    pass
            if data.get("sumps") or data.get("sim_results"):
                self._tab_restored["Pump Simulation"] = ts_str
            if data.get("head_loss"):
                self._tab_restored["Head Loss Calculator"] = ts_str
            self._refresh_status_label()
        except Exception:
            pass   # corrupt file — start fresh silently

    def _on_close(self):
        self._autosave()
        self.destroy()

    def _reset_head_loss(self):
        # Clear DXF state
        self._transform     = None
        self._dxf_epsg      = None
        self._basemap_path  = None
        self._basemap_pil   = None
        self._basemap_photo = None
        self._basemap_world_bbox = None
        # Reset topbar
        self.file_label.configure(text="No file loaded.")
        self.pipeline_combo.configure(values=["(load a DXF first)"])
        self.pipeline_combo.set("(load a DXF first)")
        # Clear canvas
        self._canvas.delete("all")
        self._draw_placeholder()
        # Clear input entries
        for entry in (self.flow_entry, self.diameter_entry,
                      self.roughness_entry, self.k90_entry):
            entry.delete(0, "end")
        # Clear results / status
        self._set_calculation_controls_enabled(False)
        self._set_export_enabled(False)
        self.status_label.configure(text="Session cleared.")

    # ──────────────────────────────────────────────────────────────────────
    # Top bar — file load + pipeline selector (full width)
    # ──────────────────────────────────────────────────────────────────────

    def _build_topbar(self, parent):
        _NAVY  = "#1A2B4A"
        _PANEL = "#F5F7FA"
        _SEP   = "#D1D9E6"

        frame = ctk.CTkFrame(parent, fg_color=_PANEL, corner_radius=0)
        frame.grid(row=0, column=0, sticky="ew")

        # Load DXF — navy fill, compact
        ctk.CTkButton(
            frame, text="Load DXF", command=self.on_load_dxf,
            fg_color=_NAVY, hover_color="#0F1E35", text_color="white",
            height=28, font=ctk.CTkFont(size=11, weight="bold"),
        ).pack(side="left", padx=(PAD, 8), pady=6)

        # Filename label
        self.file_label = ctk.CTkLabel(
            frame, text="No file loaded.", anchor="w",
            font=ctk.CTkFont(size=11), text_color="gray55")
        self.file_label.pack(side="left", pady=6)

        # Bottom separator
        tk.Frame(frame, bg=_SEP, height=1).place(relx=0, rely=1.0, anchor="sw", relwidth=1.0)

    def on_load_dxf(self):
        filepath = filedialog.askopenfilename(
            parent=self,
            title="Select a DXF file",
            initialdir=self._dxf_dir,
            filetypes=[("DXF files", "*.dxf"), ("All files", "*.*")],
        )
        if not filepath:
            return
        try:
            parse_result = self.controller.load_dxf(filepath)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Could not read DXF", str(exc))
            self.pipeline_canvas.clear()
            return

        self.file_label.configure(text=os.path.basename(filepath))
        names = [name for _, name in self.controller.list_pipelines()]
        if not names:
            self.pipeline_combo.configure(values=["(no usable polylines found)"])
            self.pipeline_combo.set("(no usable polylines found)")
            self._set_calculation_controls_enabled(False)
            self.pipeline_canvas.clear()
        else:
            self.pipeline_combo.configure(values=names)
            self.pipeline_combo.set(names[0])
            self.controller.select_pipeline(0)
            self._set_calculation_controls_enabled(True)
            self.pipeline_canvas.draw_pipeline(self.controller.selected_pipeline.points)

        self._set_export_enabled(False)
        self.results_box.configure(state="normal")
        self.results_box.delete("1.0", "end")
        self.results_box.configure(state="disabled")
        self.breakdown_panel.clear()
        self._refresh_status(parse_result.warnings + self.controller.selected_pipeline_warnings())

    def on_pipeline_selected(self, _value=None):
        names    = [name for _, name in self.controller.list_pipelines()]
        selected = self.pipeline_combo.get()
        if selected not in names:
            return
        index = names.index(selected)
        self.controller.select_pipeline(index)
        self._set_export_enabled(False)
        self.pipeline_canvas.draw_pipeline(self.controller.selected_pipeline.points)
        self.breakdown_panel.clear()
        notes = list(self.controller.status_notes()) + self.controller.selected_pipeline_warnings()
        self._refresh_status(notes)

    # ──────────────────────────────────────────────────────────────────────
    # Main section — 50/50 split: inputs+results+breakdown | DXF preview
    # ──────────────────────────────────────────────────────────────────────

    def _build_main_section(self, parent):
        outer = ctk.CTkFrame(parent, fg_color="transparent")
        outer.grid(row=0, column=0, sticky="nsew")
        outer.grid_rowconfigure(0, weight=1)
        # left ~40%, right ~60% — uniform forces the ratio regardless of content width
        outer.grid_columnconfigure(0, weight=40, uniform="split")
        outer.grid_columnconfigure(1, weight=60, uniform="split")

        # ── left column: Load DXF bar + mid row (inputs | results) + breakdown ──
        left = ctk.CTkFrame(outer, fg_color="transparent")
        left.grid(row=0, column=0, sticky="nsew", padx=(PAD, PAD // 2), pady=PAD)
        left.grid_rowconfigure(1, weight=1)   # mid row expands
        left.grid_rowconfigure(2, weight=1)   # breakdown expands
        left.grid_columnconfigure(0, weight=1)

        self._build_load_bar(left)
        self._build_mid_row(left)
        self._build_breakdown_row(left)

        # ── right column: DXF preview with padding ─────────────────────────
        self.pipeline_canvas = PipelineCanvas(outer)
        self.pipeline_canvas.grid(row=0, column=1, sticky="nsew",
                                  padx=(PAD // 2, PAD), pady=PAD)

    def _build_load_bar(self, parent):
        """Slim Load DXF bar — row 0 of left column."""
        _NAVY  = "#1A2B4A"
        _SLATE = "#4A7FB5"
        _SEP   = "#D1D9E6"

        bar = ctk.CTkFrame(parent, fg_color=("white", "#242424"),
                           corner_radius=6, border_width=1,
                           border_color=("gray85", "gray30"))
        bar.grid(row=0, column=0, sticky="ew", pady=(0, PAD // 2))

        # Load DXF button
        ctk.CTkButton(
            bar, text="Load DXF", command=self.on_load_dxf,
            fg_color=_NAVY, hover_color="#0F1E35", text_color="white",
            height=26, font=ctk.CTkFont(size=11, weight="bold"),
        ).pack(side="left", padx=(8, 6), pady=6)

        # Divider
        tk.Frame(bar, bg=_SEP, width=1).pack(side="left", fill="y", pady=4)

        # Pipeline label + combo
        ctk.CTkLabel(bar, text="Pipeline:", anchor="w",
                     font=ctk.CTkFont(size=11), text_color=_SLATE,
                     ).pack(side="left", padx=(8, 4), pady=6)
        self.pipeline_combo = ctk.CTkComboBox(
            bar, values=["(load a DXF first)"], command=self.on_pipeline_selected,
            height=26, font=ctk.CTkFont(size=11))
        self.pipeline_combo.set("(load a DXF first)")
        self.pipeline_combo.pack(side="left", padx=(0, 8), pady=6, expand=True, fill="x")

        # Divider
        tk.Frame(bar, bg=_SEP, width=1).pack(side="left", fill="y", pady=4)

        # Filename label
        self.file_label = ctk.CTkLabel(
            bar, text="No file loaded.", anchor="w",
            font=ctk.CTkFont(size=11), text_color="gray55")
        self.file_label.pack(side="left", padx=8, pady=6)

    def _build_mid_row(self, parent):
        """Row 1: Pipeline Inputs (40%) | Results (60%) side by side."""
        _NAVY  = "#1A2B4A"
        _TEAL  = "#00BDB0"
        _SLATE = "#4A7FB5"

        mid = ctk.CTkFrame(parent, fg_color="transparent")
        mid.grid(row=1, column=0, sticky="nsew", pady=(0, PAD // 2))
        mid.grid_rowconfigure(0, weight=1)
        mid.grid_columnconfigure(0, weight=40)
        mid.grid_columnconfigure(1, weight=60)

        # ── Pipeline Inputs card (left, 40%) ─────────────────────────────
        card = ctk.CTkFrame(mid, fg_color=("white", "#242424"),
                            corner_radius=8, border_width=1,
                            border_color=("gray85", "gray30"))
        card.grid(row=0, column=0, sticky="nsew", padx=(0, PAD // 2))

        tk.Frame(card, bg=_NAVY, height=3).pack(fill="x")
        ctk.CTkLabel(card, text="PIPELINE INPUTS",
                     font=ctk.CTkFont(size=10, weight="bold"),
                     text_color=_NAVY).pack(anchor="w", padx=10, pady=(8, 2))

        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.pack(fill="x", padx=10, pady=(0, 10))
        inner.grid_columnconfigure(1, weight=1)

        _lbl = dict(anchor="w", font=ctk.CTkFont(size=11), text_color=_SLATE)
        _sub = dict(anchor="w", font=ctk.CTkFont(size=10), text_color="gray55")

        # Unit system toggle
        ctk.CTkLabel(inner, text="Units:", **_lbl).grid(
            row=0, column=0, sticky="w", pady=3)
        self.system_segment = ctk.CTkSegmentedButton(
            inner, values=["metric", "imperial"],
            command=self.on_system_changed,
            height=26, font=ctk.CTkFont(size=11))
        self.system_segment.set("metric")
        self.system_segment.grid(row=0, column=1, columnspan=2, sticky="w",
                                 padx=(8, 0), pady=3)

        # Flow
        ctk.CTkLabel(inner, text="Flow (Q):", **_lbl).grid(
            row=1, column=0, sticky="w", pady=3)
        self.flow_entry = ctk.CTkEntry(inner, placeholder_text="e.g. 350",
                                       height=28, font=ctk.CTkFont(size=11))
        self.flow_entry.grid(row=1, column=1, sticky="ew", padx=(8, 4), pady=3)
        self.flow_unit = ctk.CTkComboBox(inner, values=list(units.FLOW_UNITS),
                                         width=72, height=28, font=ctk.CTkFont(size=11))
        self.flow_unit.grid(row=1, column=2, pady=3)

        # Diameter
        ctk.CTkLabel(inner, text="Diameter (D):", **_lbl).grid(
            row=2, column=0, sticky="w", pady=3)
        self.diameter_entry = ctk.CTkEntry(inner, placeholder_text="e.g. 300",
                                           height=28, font=ctk.CTkFont(size=11))
        self.diameter_entry.grid(row=2, column=1, sticky="ew", padx=(8, 4), pady=3)
        self.diameter_unit = ctk.CTkComboBox(inner, values=list(units.DIAMETER_UNITS),
                                             width=72, height=28, font=ctk.CTkFont(size=11))
        self.diameter_unit.grid(row=2, column=2, pady=3)

        # Roughness
        ctk.CTkLabel(inner, text="Roughness (ε):", **_lbl).grid(
            row=3, column=0, sticky="w", pady=3)
        self.roughness_entry = ctk.CTkEntry(inner, placeholder_text="e.g. 0.007",
                                            height=28, font=ctk.CTkFont(size=11))
        self.roughness_entry.grid(row=3, column=1, sticky="ew", padx=(8, 4), pady=3)
        ctk.CTkLabel(inner, text="mm", **_sub).grid(
            row=3, column=2, sticky="w", padx=4, pady=3)

        # DXF units
        ctk.CTkLabel(inner, text="DXF units:", **_lbl).grid(
            row=4, column=0, sticky="w", pady=3)
        self.dxf_unit = ctk.CTkComboBox(inner, values=list(units.DXF_LENGTH_UNITS),
                                        width=72, height=28, font=ctk.CTkFont(size=11))
        self.dxf_unit.grid(row=4, column=1, sticky="w", padx=(8, 4), pady=3)

        # Head output unit
        ctk.CTkLabel(inner, text="Head out:", **_lbl).grid(
            row=5, column=0, sticky="w", pady=3)
        self.head_unit = ctk.CTkComboBox(inner, values=list(units.HEAD_UNITS),
                                         width=72, height=28, font=ctk.CTkFont(size=11))
        self.head_unit.grid(row=5, column=1, sticky="w", padx=(8, 4), pady=3)

        # K90
        ctk.CTkLabel(inner, text="K90 (elbow):", **_lbl).grid(
            row=6, column=0, sticky="w", pady=3)
        self.k90_entry = ctk.CTkEntry(inner, placeholder_text="0.30",
                                      height=28, font=ctk.CTkFont(size=11))
        self.k90_entry.insert(0, "0.30")
        self.k90_entry.grid(row=6, column=1, sticky="w", padx=(8, 4), pady=3)

        # Buttons
        btn_frame = ctk.CTkFrame(inner, fg_color="transparent")
        btn_frame.grid(row=7, column=0, columnspan=3, sticky="w", pady=(10, 0))
        self.calculate_btn = ctk.CTkButton(
            btn_frame, text="Calculate", command=self.on_calculate,
            fg_color=_TEAL, hover_color="#009E92",
            text_color="white", text_color_disabled="white",
            height=30, font=ctk.CTkFont(size=12, weight="bold"))
        self.calculate_btn.pack(side="left", padx=(0, 8))
        self.export_btn = ctk.CTkButton(
            btn_frame, text="Export CSV", command=self.on_export_csv,
            fg_color="transparent", border_width=1,
            border_color=("gray65", "gray50"),
            text_color=(_NAVY, "white"), hover_color=("gray90", "gray35"),
            height=30, font=ctk.CTkFont(size=11))
        self.export_btn.pack(side="left")

        self.on_system_changed("metric")

        # ── Results card (right, 60%) ─────────────────────────────────────
        results_frame = ctk.CTkFrame(mid, fg_color=("white", "#242424"),
                                     corner_radius=8, border_width=1,
                                     border_color=("gray85", "gray30"))
        results_frame.grid(row=0, column=1, sticky="nsew", padx=(PAD // 2, 0))
        results_frame.grid_rowconfigure(3, weight=1)
        results_frame.grid_columnconfigure(0, weight=1)

        tk.Frame(results_frame, bg=_NAVY, height=3).grid(row=0, column=0, sticky="ew")
        ctk.CTkLabel(results_frame, text="RESULTS",
                     font=ctk.CTkFont(size=10, weight="bold"),
                     text_color=_NAVY).grid(row=1, column=0, padx=10, pady=(6, 2), sticky="w")

        # Metric sub-cards
        metrics_row = ctk.CTkFrame(results_frame, fg_color="transparent")
        metrics_row.grid(row=2, column=0, sticky="ew", padx=10, pady=(0, 6))
        metrics_row.grid_columnconfigure((0, 1, 2), weight=1)

        def _metric_card(parent, col, label):
            c = ctk.CTkFrame(parent, fg_color="#F5F7FA",
                             corner_radius=6, border_width=1, border_color="#D1D9E6")
            c.grid(row=0, column=col, sticky="ew", padx=(0 if col == 0 else 4, 0))
            ctk.CTkLabel(c, text=label,
                         font=ctk.CTkFont(size=9), text_color="gray55").pack(pady=(6, 0))
            val = ctk.CTkLabel(c, text="—",
                               font=ctk.CTkFont(size=13, weight="bold"),
                               text_color=_NAVY)
            val.pack(pady=(0, 6))
            return val

        self._metric_head_loss = _metric_card(metrics_row, 0, "Total Head Loss")
        self._metric_velocity  = _metric_card(metrics_row, 1, "Avg Velocity")
        self._metric_length    = _metric_card(metrics_row, 2, "Total Length")

        self.results_box = ctk.CTkTextbox(results_frame, wrap="word",
                                          font=ctk.CTkFont(size=11))
        self.results_box.grid(row=3, column=0, sticky="nsew", padx=10, pady=(0, 10))
        self.results_box.configure(state="disabled")

    def _build_bottom_left(self, parent):
        """Bottom-left: Results (C) | Breakdown table (D) side by side."""
        _NAVY  = "#1A2B4A"
        _TEAL  = "#00BDB0"
        _SLATE = "#4A7FB5"

        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.grid(row=1, column=0, sticky="nsew")
        row.grid_rowconfigure(0, weight=1)
        row.grid_columnconfigure(0, weight=1)
        row.grid_columnconfigure(1, weight=1)

        # Results card (C)
        results_frame = ctk.CTkFrame(row, fg_color=("white", "#242424"),
                                     corner_radius=8, border_width=1,
                                     border_color=("gray85", "gray30"))
        results_frame.grid(row=0, column=0, sticky="nsew", padx=(0, PAD // 2))
        results_frame.grid_rowconfigure(2, weight=1)
        results_frame.grid_columnconfigure(0, weight=1)

        # Navy accent + title
        tk.Frame(results_frame, bg=_NAVY, height=3).grid(row=0, column=0, sticky="ew")
        ctk.CTkLabel(results_frame, text="RESULTS",
                     font=ctk.CTkFont(size=10, weight="bold"),
                     text_color=_NAVY).grid(row=1, column=0, padx=10, pady=(6, 2), sticky="w")

        # Metric summary sub-cards
        metrics_row = ctk.CTkFrame(results_frame, fg_color="transparent")
        metrics_row.grid(row=2, column=0, sticky="ew", padx=10, pady=(0, 6))
        metrics_row.grid_columnconfigure((0, 1, 2), weight=1)

        def _metric_card(parent, col, label):
            card = ctk.CTkFrame(parent, fg_color="#F5F7FA",
                                corner_radius=6, border_width=1, border_color="#D1D9E6")
            card.grid(row=0, column=col, sticky="ew",
                      padx=(0 if col == 0 else 4, 0))
            ctk.CTkLabel(card, text=label,
                         font=ctk.CTkFont(size=9), text_color="gray55").pack(pady=(6, 0))
            val_lbl = ctk.CTkLabel(card, text="—",
                                   font=ctk.CTkFont(size=13, weight="bold"),
                                   text_color=_NAVY)
            val_lbl.pack(pady=(0, 6))
            return val_lbl

        self._metric_head_loss = _metric_card(metrics_row, 0, "Total Head Loss")
        self._metric_velocity  = _metric_card(metrics_row, 1, "Avg Velocity")
        self._metric_length    = _metric_card(metrics_row, 2, "Total Length")

        self.results_box = ctk.CTkTextbox(results_frame, wrap="word",
                                          font=ctk.CTkFont(size=11))
        self.results_box.grid(row=3, column=0, sticky="nsew", padx=10, pady=(0, 10))
        self.results_box.configure(state="disabled")

    def _build_breakdown_row(self, parent):
        """Row 2: Breakdown panel full width of left column."""
        self.breakdown_panel = BreakdownPanel(parent)
        self.breakdown_panel.grid(row=2, column=0, sticky="nsew")

    def on_system_changed(self, system):
        preset = units.SYSTEM_PRESETS.get(system)
        if not preset:
            return
        self.flow_unit.set(preset["flow"])
        self.diameter_unit.set(preset["diameter"])
        self.dxf_unit.set(preset["dxf"])
        self.head_unit.set(preset["head"])

    def on_calculate(self):
        try:
            display = self.controller.calculate(
                flow=self.flow_entry.get(),
                flow_unit=self.flow_unit.get(),
                diameter=self.diameter_entry.get(),
                diameter_unit=self.diameter_unit.get(),
                roughness_mm=self.roughness_entry.get(),
                dxf_unit=self.dxf_unit.get(),
                k90=self.k90_entry.get() or "0.30",
                head_unit=self.head_unit.get(),
            )
        except ValueError as exc:
            messagebox.showerror("Calculation error", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Unexpected error", str(exc))
            return

        text = self.controller.format_results(display)
        self.results_box.configure(state="normal")
        self.results_box.delete("1.0", "end")
        self.results_box.insert("1.0", text)
        self.results_box.configure(state="disabled")
        self._set_export_enabled(True)

        # Update metric summary cards
        hu = display.get("head_unit", "m")
        tdh      = display.get("tdh", 0.0)
        avg_vel  = display.get("velocity", 0.0)
        st = self.controller.last_result.state_table
        total_len = float(st["length"].sum()) if st is not None and "length" in st.columns else 0.0
        self._metric_head_loss.configure(text=f"{tdh:.2f} {hu}")
        self._metric_velocity.configure(text=f"{avg_vel:.2f} m/s")
        self._metric_length.configure(text=f"{total_len:.1f} m")

        self.pipeline_canvas.draw_with_results(
            self.controller.selected_pipeline.points,
            self.controller.last_result.state_table,
            display["head_unit"],
        )

        diameter_m = units.diameter_to_si(
            float(self.diameter_entry.get()), self.diameter_unit.get()
        )
        self.breakdown_panel.update_data(
            state_table=self.controller.last_result.state_table,
            velocity_ms=display["velocity"],
            friction_f=display["friction_factor"],
            diameter_m=diameter_m,
            head_unit=display["head_unit"],
        )

    def on_export_csv(self):
        filepath = filedialog.asksaveasfilename(
            parent=self,
            title="Export segment table as CSV",
            initialdir=self._csv_dir,
            defaultextension=".csv",
            filetypes=[("CSV files", "*.csv")],
        )
        if not filepath:
            return
        try:
            self.controller.export_csv(filepath)
        except ValueError as exc:
            messagebox.showerror("Export error", str(exc))
            return
        messagebox.showinfo("Export complete", f"Saved: {filepath}")

    # ──────────────────────────────────────────────────────────────────────
    # Status bar
    # ──────────────────────────────────────────────────────────────────────

    def _build_status_bar(self):
        self.status_label = ctk.CTkLabel(
            self, text="", anchor="w", justify="left", text_color="gray60"
        )
        self.status_label.grid(
            row=2, column=0, sticky="ew", padx=PAD, pady=(0, PAD)
        )

    def _refresh_status(self, notes):
        notes = [n for n in notes if n]
        self.status_label.configure(text="\n".join(notes) if notes else "")

    # ──────────────────────────────────────────────────────────────────────
    # Helpers
    # ──────────────────────────────────────────────────────────────────────

    def _set_calculation_controls_enabled(self, enabled):
        state = "normal" if enabled else "disabled"
        for widget in (
            self.flow_entry, self.flow_unit, self.diameter_entry, self.diameter_unit,
            self.roughness_entry, self.dxf_unit, self.head_unit, self.k90_entry,
            self.calculate_btn,
        ):
            widget.configure(state=state)

    def _set_export_enabled(self, enabled):
        self.export_btn.configure(state="normal" if enabled else "disabled")


# ══════════════════════════════════════════════════════════════════════════════
# Report Tab
# ══════════════════════════════════════════════════════════════════════════════

import json
import threading
import tempfile

_REPORT_SETTINGS_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".report_settings.json"
)

_DEFAULT_SETTINGS: dict = {
    "ewh_xlsx_path": "",
    "ewh_sheet_url": "",        # Debit sheet URL (fallback if no local file)
    "debit_xlsx_path": "",      # Local xlsx for debit (overrides URL)
    "rain_elv_sheet_url": "",   # Rain & Elevation sheet URL (fallback)
    "rain_xlsx_path": "",       # Local xlsx for rain & elevation (overrides URL)
    "pumps_by_sump": {},        # {sump_name: {actual: [...], whatif: [...]}}
}


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Report UI helpers
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

class _ACDropdown:
    """Floating autocomplete Listbox positioned below an entry widget."""

    def __init__(self, root: tk.Tk, anchor: ctk.CTkEntry,
                 items: list[str], on_select):
        self._on_select = on_select
        self._popup = tk.Toplevel(root)
        self._popup.overrideredirect(True)
        self._popup.attributes("-topmost", True)

        h = min(len(items), 8)
        self._lb = tk.Listbox(
            self._popup, height=h,
            selectmode=tk.SINGLE,
            font=("Segoe UI", 9),
            relief="solid", bd=1,
            activestyle="none",
            bg="#2b2b2b", fg="#ffffff",
            selectbackground="#2E74B5",
            selectforeground="#ffffff",
        )
        self._lb.pack(fill="both", expand=True)
        for item in items:
            self._lb.insert("end", item)

        self._lb.bind("<ButtonRelease-1>", self._pick)
        self._lb.bind("<Return>",          self._pick)

        anchor.update_idletasks()
        x = anchor.winfo_rootx()
        y = anchor.winfo_rooty() + anchor.winfo_height()
        w = max(anchor.winfo_width(), 200)
        self._popup.geometry(f"{w}x{h * 22 + 4}+{x}+{y}")
        self._popup.lift()

    def _pick(self, _event=None):
        sel = self._lb.curselection()
        if sel:
            val = self._lb.get(sel[0])
            self.destroy()
            self._on_select(val)

    def focus_list(self):
        try:
            self._lb.focus_set()
            self._lb.selection_set(0)
            self._lb.activate(0)
        except tk.TclError:
            pass

    def destroy(self):
        try:
            self._popup.destroy()
        except tk.TclError:
            pass


class _WhatIfPumpDialog(ctk.CTkToplevel):
    """Popup to enter specs for a what-if pump."""

    def __init__(self, parent, pump_id: str, sump_names: list[str], on_save):
        super().__init__(parent)
        self.title(f"What-If Pump: {pump_id}")
        self.resizable(False, False)
        self._on_save = on_save
        self.grab_set()
        self.after(50, self.lift)

        f = ctk.CTkFrame(self, fg_color="transparent")
        f.pack(padx=24, pady=20, fill="both")
        f.grid_columnconfigure(1, weight=1)

        fields = [
            ("Pump ID:",             "_pid_var",   pump_id),
            ("Sump:",                "_sump_var",  sump_names[0] if sump_names else ""),
            ("Flow rate (m³/h):",    "_debit_var", "500"),
            ("Plan EWH (jam/day):",  "_ewh_var",   "14"),
        ]
        for ri, (lbl, attr, default) in enumerate(fields):
            ctk.CTkLabel(f, text=lbl, anchor="w", width=140).grid(
                row=ri, column=0, sticky="w", pady=5)
            var = tk.StringVar(value=default)
            setattr(self, attr, var)
            if attr == "_sump_var" and sump_names:
                ctk.CTkComboBox(f, values=sump_names, variable=var,
                                width=180).grid(row=ri, column=1, sticky="ew", pady=5)
            else:
                ctk.CTkEntry(f, textvariable=var, width=180).grid(
                    row=ri, column=1, sticky="ew", pady=5)

        ctk.CTkButton(f, text="Add Pump", command=self._save).grid(
            row=len(fields), column=0, columnspan=2, sticky="ew", pady=(14, 0))

    def _save(self):
        try:
            debit = float(self._debit_var.get())
            ewh   = float(self._ewh_var.get())
        except ValueError:
            messagebox.showwarning("Invalid", "Flow rate and EWH must be numbers.", parent=self)
            return
        self._on_save({
            "pump_id":   self._pid_var.get().strip(),
            "sump_name": self._sump_var.get(),
            "debit_m3h": debit,
            "plan_ewh":  ewh,
        })
        self.destroy()


class _ManualDataDialog(ctk.CTkToplevel):
    """Popup for manually entering daily rain / elevation / pump EWH & debit."""

    def __init__(self, parent, dates: list[datetime.date],
                 pump_ids: list[str], on_save):
        super().__init__(parent)
        self.title("Manual Data Entry")
        self.geometry("980x480")
        self._dates    = dates
        self._pump_ids = pump_ids
        self._on_save  = on_save
        self.grab_set()
        self.after(50, self.lift)

        # Top: sump name
        top_f = ctk.CTkFrame(self, fg_color="transparent")
        top_f.pack(fill="x", padx=12, pady=(10, 4))
        ctk.CTkLabel(top_f, text="Sump name:").pack(side="left", padx=(0, 8))
        self._sump_var = tk.StringVar(value="")
        ctk.CTkEntry(top_f, textvariable=self._sump_var,
                     width=110, placeholder_text="e.g. CW").pack(side="left")
        ctk.CTkLabel(top_f, text="(for elevation column)",
                     font=("Segoe UI", 9), text_color="gray").pack(side="left", padx=8)

        # Two-direction scrollable canvas
        container = tk.Frame(self)
        container.pack(fill="both", expand=True, padx=12, pady=4)

        v_sb = ttk.Scrollbar(container, orient="vertical")
        h_sb = ttk.Scrollbar(container, orient="horizontal")
        canvas = tk.Canvas(container, yscrollcommand=v_sb.set,
                           xscrollcommand=h_sb.set,
                           bg=self._canvas_bg())
        v_sb.config(command=canvas.yview)
        h_sb.config(command=canvas.xview)
        v_sb.pack(side="right",  fill="y")
        h_sb.pack(side="bottom", fill="x")
        canvas.pack(side="left", fill="both", expand=True)

        inner = tk.Frame(canvas, bg=self._canvas_bg())
        cwin  = canvas.create_window(0, 0, window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda e: canvas.configure(scrollregion=canvas.bbox("all")))

        # Column headers
        base_cols  = ["Date", "Rain (mm)", "Elevation"]
        pump_cols  = []
        for pid in pump_ids:
            pump_cols += [f"{pid}\nEWH", f"{pid}\nDebit", f"{pid}\nBD", f"{pid}\nSTB"]
        all_cols = base_cols + pump_cols

        bg = self._canvas_bg()
        fg = self._canvas_fg()
        for ci, col in enumerate(all_cols):
            tk.Label(inner, text=col, font=("Segoe UI", 8, "bold"),
                     width=9, anchor="center", bg=bg, fg=fg,
                     relief="groove", bd=1).grid(row=0, column=ci, padx=1, pady=1)

        self._entries: list[dict] = []
        for ri, d in enumerate(dates, start=1):
            row_data: dict = {}
            tk.Label(inner, text=d.strftime("%d-%b"), width=7,
                     font=("Segoe UI", 8), bg=bg, fg=fg).grid(row=ri, column=0, padx=1, pady=1)
            ci = 1
            for key in ("rain", "elv"):
                e = tk.Entry(inner, width=9, font=("Segoe UI", 8))
                e.grid(row=ri, column=ci, padx=1, pady=1); ci += 1
                row_data[key] = e
            row_data["pump"] = {}
            for pid in pump_ids:
                pump_row = {}
                for field in ("ewh", "debit", "bd", "stb"):
                    e = tk.Entry(inner, width=9, font=("Segoe UI", 8))
                    e.grid(row=ri, column=ci, padx=1, pady=1); ci += 1
                    pump_row[field] = e
                row_data["pump"][pid] = pump_row
            self._entries.append(row_data)

        ctk.CTkButton(self, text="Save & Close", command=self._save).pack(pady=8)

    @staticmethod
    def _canvas_bg():
        return "#2b2b2b" if ctk.get_appearance_mode() == "Dark" else "#ffffff"

    @staticmethod
    def _canvas_fg():
        return "#ffffff" if ctk.get_appearance_mode() == "Dark" else "#000000"

    def _save(self):
        def _f(e):
            try:
                return float(e.get()) if e.get().strip() else 0.0
            except ValueError:
                return 0.0

        sump_name = self._sump_var.get().strip() or "Default"
        rain_data: dict[datetime.date, float] = {}
        elv_data:  dict[datetime.date, float] = {}
        pump_data: dict[str, dict] = {pid: {} for pid in self._pump_ids}

        for d, row in zip(self._dates, self._entries):
            rain_data[d] = _f(row["rain"])
            elv_data[d]  = _f(row["elv"])
            for pid in self._pump_ids:
                pr = row["pump"].get(pid, {})
                pump_data[pid][d] = {
                    "ewh":          _f(pr.get("ewh")),
                    "debit_actual": _f(pr.get("debit")),
                    "breakdown":    _f(pr.get("bd")),
                    "standby":      _f(pr.get("stb")),
                    "debit_plan":   0.0,
                }

        self._on_save({
            "rain":      rain_data,
            "elevation": {sump_name: elv_data},
            "pump_data": pump_data,
        })
        self.destroy()


def _make_chip(parent: ctk.CTkFrame, label: str, color: str, on_remove):
    """Create a removable chip widget inside *parent*."""
    chip = ctk.CTkFrame(parent, fg_color=color, corner_radius=6)
    chip.pack(side="left", padx=(0, 4), pady=3)
    ctk.CTkLabel(chip, text=label, text_color="white",
                 font=("Segoe UI", 8)).pack(side="left", padx=(6, 0))
    ctk.CTkButton(chip, text="✕", width=22, height=20,
                  fg_color=color, hover_color="#555555",
                  text_color="white", font=("Segoe UI", 8),
                  command=on_remove).pack(side="left", padx=(2, 2))


class _SumpPumpPanel(ctk.CTkFrame):
    """Per-sump panel: Actual chips + What-If chips with typeahead entries."""

    def __init__(self, parent, sump_name: str, report_tab, **kw):
        super().__init__(parent, **kw)
        self._sump_name = sump_name
        self._rt        = report_tab   # back-ref for autocomplete
        self._actual_ids: list[str]    = []
        self._whatif_pumps: list[dict] = []
        self.grid_columnconfigure(0, weight=1)
        self._build()

    def _build(self):
        # Sump name header row with "Actual ▸" and "What-If ▸" labels inline
        hdr = ctk.CTkFrame(self, fg_color="#1F3864", corner_radius=4)
        hdr.grid(row=0, column=0, sticky="ew", padx=0, pady=(0, 2))
        hdr.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(hdr, text=self._sump_name, anchor="w",
                     font=("Segoe UI", 9, "bold"),
                     fg_color="transparent", text_color="white").grid(
            row=0, column=0, sticky="w", padx=6, pady=2)

        # Actual
        act_row = ctk.CTkFrame(self, fg_color="transparent")
        act_row.grid(row=1, column=0, sticky="ew", padx=4, pady=(0, 1))
        act_row.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(act_row, text="Act:", width=28, anchor="w",
                     font=("Segoe UI", 8), text_color="gray").grid(row=0, column=0)
        self._actual_chips = ctk.CTkFrame(act_row, fg_color="transparent", height=22)
        self._actual_chips.grid(row=0, column=1, sticky="ew")
        self._actual_entry = ctk.CTkEntry(self, height=24,
                                           placeholder_text="Pump IDs (comma-sep.) + Enter…")
        self._actual_entry.grid(row=2, column=0, sticky="ew", padx=4, pady=(0, 2))
        self._actual_entry.bind("<Return>",     lambda e: self._add_actual_typed())
        self._actual_entry.bind("<KeyRelease>", lambda e: self._rt._on_ac_type(
            self._actual_entry, self._pick_actual,
            on_multi=self._add_actual_multi))
        self._actual_entry.bind("<BackSpace>",
            lambda e: self._backspace_remove_actual(e))
        self._actual_entry.bind("<Down>",   lambda e: self._rt._focus_ac())
        self._actual_entry.bind("<FocusOut>", lambda e: self.after(300, self._rt._maybe_hide_ac))
        self._actual_entry.bind("<Escape>",  lambda e: self._rt._hide_ac())

        # What-If
        wi_row = ctk.CTkFrame(self, fg_color="transparent")
        wi_row.grid(row=3, column=0, sticky="ew", padx=4, pady=(1, 0))
        wi_row.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(wi_row, text="W-If:", width=28, anchor="w",
                     font=("Segoe UI", 8), text_color="#0F6E56").grid(row=0, column=0)
        self._whatif_chips = ctk.CTkFrame(wi_row, fg_color="transparent", height=22)
        self._whatif_chips.grid(row=0, column=1, sticky="ew")
        self._whatif_entry = ctk.CTkEntry(self, height=24,
                                           placeholder_text="Pump ID + Enter (adds specs dialog)…")
        self._whatif_entry.grid(row=4, column=0, sticky="ew", padx=4, pady=(0, 4))
        self._whatif_entry.bind("<Return>",     lambda e: self._add_whatif_typed())
        self._whatif_entry.bind("<KeyRelease>", lambda e: self._rt._on_ac_type(
            self._whatif_entry, self._pick_whatif))
        self._whatif_entry.bind("<Down>",   lambda e: self._rt._focus_ac())
        self._whatif_entry.bind("<FocusOut>", lambda e: self.after(300, self._rt._maybe_hide_ac))
        self._whatif_entry.bind("<Escape>",  lambda e: self._rt._hide_ac())

    # ── Actual ────────────────────────────────────────────────────────────────

    def _add_actual_typed(self):
        text = self._actual_entry.get().strip()
        if not text:
            return
        pids = [p.strip() for p in text.replace(",", " ").split() if p.strip()]
        self._actual_entry.delete(0, "end")
        self._rt._hide_ac()
        for pid in pids:
            self._pick_actual(pid, _save=False)
        if pids:
            self._rt._save_settings()

    def _pick_actual(self, pump_id: str, _save: bool = True):
        self._actual_entry.delete(0, "end")
        self._rt._hide_ac()
        if pump_id not in self._actual_ids:
            self._actual_ids.append(pump_id)
            _make_chip(self._actual_chips, pump_id, "#2E74B5",
                       on_remove=lambda p=pump_id: self._remove_actual(p))
            if _save:
                self._rt._save_settings()

    def _add_actual_multi(self, pump_ids: list[str]):
        """Chip multiple pump IDs at once (called on comma auto-split)."""
        changed = False
        for pid in pump_ids:
            if pid not in self._actual_ids:
                self._actual_ids.append(pid)
                _make_chip(self._actual_chips, pid, "#2E74B5",
                           on_remove=lambda p=pid: self._remove_actual(p))
                changed = True
        if changed:
            self._rt._save_settings()

    def _backspace_remove_actual(self, event):
        """Remove last chip when Backspace is pressed in an empty entry."""
        if self._actual_entry.get() == "" and self._actual_ids:
            self._remove_actual(self._actual_ids[-1])
            return "break"   # prevent default backspace behaviour

    def _remove_actual(self, pump_id: str):
        if pump_id in self._actual_ids:
            self._actual_ids.remove(pump_id)
        for w in self._actual_chips.winfo_children():
            w.destroy()
        for p in self._actual_ids:
            _make_chip(self._actual_chips, p, "#2E74B5",
                       on_remove=lambda pid=p: self._remove_actual(pid))
        self._rt._save_settings()

    # ── What-If ───────────────────────────────────────────────────────────────

    def _add_whatif_typed(self):
        pid = self._whatif_entry.get().strip()
        if pid:
            self._pick_whatif(pid)

    def _pick_whatif(self, pump_id: str):
        self._whatif_entry.delete(0, "end")
        self._rt._hide_ac()
        _WhatIfPumpDialog(self, pump_id=pump_id,
                          sump_names=[self._sump_name],
                          on_save=self._add_whatif)

    def _add_whatif(self, wp: dict):
        self._whatif_pumps.append(wp)
        label = f"{wp['pump_id']} ({wp['debit_m3h']:.0f} m³/h)"
        _make_chip(self._whatif_chips, label, "#0F6E56",
                   on_remove=lambda w=wp: self._remove_whatif(w))
        self._rt._save_settings()

    def _remove_whatif(self, wp: dict):
        try:
            self._whatif_pumps.remove(wp)
        except ValueError:
            pass
        for w in self._whatif_chips.winfo_children():
            w.destroy()
        for w in self._whatif_pumps:
            lbl = f"{w['pump_id']} ({w['debit_m3h']:.0f} m³/h)"
            _make_chip(self._whatif_chips, lbl, "#0F6E56",
                       on_remove=lambda ww=w: self._remove_whatif(ww))
        self._rt._save_settings()

    # ── Data access ───────────────────────────────────────────────────────────

    def get_actual_ids(self) -> list[str]:
        return list(self._actual_ids)

    def get_whatif_pumps(self) -> list[dict]:
        return list(self._whatif_pumps)

    def restore(self, actual_ids: list[str], whatif_pumps: list[dict]):
        for pid in actual_ids:
            self._actual_ids.append(pid)
            _make_chip(self._actual_chips, pid, "#2E74B5",
                       on_remove=lambda p=pid: self._remove_actual(p))
        for wp in whatif_pumps:
            self._whatif_pumps.append(wp)
            lbl = f"{wp['pump_id']} ({wp['debit_m3h']:.0f} m³/h)"
            _make_chip(self._whatif_chips, lbl, "#0F6E56",
                       on_remove=lambda w=wp: self._remove_whatif(w))


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Plan-elevation water-balance helper
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _find_sump_elv_data(elevations: dict, sump_name: str) -> dict:
    """Return elevation dict for sump_name, trying exact then case-insensitive partial match."""
    if sump_name in elevations:
        return elevations[sump_name]
    sl = sump_name.lower()
    for key, val in elevations.items():
        kl = key.lower()
        if kl == sl or sl in kl or kl in sl:
            return val
    return {}


def _compute_plan_elevation(
    sump,                      # SumpConfig
    dates: list,               # list[datetime.date]
    rain_map: dict,            # {date: DailyRain}
    sump_pumps: list,          # list[PumpConfig] for this sump (all, incl. transfer)
    elevations: dict,          # {sump_name: {date: float}}
    sump_name: str,
    log_warn=None,             # callable(str) for missing-data warnings
) -> list:
    """
    Day-by-day water-balance plan elevation.
    Inflow  = mononobe_inflow(catchment_ha, actual_rain_mm, actual_rain_hours).
    Outflow = Σ plan_hours × plan_debit for every pump in this sump.
    Returns list[float | None] — None for every date if start elevation is unavailable.
    """
    def _warn(msg):
        if log_warn:
            log_warn(msg)

    if not dates:
        return []

    # ── Initial elevation from actual data on start date ───────────────────
    sump_elv_data = _find_sump_elv_data(elevations, sump_name)
    initial_elv   = sump_elv_data.get(dates[0])

    if initial_elv is None:
        _warn(f"Plan elevation skipped for '{sump_name}': "
              f"no elevation reading on {dates[0]} in Rain & Elevation sheet.")
        return [None] * len(dates)

    # ── Convert initial elevation → initial volume ─────────────────────────
    try:
        initial_vol = poly_eval(sump.poly_vol_coefs, initial_elv)
        if initial_vol < 0:
            initial_vol = 0.0
    except Exception:
        _warn(f"Plan elevation skipped for '{sump_name}': poly_vol_coefs evaluation failed.")
        return [None] * len(dates)

    # ── Fixed daily outflow: sum of plan_hours × plan_debit (all pumps) ───
    daily_outflow = sum(p.plan_hours * p.plan_debit_m3h for p in sump_pumps)

    # ── Day-by-day balance (start of day 1 = initial_elv) ─────────────────
    result = []
    vol = initial_vol
    for d in dates:
        rain = rain_map.get(d)
        inflow = mononobe_inflow(
            sump.catchment_ha,
            rain.intensity_mm if rain else 0.0,
            rain.rain_hours   if rain else 0.0,
        )
        vol = max(0.0, vol + inflow - daily_outflow)
        result.append(poly_eval(sump.poly_h_coefs, vol))

    return result


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Report tab
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

class ReportTab(ctk.CTkFrame):
    """Third tab: BCG-style PPTX report generator (simplified)."""

    def __init__(self, parent, get_pump_sim):
        super().__init__(parent, fg_color="transparent")
        self._get_sim = get_pump_sim
        self._actuals: "ReportActuals | None" = None
        self._manual_data: dict | None = None
        self._settings = self._load_settings()
        self._ac_dropdown: "_ACDropdown | None" = None
        self._sump_panels: list[_SumpPumpPanel] = []

        self._cached_period: "tuple | None" = None
        self._chart_images: list = []   # keep CTkImage refs alive

        self.grid_columnconfigure(0, weight=0, minsize=320)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self._build_left()
        self._build_right()
        self.after(600, self._sync_sumps)

        if not _REPORT_DEPS_OK:
            messagebox.showwarning(
                "Missing dependencies",
                "Install report dependencies:\n"
                "  pip install requests matplotlib python-pptx lxml",
            )

    # ── Reset (New Session) ───────────────────────────────────────────────────

    def reset(self):
        """Clear all Report tab state back to blank."""
        # Clear cached data
        self._actuals       = None
        self._cached_period = None
        self._manual_data   = None
        self._chart_images.clear()

        # Clear file path variables
        self._xlsx_path_var.set("")
        self._ewh_url_var.set("")
        self._debit_xlsx_var.set("")
        self._rain_url_var.set("")
        self._rain_xlsx_var.set("")

        # Clear date entries
        self._rpt_start.delete(0, "end")
        self._rpt_end.delete(0, "end")

        # Clear sump panels
        for p in self._sump_panels:
            p.destroy()
        self._sump_panels.clear()
        self._sump_empty_label.grid(row=0, column=0, sticky="w")

        # Reset sump dropdown
        self._preview_sump_cb.configure(values=[])
        self._preview_sump_var.set("")

        # Reset buttons
        self._set_buttons_ready(False)
        if getattr(self, "_fetch_running", False):
            self._fetch_stop_event.set()
            self._fetch_running = False
        self._fetch_btn.configure(
            text="⬇  Fetch",
            fg_color="#00BDB0", hover_color="#009E92")

        # Reset progress bar / label
        self._progress_bar.set(0)
        self._progress_bar.grid_remove()
        self._progress_lbl.configure(text="", text_color="gray")
        self._progress_lbl.grid_remove()

        # Clear chart area
        for w in self._chart_outer.winfo_children():
            w.destroy()
        self._chart_placeholder = ctk.CTkLabel(
            self._chart_outer,
            text="Fetch data first, then select a sump and click  👁 Preview.",
            font=("Segoe UI", 10), text_color="gray")
        self._chart_placeholder.grid(row=0, column=0, pady=60)

        # Clear log
        self._log.configure(state="normal")
        self._log.delete("1.0", "end")
        self._log.configure(state="disabled")

        # Wipe saved settings file
        try:
            import os as _os
            if _os.path.isfile(_REPORT_SETTINGS_FILE):
                _os.remove(_REPORT_SETTINGS_FILE)
        except OSError:
            pass
        self._settings = dict(_DEFAULT_SETTINGS)

    # ── Persistence ───────────────────────────────────────────────────────────

    def _load_settings(self) -> dict:
        try:
            with open(_REPORT_SETTINGS_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
                return {**_DEFAULT_SETTINGS, **d}
        except (FileNotFoundError, json.JSONDecodeError):
            return dict(_DEFAULT_SETTINGS)

    def _save_settings(self):
        s = dict(self._settings)
        s["ewh_xlsx_path"]      = self._xlsx_path_var.get().strip()
        s["ewh_sheet_url"]      = self._ewh_url_var.get().strip()
        s["debit_xlsx_path"]    = self._debit_xlsx_var.get().strip()
        s["rain_elv_sheet_url"] = self._rain_url_var.get().strip()
        s["rain_xlsx_path"]     = self._rain_xlsx_var.get().strip()
        pumps_by_sump = {}
        for panel in self._sump_panels:
            pumps_by_sump[panel._sump_name] = {
                "actual":  panel.get_actual_ids(),
                "whatif":  panel.get_whatif_pumps(),
            }
        s["pumps_by_sump"] = pumps_by_sump
        with open(_REPORT_SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(s, f, indent=2)

    # ── Left panel ────────────────────────────────────────────────────────────

    def _build_left(self):
        _NAVY  = "#1A2B4A"
        _TEAL  = "#00BDB0"
        _SLATE = "#4A7FB5"
        _PANEL = "#F5F7FA"
        _SEP   = "#D1D9E6"

        left = ctk.CTkScrollableFrame(self, width=310, fg_color=_PANEL)
        left.grid(row=0, column=0, sticky="nsew", padx=(PAD, 0), pady=PAD)
        left.grid_columnconfigure(0, weight=1)

        # Right-edge separator
        tk.Frame(self, bg=_SEP, width=1).place(
            x=310 + PAD, rely=0, anchor="nw", relheight=1.0)

        def _card(parent, title):
            """Navy-accent white card matching Tab 2 style."""
            c = ctk.CTkFrame(parent, fg_color="white", corner_radius=8,
                             border_width=1, border_color="gray85")
            c.pack(fill="x", pady=(0, 8))
            tk.Frame(c, bg=_NAVY, height=3).pack(fill="x")
            ctk.CTkLabel(c, text=title,
                         font=ctk.CTkFont(size=10, weight="bold"),
                         text_color=_NAVY).pack(anchor="w", padx=10, pady=(6, 2))
            body = ctk.CTkFrame(c, fg_color="transparent")
            body.pack(fill="x", padx=10, pady=(0, 10))
            body.grid_columnconfigure(0, weight=1)
            return body

        def _outline_btn(parent, text, cmd, width=72):
            return ctk.CTkButton(
                parent, text=text, command=cmd,
                width=width, height=26,
                fg_color="transparent", border_width=1,
                border_color="gray65", text_color=_NAVY,
                hover_color="gray90")

        _lbl = dict(font=ctk.CTkFont(size=10), text_color=_SLATE, anchor="w")
        _sub = dict(font=ctk.CTkFont(size=9),  text_color="gray55", anchor="w")

        # ── Card 1: Pump Data (xlsx) ──────────────────────────────────────────
        b1 = _card(left, "PUMP DATA (XLSX)")
        ctk.CTkLabel(b1, text="Monitoring PA/UA file (EWH + Breakdown per pump)",
                     **_sub).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
        self._xlsx_path_var = tk.StringVar(value=self._settings.get("ewh_xlsx_path", ""))
        ctk.CTkEntry(b1, textvariable=self._xlsx_path_var, height=26,
                     state="readonly",
                     placeholder_text="No file selected…").grid(
            row=1, column=0, sticky="ew", padx=(0, 4))
        _outline_btn(b1, "Browse…", self._browse_xlsx).grid(row=1, column=1)

        # ── Card 2: Google Sheets ─────────────────────────────────────────────
        b2 = _card(left, "GOOGLE SHEETS / LOCAL XLSX")

        ctk.CTkLabel(b2, text="Debit sheet (Database Debit tab):", **_lbl).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 2))
        self._ewh_url_var = tk.StringVar(value=self._settings.get("ewh_sheet_url", ""))
        ctk.CTkEntry(b2, textvariable=self._ewh_url_var, height=26,
                     placeholder_text="https://docs.google.com/…").grid(
            row=1, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        self._ewh_url_var.trace_add("write", lambda *_: self.after(800, self._save_settings))

        self._debit_xlsx_var = tk.StringVar(value=self._settings.get("debit_xlsx_path", ""))
        ctk.CTkEntry(b2, textvariable=self._debit_xlsx_var, height=26,
                     placeholder_text="Or upload local .xlsx…").grid(
            row=2, column=0, sticky="ew", padx=(0, 4), pady=(0, 8))
        self._debit_xlsx_var.trace_add("write", lambda *_: self.after(800, self._save_settings))
        _outline_btn(b2, "Browse…", self._browse_debit_xlsx).grid(row=2, column=1, pady=(0, 8))

        ctk.CTkLabel(b2, text="Rain & Elevation sheet:", **_lbl).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(0, 2))
        self._rain_url_var = tk.StringVar(value=self._settings.get("rain_elv_sheet_url", ""))
        ctk.CTkEntry(b2, textvariable=self._rain_url_var, height=26,
                     placeholder_text="https://docs.google.com/…").grid(
            row=4, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        self._rain_url_var.trace_add("write", lambda *_: self.after(800, self._save_settings))

        self._rain_xlsx_var = tk.StringVar(value=self._settings.get("rain_xlsx_path", ""))
        ctk.CTkEntry(b2, textvariable=self._rain_xlsx_var, height=26,
                     placeholder_text="Or upload local .xlsx…").grid(
            row=5, column=0, sticky="ew", padx=(0, 4))
        self._rain_xlsx_var.trace_add("write", lambda *_: self.after(800, self._save_settings))
        _outline_btn(b2, "Browse…", self._browse_rain_xlsx).grid(row=5, column=1)

        # ── Card 3: Pumps by Sump ─────────────────────────────────────────────
        b3 = _card(left, "PUMPS BY SUMP")

        sync_btn = ctk.CTkButton(
            b3, text="↺ Sync Sumps", height=26, width=100,
            fg_color=_NAVY, hover_color="#0F1E35", text_color="white",
            font=ctk.CTkFont(size=11), command=self._sync_sumps)
        sync_btn.grid(row=0, column=0, sticky="w", pady=(0, 6))

        self._sump_panels_frame = ctk.CTkFrame(b3, fg_color="transparent")
        self._sump_panels_frame.grid(row=1, column=0, sticky="ew")
        self._sump_panels_frame.grid_columnconfigure(0, weight=1)
        self._sump_empty_label = ctk.CTkLabel(
            self._sump_panels_frame,
            text="Click ↺ Sync Sumps or configure the Pump Simulation tab first.",
            font=ctk.CTkFont(size=9), text_color="gray55",
            wraplength=270, justify="left")
        self._sump_empty_label.grid(row=0, column=0, sticky="w")

    # ── Right panel ───────────────────────────────────────────────────────────

    def _build_right(self):
        _NAVY = "#1A2B4A"
        _TEAL = "#00BDB0"
        _SEP  = "#D1D9E6"

        right = ctk.CTkFrame(self, fg_color="transparent")
        right.grid(row=0, column=1, sticky="nsew", padx=(PAD, PAD), pady=PAD)
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(3, weight=1)   # chart card expands

        # ── Card: Report Period ───────────────────────────────────────────
        period_card = ctk.CTkFrame(right, fg_color="white", corner_radius=8,
                                   border_width=1, border_color="gray85")
        period_card.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        period_card.grid_columnconfigure(0, weight=1)
        tk.Frame(period_card, bg=_NAVY, height=3).grid(row=0, column=0, sticky="ew")
        ctk.CTkLabel(period_card, text="REPORT PERIOD",
                     font=ctk.CTkFont(size=10, weight="bold"),
                     text_color=_NAVY).grid(row=1, column=0, sticky="w", padx=10, pady=(6, 2))

        pb = ctk.CTkFrame(period_card, fg_color="transparent")
        pb.grid(row=2, column=0, sticky="w", padx=10, pady=(0, 4))

        # Quick-select buttons
        ctk.CTkButton(pb, text="Last Week", width=86, height=26,
                      fg_color="transparent", border_width=1,
                      border_color="gray65", text_color=_NAVY, hover_color="gray90",
                      command=self._set_last_week).pack(side="left", padx=(0, 4))
        ctk.CTkButton(pb, text="Last Month", width=86, height=26,
                      fg_color="transparent", border_width=1,
                      border_color="gray65", text_color=_NAVY, hover_color="gray90",
                      command=self._set_last_month).pack(side="left", padx=(0, 12))

        ctk.CTkLabel(pb, text="From:", font=ctk.CTkFont(size=11),
                     text_color="#4A7FB5").pack(side="left", padx=(0, 4))
        self._rpt_start = ctk.CTkEntry(pb, width=95, height=26,
                                        placeholder_text="YYYY-MM-DD")
        self._rpt_start.pack(side="left", padx=(0, 2))
        self._rpt_start.bind("<FocusOut>", lambda e: self._invalidate_cache())
        ctk.CTkButton(pb, text="📅", width=28, height=26,
                      fg_color="transparent", border_width=1, border_color="gray65",
                      text_color=_NAVY, hover_color="gray90",
                      command=lambda: self._pick_date(self._rpt_start)).pack(
            side="left", padx=(0, 10))
        ctk.CTkLabel(pb, text="To:", font=ctk.CTkFont(size=11),
                     text_color="#4A7FB5").pack(side="left", padx=(0, 4))
        self._rpt_end = ctk.CTkEntry(pb, width=95, height=26,
                                      placeholder_text="YYYY-MM-DD")
        self._rpt_end.pack(side="left", padx=(0, 2))
        self._rpt_end.bind("<FocusOut>", lambda e: self._invalidate_cache())
        ctk.CTkButton(pb, text="📅", width=28, height=26,
                      fg_color="transparent", border_width=1, border_color="gray65",
                      text_color=_NAVY, hover_color="gray90",
                      command=lambda: self._pick_date(self._rpt_end)).pack(side="left")

        # ── Action bar: sump selector + Fetch + Preview + PPTX ───────────
        act = ctk.CTkFrame(right, fg_color="white", corner_radius=8,
                           border_width=1, border_color="gray85")
        act.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        act.grid_columnconfigure(0, weight=1)
        tk.Frame(act, bg=_NAVY, height=3).grid(row=0, column=0, columnspan=5, sticky="ew")

        inner_act = ctk.CTkFrame(act, fg_color="transparent")
        inner_act.grid(row=1, column=0, sticky="ew", padx=10, pady=8)
        inner_act.grid_columnconfigure(0, weight=1)

        self._preview_sump_var = tk.StringVar(value="")
        self._preview_sump_cb = ctk.CTkComboBox(
            inner_act, values=["(sync sumps first)"],
            variable=self._preview_sump_var,
            height=30, font=ctk.CTkFont(size=11))
        self._preview_sump_cb.set("(sync sumps first)")
        self._preview_sump_cb.grid(row=0, column=0, sticky="ew", padx=(0, 8))

        self._fetch_btn = ctk.CTkButton(
            inner_act, text="⬇  Fetch", width=100, height=30,
            fg_color=_TEAL, hover_color="#009E92", text_color="white",
            font=ctk.CTkFont(size=11, weight="bold"),
            command=self._fetch_and_process)
        self._fetch_btn.grid(row=0, column=1, padx=(0, 4))

        self._preview_btn = ctk.CTkButton(
            inner_act, text="👁  Preview", width=100, height=30,
            fg_color="transparent", border_width=1,
            border_color="gray65", text_color=_NAVY, hover_color="gray90",
            state="disabled", command=self._preview_chart)
        self._preview_btn.grid(row=0, column=2, padx=(0, 4))

        self._pptx_btn = ctk.CTkButton(
            inner_act, text="📄  PPTX", width=100, height=30,
            fg_color=_NAVY, hover_color="#0F1E35", text_color="white",
            font=ctk.CTkFont(size=11, weight="bold"),
            state="disabled", command=self._generate_pptx)
        self._pptx_btn.grid(row=0, column=3)

        # ── Progress bar + label (hidden until fetch starts) ─────────────
        self._progress_bar = ctk.CTkProgressBar(right, height=8,
                                                 progress_color=_TEAL)
        self._progress_bar.grid(row=2, column=0, sticky="ew", pady=(0, 2))
        self._progress_bar.set(0)
        self._progress_bar.grid_remove()
        self._progress_lbl = ctk.CTkLabel(
            right, text="", font=ctk.CTkFont(size=9),
            text_color="#4A7FB5", anchor="w")
        self._progress_lbl.grid(row=2, column=0, sticky="w", pady=(0, 2))
        self._progress_lbl.grid_remove()

        # ── Chart display card ────────────────────────────────────────────
        chart_card = ctk.CTkFrame(right, fg_color="white", corner_radius=8,
                                  border_width=1, border_color="gray85")
        chart_card.grid(row=3, column=0, sticky="nsew", pady=(0, 8))
        chart_card.grid_rowconfigure(1, weight=1)
        chart_card.grid_columnconfigure(0, weight=1)
        tk.Frame(chart_card, bg=_NAVY, height=3).grid(row=0, column=0, sticky="ew")

        self._chart_outer = ctk.CTkScrollableFrame(chart_card, fg_color="transparent")
        self._chart_outer.grid(row=1, column=0, sticky="nsew")
        self._chart_outer.grid_columnconfigure(0, weight=1)
        self._chart_placeholder = ctk.CTkLabel(
            self._chart_outer,
            text="Fetch data first, then select a sump and click  👁 Preview.",
            font=ctk.CTkFont(size=10), text_color="gray55")
        self._chart_placeholder.grid(row=0, column=0, pady=60)

        # ── Log card (bottom) ─────────────────────────────────────────────
        _TEAL_LOG = "#00BDB0"
        _TEAL_BG  = "#EBF9F8"
        log_card = ctk.CTkFrame(right, fg_color=_TEAL_BG, corner_radius=8,
                                border_width=2, border_color=_TEAL_LOG)
        log_card.grid(row=4, column=0, sticky="ew")
        log_card.grid_columnconfigure(0, weight=1)
        tk.Frame(log_card, bg=_TEAL_LOG, height=3).grid(row=0, column=0, sticky="ew")
        ctk.CTkLabel(log_card, text="LOG",
                     font=ctk.CTkFont(size=10, weight="bold"),
                     text_color=_TEAL_LOG).grid(row=1, column=0, sticky="w", padx=10, pady=(4, 2))
        self._log = ctk.CTkTextbox(log_card, height=68, state="disabled",
                                   font=("Consolas", 8), fg_color=_TEAL_BG,
                                   text_color="#1A5C58")
        self._log.grid(row=2, column=0, sticky="ew", padx=6, pady=(0, 6))

    # ── Sump panel management ──────────────────────────────────────────────────

    def _sync_sumps(self):
        sim = self._get_sim()
        sumps = getattr(sim, "_sumps", [])
        for p in self._sump_panels:
            p.destroy()
        self._sump_panels = []

        saved = self._settings.get("pumps_by_sump", {})

        if not sumps:
            self._sump_empty_label.grid(row=0, column=0, sticky="w")
            self._preview_sump_cb.configure(values=["(sync sumps first)"])
            self._preview_sump_cb.set("(sync sumps first)")
            self._log_msg("No sumps found — configure Pump Simulation tab first.")
            return

        self._sump_empty_label.grid_remove()
        for sump in sumps:
            panel = _SumpPumpPanel(
                self._sump_panels_frame, sump_name=sump.name, report_tab=self,
                fg_color="#F5F7FA", corner_radius=6,
                border_width=1, border_color="#D1D9E6",
            )
            panel.grid(row=len(self._sump_panels), column=0, sticky="ew",
                       padx=0, pady=(0, 6))
            sdata = saved.get(sump.name, {})
            panel.restore(
                actual_ids   = sdata.get("actual",  []),
                whatif_pumps = sdata.get("whatif",  []),
            )
            self._sump_panels.append(panel)

        # Populate sump dropdown from left panels immediately
        sump_names = [s.name for s in sumps]
        self._preview_sump_cb.configure(values=sump_names)
        if sump_names:
            self._preview_sump_var.set(sump_names[0])

        self._log_msg(f"Synced: {len(sumps)} sump(s).")

    def _browse_xlsx(self):
        path = filedialog.askopenfilename(
            parent=self,
            title="Select Monitoring xlsx",
            filetypes=[("Excel files", "*.xlsx *.xlsm"), ("All files", "*.*")],
        )
        if not path:
            return
        self._xlsx_path_var.set(path)
        self._save_settings()
        self._validate_xlsx(path)

    def _browse_debit_xlsx(self):
        path = filedialog.askopenfilename(
            parent=self,
            title="Select Debit xlsx (Database Debit tab)",
            filetypes=[("Excel files", "*.xlsx *.xlsm"), ("All files", "*.*")],
        )
        if not path:
            return
        self._debit_xlsx_var.set(path)
        self._save_settings()
        self._invalidate_cache()

    def _browse_rain_xlsx(self):
        path = filedialog.askopenfilename(
            parent=self,
            title="Select Rain & Elevation xlsx",
            filetypes=[("Excel files", "*.xlsx *.xlsm"), ("All files", "*.*")],
        )
        if not path:
            return
        self._rain_xlsx_var.set(path)
        self._save_settings()
        self._invalidate_cache()

    def _validate_xlsx(self, path: str):
        """Read xlsx headers, show a clean summary of detected months and pump IDs."""
        _MONTH_NAMES = ["", "January", "February", "March", "April", "May",
                        "June", "July", "August", "September", "October",
                        "November", "December"]
        _TABLE_LABELS = ["EWH", "Breakdown", "HDPE-BD"]

        def _is_pump_id(v: str) -> bool:
            """Real pump ID: no spaces, contains a digit, not starting with WT."""
            return (
                isinstance(v, str)
                and " " not in v.strip()
                and any(c.isdigit() for c in v)
                and not v.strip().upper().startswith("WT")
            )

        try:
            import openpyxl as _opx
            wb = _opx.load_workbook(path, read_only=True, data_only=True)
        except Exception as exc:
            messagebox.showerror("xlsx Error", f"Cannot open file:\n{exc}")
            return

        # Find MMYY tabs
        tabs_found: list[str] = [
            n for n in wb.sheetnames
            if len(n) >= 4 and n[:2].isdigit() and n[2:4].isdigit()
        ]
        if not tabs_found:
            messagebox.showwarning("xlsx Check",
                                   "No MMYY tabs found (e.g. '0626…').\n"
                                   "Make sure this is the Monitoring PA/UA file.")
            return

        sim_pump_ids = set(self._get_pump_ids())
        all_xlsx_pumps: set[str] = set()
        month_lines: list[str] = []

        for tab_name in tabs_found:
            try:
                mm = int(tab_name[:2])
                yy = int(tab_name[2:4])
                month_label = f"{_MONTH_NAMES[mm]} 20{yy:02d}"
            except (ValueError, IndexError):
                month_label = tab_name

            try:
                ws = wb[tab_name]
                tanggal_rows = [
                    ri for ri, row in enumerate(
                        ws.iter_rows(min_row=1, max_row=120, values_only=True), start=1)
                    if row and row[0] == "TANGGAL"
                ]
                # Collect pump IDs from first TANGGAL header row
                if tanggal_rows:
                    hdr = list(ws.iter_rows(
                        min_row=tanggal_rows[0], max_row=tanggal_rows[0],
                        values_only=True))[0]
                    for v in hdr[1:]:
                        if _is_pump_id(str(v) if v is not None else ""):
                            all_xlsx_pumps.add(str(v).strip())

                checks = "  ".join(
                    f"{'✅' if i < len(tanggal_rows) else '❌'} {lbl}"
                    for i, lbl in enumerate(_TABLE_LABELS)
                )
                month_lines.append(f"{month_label:<20} {checks}")
            except Exception:
                month_lines.append(f"{month_label:<20} ⚠ Could not read tab")

        # Build message
        lines: list[str] = ["✅  Monitoring file read successfully", ""]
        lines += month_lines
        lines.append("")

        n = len(all_xlsx_pumps)
        if sim_pump_ids:
            matched   = sorted(all_xlsx_pumps & sim_pump_ids)
            unmatched = sorted(all_xlsx_pumps - sim_pump_ids)
            lines.append(f"Pumps detected: {n}  "
                         f"({len(matched)} matched with simulation pumps)")
            if unmatched:
                lines.append(f"⚠ Not in simulation: {', '.join(unmatched[:8])}"
                             + (" …" if len(unmatched) > 8 else ""))
        else:
            lines.append(f"Pumps detected: {n}")
            lines.append("⚠ No pumps loaded in Pump Simulation tab yet — "
                         "import your schedule xlsx there first.")

        messagebox.showinfo("xlsx Check", "\n".join(lines))

    # ── Autocomplete (shared by all _SumpPumpPanels) ──────────────────────────

    def _get_pump_ids(self) -> list[str]:
        sim = self._get_sim()
        from_pumps    = {p.pump_id for p in getattr(sim, "_pumps", [])}
        from_schedule = set(getattr(sim, "_schedule_pump_ids", []))
        return sorted(from_pumps | from_schedule)

    def _on_ac_type(self, entry: ctk.CTkEntry, on_select, on_multi=None):
        full = entry.get()

        # If user typed a comma: chip everything before the last comma, keep remainder
        if "," in full:
            parts = full.split(",")
            completed = [p.strip() for p in parts[:-1] if p.strip()]
            remaining = parts[-1].lstrip()   # partial text after last comma
            if completed and on_multi:
                on_multi(completed)
            # Replace entry contents with just the remaining fragment
            entry.delete(0, "end")
            entry.insert(0, remaining)
            full = remaining

        q = full.strip()
        if not q:
            self._hide_ac()
            return
        all_ids = self._get_pump_ids()
        matches = [p for p in all_ids if q.upper() in p.upper()]
        if not matches or q.upper() not in [m.upper() for m in matches]:
            matches = [q] + matches
        self._show_ac(entry, matches[:10], on_select)

    def _show_ac(self, entry: ctk.CTkEntry, items: list[str], on_select):
        self._hide_ac()
        if not items:
            return
        root = self.winfo_toplevel()
        self._ac_dropdown = _ACDropdown(root, entry, items, on_select)

    def _hide_ac(self):
        if self._ac_dropdown:
            self._ac_dropdown.destroy()
            self._ac_dropdown = None

    def _maybe_hide_ac(self):
        """Hide autocomplete only if focus didn't move into the dropdown listbox."""
        if self._ac_dropdown is None:
            return
        try:
            focused = self.winfo_toplevel().focus_get()
            if focused is self._ac_dropdown._lb:
                return   # user clicked/navigated into the list — keep it open
        except Exception:
            pass
        self._hide_ac()

    def _focus_ac(self):
        if self._ac_dropdown:
            self._ac_dropdown.focus_list()

    # ── Quick date helpers ────────────────────────────────────────────────────

    def _set_last_week(self):
        today = datetime.date.today()
        days_back = (today.weekday() - 5) % 7
        if days_back == 0:
            days_back = 7
        end   = today - datetime.timedelta(days=days_back)
        start = end   - datetime.timedelta(days=6)
        self._rpt_start.delete(0, "end"); self._rpt_start.insert(0, start.isoformat())
        self._rpt_end.delete(0, "end");   self._rpt_end.insert(0, end.isoformat())
        self._invalidate_cache()

    def _set_last_month(self):
        today = datetime.date.today()
        end   = today.replace(day=1) - datetime.timedelta(days=1)
        start = end.replace(day=1)
        self._rpt_start.delete(0, "end"); self._rpt_start.insert(0, start.isoformat())
        self._rpt_end.delete(0, "end");   self._rpt_end.insert(0, end.isoformat())
        self._invalidate_cache()

    def _pick_date(self, entry: ctk.CTkEntry):
        try:
            initial = datetime.date.fromisoformat(entry.get().strip())
        except ValueError:
            initial = datetime.date.today()
        def on_picked(d):
            entry.delete(0, "end")
            entry.insert(0, d.isoformat())
            self._invalidate_cache()
        _CalendarDialog(self, initial_date=initial, on_select=on_picked)

    # ── Sync / log ────────────────────────────────────────────────────────────

    def _auto_scenario(self) -> str:
        sim = self._get_sim()
        weather = getattr(sim, "_weather", {})
        scenarios = [k for k, v in weather.items() if v]
        if "SPO" in scenarios:
            return "SPO"
        return scenarios[0] if scenarios else ""

    # ── Cache invalidation ─────────────────────────────────────────────────────

    def _invalidate_cache(self):
        if self._actuals is not None or self._cached_period is not None:
            self._actuals = None
            self._cached_period = None
            self._set_buttons_ready(False)
            self._progress_bar.set(0)
            self._progress_lbl.configure(text="Date range changed — please re-fetch.")
            self._progress_lbl.grid()

    def _set_buttons_ready(self, ready: bool):
        state = "normal" if ready else "disabled"
        self._preview_btn.configure(state=state)
        self._pptx_btn.configure(state=state)

    # ── Fetch & Process ───────────────────────────────────────────────────────

    def _fetch_and_process(self):
        # If already running → stop it
        if getattr(self, "_fetch_running", False):
            self._fetch_stop_event.set()
            self._fetch_btn.configure(
                text="⬇   Fetch & Process All Data",
                fg_color="#1F3864", hover_color="#2E74B5")
            self._fetch_running = False
            self._progress_lbl.configure(text="Stopped.", text_color="gray")
            self._log_msg("✗ Fetch stopped by user.", error=True)
            return

        if not _REPORT_DEPS_OK:
            messagebox.showerror("Missing deps",
                                 "pip install requests matplotlib python-pptx lxml")
            return
        try:
            start_d = datetime.date.fromisoformat(self._rpt_start.get().strip())
            end_d   = datetime.date.fromisoformat(self._rpt_end.get().strip())
        except ValueError:
            messagebox.showwarning("Period", "Enter valid start and end dates.")
            return
        if end_d < start_d:
            messagebox.showwarning("Period", "End date must be after start date.")
            return

        xlsx_path   = self._xlsx_path_var.get().strip()
        debit_url   = self._ewh_url_var.get().strip()
        debit_local = self._debit_xlsx_var.get().strip()
        rain_url    = self._rain_url_var.get().strip()
        rain_local  = self._rain_xlsx_var.get().strip()

        if not xlsx_path or not os.path.isfile(xlsx_path):
            messagebox.showwarning("No xlsx", "Select a Monitoring xlsx file first.")
            return

        # Validate local xlsx paths if provided
        if debit_local and not os.path.isfile(debit_local):
            messagebox.showwarning("Debit file not found",
                                   f"Debit xlsx not found:\n{debit_local}")
            return
        if rain_local and not os.path.isfile(rain_local):
            messagebox.showwarning("Rain file not found",
                                   f"Rain & Elevation xlsx not found:\n{rain_local}")
            return
        if not debit_local and not debit_url:
            messagebox.showwarning("No Debit source",
                                   "Provide a Debit xlsx file or a Google Sheet URL.")
            return
        if not rain_local and not rain_url:
            messagebox.showwarning("No Rain source",
                                   "Provide a Rain & Elevation xlsx file or a Google Sheet URL.")
            return

        all_pump_ids: list[str] = []
        for panel in self._sump_panels:
            for pid in panel.get_actual_ids():
                if pid not in all_pump_ids:
                    all_pump_ids.append(pid)

        # Switch button to STOP mode
        self._fetch_stop_event = threading.Event()
        self._fetch_running = True
        self._fetch_btn.configure(
            text="✕   Stop",
            fg_color="#C00000", hover_color="#8B0000")

        self._actuals = None
        self._cached_period = None
        self._set_buttons_ready(False)
        self._progress_bar.set(0)
        self._progress_bar.grid()
        self._progress_lbl.configure(text="Starting…", text_color="gray")
        self._progress_lbl.grid()

        _PROG = [
            ("Parsing monitoring", 0.05),
            ("Reading tab",        0.20),
            ("Downloading Debit",  0.50),
            ("Parsing debit",      0.60),
            ("Downloading Rain",   0.65),
            ("Parsing rainfall",   0.75),
            ("Parsing elevations", 0.85),
            ("Done",               1.00),
        ]

        def _prog_cb(msg: str):
            if self._fetch_stop_event.is_set():
                raise InterruptedError("Stopped by user")
            pct = None
            for keyword, val in _PROG:
                if keyword.lower() in msg.lower():
                    pct = val
                    break
            def _upd():
                if pct is not None:
                    self._progress_bar.set(pct)
                self._progress_lbl.configure(text=msg, text_color="gray")
            self.after(0, _upd)
            self.after(0, self._log_msg, msg)

        period_str = f"{start_d.strftime('%d %b')} – {end_d.strftime('%d %b %Y')}"
        self._log_msg(f"Fetching: {period_str}")

        def _reset_btn():
            self._fetch_running = False
            self._fetch_btn.configure(
                text="⬇   Fetch & Process All Data",
                fg_color="#1F3864", hover_color="#2E74B5")

        def _run():
            try:
                actuals = load_report_actuals(
                    xlsx_path=xlsx_path,
                    debit_sheet_url=debit_url,
                    debit_xlsx_path=debit_local or None,
                    rain_elv_sheet_url=rain_url,
                    rain_xlsx_path=rain_local or None,
                    pump_ids=all_pump_ids,
                    date_start=start_d,
                    date_end=end_d,
                    on_progress=_prog_cb,
                )
                self._actuals = actuals
                self._cached_period = (start_d, end_d)

                def _done():
                    _reset_btn()
                    self._progress_bar.set(1.0)
                    self._progress_lbl.configure(
                        text="✓ Ready — select a sump and click Preview.",
                        text_color="gray")
                    self._set_buttons_ready(True)
                    self.after(3000, self._hide_progress)
                self.after(0, _done)

            except InterruptedError:
                pass  # user clicked Stop — already handled above

            except Exception as exc:
                import traceback as _tb
                err_text = str(exc)
                tb_text  = _tb.format_exc()
                def _err():
                    _reset_btn()
                    self._progress_bar.set(0)
                    self._progress_lbl.configure(
                        text=f"✗  {err_text}",
                        text_color="#C00000")
                    self._log_msg(f"✗ {err_text}", error=True)
                    self._log_msg(tb_text, error=True)
                self.after(0, _err)

        threading.Thread(target=_run, daemon=True).start()

    # ── Preview chart ─────────────────────────────────────────────────────────

    def _preview_chart(self):
        if not self._actuals or not self._cached_period:
            messagebox.showwarning("No data", "Fetch data first.")
            return
        sump_name = self._preview_sump_var.get()
        if not sump_name:
            messagebox.showwarning("No sump", "Select a sump from the dropdown.")
            return

        start_d, end_d = self._cached_period
        dates      = [start_d + datetime.timedelta(days=i)
                      for i in range((end_d - start_d).days + 1)]
        date_index = {d: i for i, d in enumerate(dates)}

        sim         = self._get_sim()
        sim_results = getattr(sim, "_sim_results", {})
        scenario    = self._auto_scenario()
        sumps_all   = getattr(sim, "_sumps", [])
        pumps_all   = getattr(sim, "_pumps", [])

        sump = next((s for s in sumps_all if s.name == sump_name), None)
        if not sump:
            messagebox.showwarning("Sump not found",
                                   f"'{sump_name}' not found in Pump Simulation tab.")
            return

        plan_rain = [0.0] * len(dates)

        rain_map = (self._actuals.rain or {}) if self._actuals else {}
        elv_map  = (self._actuals.elevations or {}) if self._actuals else {}

        day_results = []
        if scenario and scenario in sim_results and sump_name in sim_results[scenario]:
            day_results = [dr for dr in sim_results[scenario][sump_name]
                           if start_d <= dr.date <= end_d]

        # Plan elevation via water-balance (actual rain + plan pump hours/debit)
        all_sump_pumps = [p for p in pumps_all if p.sump_name == sump_name]
        plan_elv = _compute_plan_elevation(
            sump, dates, rain_map, all_sump_pumps, elv_map, sump_name,
            log_warn=lambda m: self._log_msg(f"⚠ {m}"),
        )

        actual_rain = [None] * len(dates)
        actual_elv  = [None] * len(dates)
        for i, d in enumerate(dates):
            if d in rain_map:
                actual_rain[i] = rain_map[d].intensity_mm
            actual_elv[i] = elv_map.get(sump_name, {}).get(d)

        wi_pumps = next((p.get_whatif_pumps() for p in self._sump_panels
                         if p._sump_name == sump_name), [])
        whatif_elv = None
        if wi_pumps and day_results:
            extra_m3    = sum(wp["debit_m3h"] * wp.get("plan_ewh", 14) for wp in wi_pumps)
            vol_by_date = {dr.date: dr.volume for dr in day_results}
            whatif_elv  = [
                poly_eval(sump.poly_h_coefs, max(1000.0, vol_by_date[d] - extra_m3))
                if d in vol_by_date else None
                for d in dates
            ]

        main_png = make_rain_elevation_chart(
            dates, plan_rain, actual_rain, plan_elv, actual_elv,
            sump_name, whatif_elevation=whatif_elv,
        )

        actual_ids_here = next((p.get_actual_ids() for p in self._sump_panels
                                if p._sump_name == sump_name), [])
        sump_pumps  = [p for p in pumps_all
                       if p.sump_name == sump_name and not p.is_transfer
                       and p.pump_id in actual_ids_here]
        manual_ids  = [pid for pid in actual_ids_here
                       if not any(p.pump_id == pid for p in sump_pumps)]
        is_kandas   = any(dr.kandas for dr in day_results)
        pump_pngs: list[bytes] = []

        for p in sump_pumps:
            pa = self._actuals.pump_actuals.get(p.pump_id, {})
            pump_pngs.append(make_pump_chart(
                dates,
                [p.plan_hours]      * len(dates),
                [pa[d].ewh          if d in pa else None for d in dates],
                [p.plan_debit_m3h]  * len(dates),
                [pa[d].debit_actual if d in pa else None for d in dates],
                p.pump_id, is_kandas=is_kandas,
            ))
        for pid in manual_ids:
            pa = self._actuals.pump_actuals.get(pid, {})
            pump_pngs.append(make_pump_chart(
                dates,
                [22.0] * len(dates),   # default plan EWH = 22 h/day
                [pa[d].ewh          if d in pa else None for d in dates],
                [0.0] * len(dates),
                [pa[d].debit_actual if d in pa else None for d in dates],
                pid,
            ))

        self._display_charts(main_png, pump_pngs)

    def _display_charts(self, main_png: bytes, pump_pngs: list[bytes]):
        """Render PNG bytes as inline images in the chart area.
        Layout: sump chart at col-0 row-0 (1 cell), pump charts from row-1 (3/row).
        All charts identical size: chart_w x chart_h where chart_h = usable_h // 2.
        """
        try:
            from PIL import Image as _PILImage
        except ImportError:
            messagebox.showerror("Missing dep", "pip install Pillow")
            return

        import io as _io

        # Clear previous
        for w in self._chart_outer.winfo_children():
            w.destroy()
        self._chart_images.clear()

        self._chart_outer.update_idletasks()
        area_w   = self._chart_outer.winfo_width() - 28   # subtract scrollbar
        usable_h = self._chart_outer.winfo_height()
        if area_w < 300:
            area_w = 860
        if usable_h < 200:
            usable_h = 600

        # ── Shared sizing ─────────────────────────────────────────────────
        COLS      = 2
        GAP       = 8
        # Sump chart: full width, 1:2.5 ratio
        sump_w    = area_w
        sump_h    = max(260, int(sump_w / 2.5))
        # Pump charts: 2-per-row, 1:2 ratio
        chart_w   = (area_w - GAP) // COLS
        chart_h   = max(200, int(chart_w / 2.0))

        # ── Row 0: sump chart full width ──────────────────────────────────
        img  = _PILImage.open(_io.BytesIO(main_png))
        cimg = ctk.CTkImage(light_image=img, dark_image=img,
                             size=(sump_w, sump_h))
        self._chart_images.append(cimg)
        # Row-frame so sump sits in col-0 alongside blank cols 1 & 2
        sump_frame = ctk.CTkFrame(self._chart_outer, fg_color="transparent")
        sump_frame.grid(row=0, column=0, sticky="w", pady=(0, GAP))
        ctk.CTkLabel(sump_frame, image=cimg, text="").grid(row=0, column=0)

        if not pump_pngs:
            return

        # ── Row 1+: pump charts, 2 per row, scrollable ───────────────────
        for idx, png in enumerate(pump_pngs):
            row_num = 1 + idx // COLS
            col_num = idx % COLS

            attr = f"_pump_row_{row_num}"
            if col_num == 0:
                pf = ctk.CTkFrame(self._chart_outer, fg_color="transparent")
                pf.grid(row=row_num, column=0, sticky="w", pady=(0, GAP))
                setattr(self, attr, pf)
            else:
                pf = getattr(self, attr)

            pimg  = _PILImage.open(_io.BytesIO(png))
            pcimg = ctk.CTkImage(light_image=pimg, dark_image=pimg,
                                  size=(chart_w, chart_h))
            self._chart_images.append(pcimg)
            padx = (0, GAP) if col_num < COLS - 1 else 0
            ctk.CTkLabel(pf, image=pcimg, text="").grid(
                row=0, column=col_num, padx=padx)

    # ── Generate PPTX (uses cached data) ──────────────────────────────────────

    def _generate_pptx(self):
        if not _REPORT_DEPS_OK:
            messagebox.showerror("Missing deps",
                                 "pip install requests matplotlib python-pptx lxml")
            return
        if not self._actuals or not self._cached_period:
            messagebox.showwarning("No data", "Fetch & Process data first.")
            return

        start_d, end_d = self._cached_period
        out_path = filedialog.asksaveasfilename(
            parent=self,
            title="Save report as…",
            defaultextension=".pptx",
            filetypes=[("PowerPoint", "*.pptx")],
            initialfile=f"Dewatering_Report_{start_d}_{end_d}.pptx",
        )
        if not out_path:
            return

        dates      = [start_d + datetime.timedelta(days=i)
                      for i in range((end_d - start_d).days + 1)]
        period_str = f"{start_d.strftime('%d %b')} – {end_d.strftime('%d %b %Y')}"
        scenario   = self._auto_scenario()
        sim        = self._get_sim()
        sim_results = getattr(sim, "_sim_results", {})
        sumps_all  = getattr(sim, "_sumps", [])
        pumps_all  = getattr(sim, "_pumps", [])

        sump_actual_ids = {p._sump_name: p.get_actual_ids() for p in self._sump_panels}
        sump_whatif     = {p._sump_name: p.get_whatif_pumps() for p in self._sump_panels}

        self._fetch_btn.configure(state="disabled")
        self._set_buttons_ready(False)
        self._progress_bar.set(0)
        self._progress_bar.grid()
        self._progress_lbl.configure(text="Building slides…")
        self._progress_lbl.grid()
        self._log_msg(f"Generating PPTX: {period_str}")

        # Snapshot instance state now — avoids race condition if user
        # clicks Fetch again while the PPTX thread is running
        _actuals_snap = self._actuals

        def _run():
            try:
                slides_kwargs = []
                n_sumps = len(sumps_all)

                for si, sump in enumerate(sumps_all):
                    self.after(0, self._progress_bar.set, (si / max(1, n_sumps)) * 0.85)
                    self.after(0, self._progress_lbl.configure,
                               {"text": f"Rendering sump {sump.name} ({si+1}/{n_sumps})…"})

                    date_index  = {d: i for i, d in enumerate(dates)}
                    day_results = []
                    if scenario and scenario in sim_results and sump.name in sim_results[scenario]:
                        day_results = [dr for dr in sim_results[scenario][sump.name]
                                       if start_d <= dr.date <= end_d]

                    plan_rain = [0.0] * len(dates)

                    actual_rain = [None] * len(dates)
                    actual_elv  = [None] * len(dates)
                    rain_map = (_actuals_snap.rain or {}) if _actuals_snap else {}
                    elv_map  = (_actuals_snap.elevations or {}) if _actuals_snap else {}

                    # Plan elevation via water-balance (actual rain + plan pump hours)
                    all_sump_pumps = [p for p in pumps_all if p.sump_name == sump.name]
                    plan_elv = _compute_plan_elevation(
                        sump, dates, rain_map, all_sump_pumps, elv_map, sump.name,
                        log_warn=lambda m: self.after(0, self._log_msg, f"⚠ {m}"),
                    )
                    for i, d in enumerate(dates):
                        if d in rain_map:
                            actual_rain[i] = rain_map[d].intensity_mm
                        actual_elv[i] = elv_map.get(sump.name, {}).get(d)

                    wi_pumps   = sump_whatif.get(sump.name, [])
                    whatif_elv = None
                    if wi_pumps and day_results:
                        extra_m3    = sum(wp["debit_m3h"] * wp.get("plan_ewh", 14)
                                         for wp in wi_pumps)
                        vol_by_date = {dr.date: dr.volume for dr in day_results}
                        whatif_elv  = [
                            poly_eval(sump.poly_h_coefs,
                                      max(1000.0, vol_by_date[d] - extra_m3))
                            if d in vol_by_date else None
                            for d in dates
                        ]

                    main_png = make_rain_elevation_chart(
                        dates, plan_rain, actual_rain, plan_elv, actual_elv,
                        sump.name, whatif_elevation=whatif_elv,
                    )

                    actual_ids_here = sump_actual_ids.get(sump.name, [])
                    sump_pumps = [p for p in pumps_all
                                  if p.sump_name == sump.name and not p.is_transfer
                                  and p.pump_id in actual_ids_here]
                    manual_ids = [pid for pid in actual_ids_here
                                  if not any(p.pump_id == pid for p in sump_pumps)]
                    is_kandas  = any(dr.kandas for dr in day_results)
                    pump_pngs: list[bytes] = []
                    pump_stats_list = []

                    pump_actuals_map = (_actuals_snap.pump_actuals or {}) if _actuals_snap else {}
                    for p in sump_pumps:
                        pa        = pump_actuals_map.get(p.pump_id, {})
                        act_ewh   = [pa[d].ewh         if d in pa else None for d in dates]
                        act_debit = [pa[d].debit_actual if d in pa else None for d in dates]
                        pump_pngs.append(make_pump_chart(
                            dates, [p.plan_hours]*len(dates), act_ewh,
                            [p.plan_debit_m3h]*len(dates), act_debit,
                            p.pump_id, is_kandas=is_kandas,
                        ))
                        period_acts = [v for d, v in pa.items() if start_d <= d <= end_d]
                        if period_acts:
                            pump_stats_list.append(PumpStats(
                                pump_id=p.pump_id,
                                pa_pct  =sum(v.pa_pct        for v in period_acts)/len(period_acts),
                                ua_pct  =sum(v.ua_pct        for v in period_acts)/len(period_acts),
                                avg_ewh =sum(v.ewh           for v in period_acts)/len(period_acts),
                                avg_debit=sum(v.debit_actual for v in period_acts)/len(period_acts),
                            ))
                        else:
                            pump_stats_list.append(PumpStats(
                                pump_id=p.pump_id,
                                pa_pct=100.0, ua_pct=100.0,
                                avg_ewh=p.plan_hours, avg_debit=p.plan_debit_m3h,
                            ))

                    for pid in manual_ids:
                        pa        = pump_actuals_map.get(pid, {})
                        act_ewh   = [pa[d].ewh         if d in pa else None for d in dates]
                        act_debit = [pa[d].debit_actual if d in pa else None for d in dates]
                        pump_pngs.append(make_pump_chart(
                            dates, [22.0]*len(dates), act_ewh,
                            [0.0]*len(dates), act_debit, pid,
                        ))
                        period_acts = [v for d, v in pa.items() if start_d <= d <= end_d]
                        pump_stats_list.append(PumpStats(
                            pump_id=pid,
                            pa_pct  =sum(v.pa_pct        for v in period_acts)/len(period_acts) if period_acts else 0.0,
                            ua_pct  =sum(v.ua_pct        for v in period_acts)/len(period_acts) if period_acts else 0.0,
                            avg_ewh =sum(v.ewh           for v in period_acts)/len(period_acts) if period_acts else 0.0,
                            avg_debit=sum(v.debit_actual for v in period_acts)/len(period_acts) if period_acts else 0.0,
                        ))

                    slides_kwargs.append(dict(
                        sump_name=sump.name,
                        period_label=period_str,
                        report_type="Historical Review",
                        main_chart_png=main_png,
                        pump_chart_pngs=pump_pngs,
                        pump_stats=pump_stats_list,
                    ))

                self.after(0, self._progress_bar.set, 0.90)
                self.after(0, self._progress_lbl.configure, {"text": "Rendering PPTX…"})
                pptx_bytes = create_presentation(slides_kwargs)
                with open(out_path, "wb") as f:
                    f.write(pptx_bytes)

                def _done():
                    self._progress_bar.set(1.0)
                    self._progress_lbl.configure(text=f"✓ Saved: {os.path.basename(out_path)}")
                    self._fetch_btn.configure(state="normal")
                    self._set_buttons_ready(True)
                    self._log_msg(f"✓ Saved: {out_path} ({len(slides_kwargs)} slides)")
                    self.after(3000, self._hide_progress)
                    messagebox.showinfo("Done", f"Report saved:\n{out_path}")
                self.after(0, _done)

            except Exception as exc:
                import traceback as _tb
                err = str(exc); tb = _tb.format_exc()
                def _err():
                    self._progress_bar.set(0)
                    self._progress_lbl.configure(text=f"✗  {err}", text_color="#C00000")
                    self._fetch_btn.configure(state="normal")
                    self._set_buttons_ready(True)
                    self._log_msg(f"✗ {err}", error=True)
                    self._log_msg(tb, error=True)
                self.after(0, _err)

        threading.Thread(target=_run, daemon=True).start()

    def _hide_progress(self):
        self._progress_bar.grid_remove()
        self._progress_lbl.grid_remove()

    def _log_msg(self, msg: str, error: bool = False):
        self._log.configure(state="normal")
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}\n"
        if error or msg.startswith("✗"):
            self._log.tag_config("err", foreground="#C00000")
            self._log.insert("end", line, "err")
        else:
            self._log.insert("end", line)
        self._log.see("end")
        self._log.configure(state="disabled")

    # ── Manual data entry ─────────────────────────────────────────────────────

    def _open_manual_dialog(self):
        try:
            start_d = datetime.date.fromisoformat(self._rpt_start.get().strip())
            end_d   = datetime.date.fromisoformat(self._rpt_end.get().strip())
        except ValueError:
            messagebox.showwarning("Period", "Enter valid dates first.")
            return
        all_pump_ids: list[str] = []
        for panel in self._sump_panels:
            for pid in panel.get_actual_ids():
                if pid not in all_pump_ids:
                    all_pump_ids.append(pid)
        dates = [start_d + datetime.timedelta(days=i)
                 for i in range((end_d - start_d).days + 1)]
        _ManualDataDialog(self, dates=dates, pump_ids=all_pump_ids,
                          on_save=self._store_manual_data)

    def _store_manual_data(self, data: dict):
        self._manual_data = data
        n_elv = sum(len(v) for v in data.get("elevation", {}).values())
        self._log_msg(f"Manual data saved: {len(data.get('rain', {}))} rain rows, "
                      f"{n_elv} elevation rows.")

    def _build_actuals_from_manual(self) -> "ReportActuals":
        from src.report_data import ReportActuals as _RA, DailyRain as _DR, PumpDailyActual as _PDA
        md = self._manual_data or {}
        ra = _RA()
        for d, mm in md.get("rain", {}).items():
            ra.rain[d] = _DR(date=d, rain_hours=0.0, intensity_mm=mm)
        for sname, elv_dict in md.get("elevation", {}).items():
            ra.elevations[sname] = dict(elv_dict)
        for pid, daily in md.get("pump_data", {}).items():
            ra.pump_actuals[pid] = {}
            for d, row in daily.items():
                ra.pump_actuals[pid][d] = _PDA(
                    date=d, pump_id=pid,
                    ewh=row.get("ewh", 0.0),
                    standby_hours=row.get("standby", 0.0),
                    breakdown_hours=row.get("breakdown", 0.0),
                    debit_actual=row.get("debit_actual", 0.0),
                    debit_plan=row.get("debit_plan", 0.0),
                )
        return ra

    # ── Fetch + Generate ──────────────────────────────────────────────────────



def _show_splash():
    """Play Splash Screen R1.mp4 at 50% size with a teal progress bar below."""
    import importlib.util, pathlib

    mp4_path = pathlib.Path(__file__).parent / "Splash Screen R1.mp4"
    if not mp4_path.exists():
        return
    if importlib.util.find_spec("imageio") is None:
        return

    try:
        import imageio
        from PIL import Image, ImageTk
    except ImportError:
        return

    try:
        reader    = imageio.get_reader(str(mp4_path), "ffmpeg")
        meta      = reader.get_meta_data()
        fps       = meta.get("fps", 30) or 30
        frames_raw = [f for f in reader]
        reader.close()
    except Exception:
        return

    if not frames_raw:
        return

    # Scale to 50%
    h0, w0    = frames_raw[0].shape[:2]
    w, h      = w0 // 2, h0 // 2
    _resample = getattr(Image, "Resampling", Image).LANCZOS

    _BAR_H  = 6
    total_h = h + _BAR_H

    # Create Tk root FIRST — ImageTk.PhotoImage requires an existing root
    splash = tk.Tk()
    splash.overrideredirect(True)
    splash.attributes("-topmost", True)
    sw, sh = splash.winfo_screenwidth(), splash.winfo_screenheight()
    splash.geometry(f"{w}x{total_h}+{(sw - w) // 2}+{(sh - total_h) // 2}")
    splash.configure(bg="#1A2B4A")

    # Convert frames now that Tk root exists
    photos = [ImageTk.PhotoImage(Image.fromarray(f).resize((w, h), _resample))
              for f in frames_raw]

    # Video canvas
    canvas = tk.Canvas(splash, width=w, height=h, highlightthickness=0, bg="black")
    canvas.pack(side="top")
    img_item = canvas.create_image(0, 0, anchor="nw", image=photos[0])

    # Teal progress bar — seamless below video
    bar_bg = tk.Frame(splash, bg="#1A2B4A", height=_BAR_H, width=w)
    bar_bg.pack(side="top", fill="x")
    bar_bg.pack_propagate(False)
    bar_fill = tk.Frame(bar_bg, bg="#00BDB0", height=_BAR_H)
    bar_fill.place(x=0, y=0, width=0, height=_BAR_H)

    n_frames  = len(photos)
    delay_ms  = max(1, int(1000 / fps))
    idx       = [0]

    def _next_frame():
        idx[0] += 1
        if idx[0] >= n_frames:
            splash.destroy()
            return
        canvas.itemconfig(img_item, image=photos[idx[0]])
        bar_fill.place(width=int(w * idx[0] / n_frames))
        splash.after(delay_ms, _next_frame)

    splash.after(delay_ms, _next_frame)
    splash.mainloop()


if __name__ == "__main__":
    _show_splash()
    App().mainloop()
