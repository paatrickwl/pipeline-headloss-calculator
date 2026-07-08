"""Pure geometry helpers for the DXF pipeline preview canvas.

View-layer math only: coordinate transforms, bend-arc parameters, label
offsets, and loss-to-colour mapping. May import math and numpy only
(HANDOFF.md §5). Never imports tkinter, ezdxf, customtkinter, or any
other src module.
"""

import math


# ---------------------------------------------------------------------------
# Coordinate transform
# ---------------------------------------------------------------------------

class WorldTransform:
    """Encapsulates the world-coordinate → canvas-pixel mapping.

    Stores enough state to convert in both directions and to compute which
    portion of the world is currently visible given a zoom/pan state.  Used
    by the basemap loader to decide what region of a GeoTIFF to read.

    Create via WorldTransform.build(); do not construct directly.
    """

    __slots__ = ("x_min", "y_min", "x_max", "y_max",
                 "scale", "x_offset", "y_offset", "canvas_h")

    def __init__(self, x_min, y_min, x_max, y_max,
                 scale, x_offset, y_offset, canvas_h):
        self.x_min    = x_min
        self.y_min    = y_min
        self.x_max    = x_max
        self.y_max    = y_max
        self.scale    = scale
        self.x_offset = x_offset
        self.y_offset = y_offset
        self.canvas_h = canvas_h

    @classmethod
    def build(cls, points_xy, canvas_w, canvas_h, padding=48):
        """Return a WorldTransform fitted to *points_xy*, or None if empty."""
        if not points_xy:
            return None
        xs = [p[0] for p in points_xy]
        ys = [p[1] for p in points_xy]
        x_min, x_max = min(xs), max(xs)
        y_min, y_max = min(ys), max(ys)

        draw_w   = max(canvas_w - 2 * padding, 1)
        draw_h   = max(canvas_h - 2 * padding, 1)
        x_range  = x_max - x_min or 1.0
        y_range  = y_max - y_min or 1.0
        scale    = min(draw_w / x_range, draw_h / y_range)
        x_offset = padding + (draw_w - x_range * scale) / 2
        y_offset = padding + (draw_h - y_range * scale) / 2

        return cls(x_min, y_min, x_max, y_max,
                   scale, x_offset, y_offset, canvas_h)

    # ── forward transform ────────────────────────────────────────────────

    def to_canvas(self, x, y):
        """World (x, y) → base canvas (cx, cy).  Y is flipped."""
        cx = self.x_offset + (x - self.x_min) * self.scale
        cy = self.canvas_h - self.y_offset - (y - self.y_min) * self.scale
        return cx, cy

    def to_canvas_pts(self, points_xy):
        return [self.to_canvas(x, y) for x, y in points_xy]

    # ── inverse transform ────────────────────────────────────────────────

    def to_world(self, cx, cy):
        """Base canvas (cx, cy) → world (x, y)."""
        x = self.x_min + (cx - self.x_offset) / self.scale
        y = self.y_min + (self.canvas_h - self.y_offset - cy) / self.scale
        return x, y

    # ── visibility query ─────────────────────────────────────────────────

    def visible_world_bbox(self, zoom, pan_x, pan_y, canvas_w, canvas_h):
        """Return (x_min, y_min, x_max, y_max) in world coords for the
        currently visible canvas area given the zoom/pan state.

        Screen corners → base coords → world coords.
        """
        corners = [(0, 0), (canvas_w, 0), (canvas_w, canvas_h), (0, canvas_h)]
        wx_list, wy_list = [], []
        for sx, sy in corners:
            bx = (sx - pan_x) / zoom
            by = (sy - pan_y) / zoom
            wx, wy = self.to_world(bx, by)
            wx_list.append(wx)
            wy_list.append(wy)
        return min(wx_list), min(wy_list), max(wx_list), max(wy_list)

    def pipeline_world_bbox(self):
        """Bounding box of the original pipeline points in world coordinates."""
        return self.x_min, self.y_min, self.x_max, self.y_max


def world_to_canvas(points_xy, canvas_w, canvas_h, padding=48):
    """Map (x, y) world coords to (cx, cy) canvas pixel coords.

    Fits all points uniformly inside the canvas with `padding` pixels on
    every side. Y axis is flipped: world Y increases upward, canvas Y
    increases downward.

    Returns a list of (cx, cy) float pairs in the same order as the input.
    Handles degenerate cases (single point, zero-extent axis) without raising.
    """
    t = WorldTransform.build(points_xy, canvas_w, canvas_h, padding)
    if t is None:
        return []
    return t.to_canvas_pts(points_xy)


# ---------------------------------------------------------------------------
# Arc parameters for bend visualisation
# ---------------------------------------------------------------------------

def arc_params(p_prev, p_cur, p_next, radius=18):
    """Compute tkinter create_arc() kwargs for the bend angle arc at p_cur.

    p_prev, p_cur, p_next are (cx, cy) canvas coordinates (Y already
    flipped by world_to_canvas). Returns (x0, y0, x1, y1, start, extent)
    or None if degenerate.

    Tkinter arc angles are CCW from east (positive x-axis). Because the
    canvas Y axis is downward, a positive extent sweeps clockwise on screen.
    The arc is drawn inside the bend (between the two pipe arms).
    """
    dx_in  = p_cur[0] - p_prev[0]
    dy_in  = p_cur[1] - p_prev[1]
    dx_out = p_next[0] - p_cur[0]
    dy_out = p_next[1] - p_cur[1]

    len_in  = math.hypot(dx_in,  dy_in)
    len_out = math.hypot(dx_out, dy_out)
    if len_in == 0 or len_out == 0:
        return None

    # Angles in tkinter convention: negate dy to convert canvas→math frame
    angle_in  = math.degrees(math.atan2(-dy_in,  dx_in))
    angle_out = math.degrees(math.atan2(-dy_out, dx_out))

    # Arc starts pointing backward along the incoming pipe (toward p_prev)
    start = (angle_in + 180.0) % 360.0

    # Sweep toward the outgoing pipe direction, taking the shorter arc
    extent = angle_out - start
    while extent >  180.0:
        extent -= 360.0
    while extent < -180.0:
        extent += 360.0

    x0 = p_cur[0] - radius
    y0 = p_cur[1] - radius
    x1 = p_cur[0] + radius
    y1 = p_cur[1] + radius

    return (x0, y0, x1, y1, start, extent)


def label_offset(p_prev, p_cur, p_next, distance=30):
    """Return (dx, dy) canvas offset for the bend-angle label at p_cur.

    The label is placed on the outside of the bend (away from the pipe)
    along the outward bisector of the two pipe directions.
    """
    dx_in  = p_cur[0] - p_prev[0]
    dy_in  = p_cur[1] - p_prev[1]
    dx_out = p_next[0] - p_cur[0]
    dy_out = p_next[1] - p_cur[1]

    len_in  = math.hypot(dx_in,  dy_in)
    len_out = math.hypot(dx_out, dy_out)
    if len_in == 0 or len_out == 0:
        return (distance, 0.0)

    ux_in  = dx_in  / len_in
    uy_in  = dy_in  / len_in
    ux_out = dx_out / len_out
    uy_out = dy_out / len_out

    # Outward bisector = negative of the average incoming+outgoing unit vecs
    bx = -(ux_in + ux_out)
    by = -(uy_in + uy_out)
    blen = math.hypot(bx, by)
    if blen < 1e-9:
        # Vectors cancel (near-straight or exact U-turn): use left perpendicular
        bx, by = -uy_in, ux_in
        blen = 1.0

    return (bx / blen * distance, by / blen * distance)


# ---------------------------------------------------------------------------
# Loss-to-colour and dot sizing
# ---------------------------------------------------------------------------

def loss_color(minor_loss, max_loss):
    """Return a '#RRGGBB' hex colour on a green → yellow → red ramp.

    Colour encodes how large this bend's minor loss is relative to the
    worst bend in the pipeline. Straight vertices (K=0) should pass
    max_loss=0 and receive the neutral grey fallback.
    """
    if max_loss <= 0:
        return "#90a4ae"  # neutral blue-grey for straight/no-bend

    t = max(0.0, min(1.0, minor_loss / max_loss))

    # Two-segment ramp: green(0,163,80) → yellow(255,193,7) → red(244,67,54)
    if t < 0.5:
        s = t * 2
        r = int(0   + s * 255)
        g = int(163 + s * (193 - 163))
        b = int(80  + s * (7   - 80))
    else:
        s = (t - 0.5) * 2
        r = int(255 + s * (244 - 255))
        g = int(193 + s * (67  - 193))
        b = int(7   + s * (54  - 7))

    return f"#{r:02x}{g:02x}{b:02x}"


def dot_radius(minor_loss, max_loss, min_r=5, max_r=13):
    """Scale dot radius linearly with minor loss fraction [min_r, max_r]."""
    if max_loss <= 0:
        return min_r
    t = max(0.0, min(1.0, minor_loss / max_loss))
    return min_r + t * (max_r - min_r)
