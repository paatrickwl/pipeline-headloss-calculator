"""GeoTIFF basemap support for the DXF preview canvas.

UTM zone catalogue, GeoTIFF CRS detection, windowed resampled tile reading,
and overlap validation.  Heavy geospatial imports (rasterio, pyproj, numpy,
PIL) are deferred to function bodies so the module can be imported without
those packages installed — callers receive an ImportError with a clear
message pointing to requirements.txt.

May NOT import tkinter, customtkinter, or any other src module.
"""

# ---------------------------------------------------------------------------
# UTM zone catalogue  (60S → 1S  then  1N → 60N)
# ---------------------------------------------------------------------------

def _lon_label(lon):
    return f"{abs(lon)}°{'W' if lon < 0 else 'E'}"


def _zone_lon_range(zone_number):
    w = (zone_number - 1) * 6 - 180
    return w, w + 6


def _build_utm_zones():
    zones = []
    for z in range(60, 0, -1):          # 60S … 1S
        w, e = _zone_lon_range(z)
        zones.append({
            "zone": z, "hemisphere": "S", "epsg": 32700 + z,
            "label": f"Zone {z}S  ({_lon_label(w)} – {_lon_label(e)}  ·  Southern Hemisphere)",
        })
    for z in range(1, 61):              # 1N … 60N
        w, e = _zone_lon_range(z)
        zones.append({
            "zone": z, "hemisphere": "N", "epsg": 32600 + z,
            "label": f"Zone {z}N  ({_lon_label(w)} – {_lon_label(e)}  ·  Northern Hemisphere)",
        })
    return zones


UTM_ZONES = _build_utm_zones()   # 120 entries, indices 0-119

# First 60 entries are South; this is the listbox row of the North separator.
NORTH_SEPARATOR_INDEX = 60

# Index in UTM_ZONES for Zone 50S (EPSG 32750) — default for Indonesia.
DEFAULT_ZONE_INDEX = next(i for i, z in enumerate(UTM_ZONES) if z["epsg"] == 32750)


# ---------------------------------------------------------------------------
# GeoTIFF helpers
# ---------------------------------------------------------------------------

def detect_tiff_epsg(tiff_path):
    """Return the integer EPSG code embedded in the GeoTIFF, or None.

    Returns None if the file has no CRS metadata or if rasterio cannot
    parse it.
    """
    try:
        import rasterio
    except ImportError:
        raise ImportError(
            "rasterio is required for basemap support.  "
            "Run: pip install rasterio"
        )
    try:
        with rasterio.open(tiff_path) as src:
            crs = src.crs
            return crs.to_epsg() if crs is not None else None
    except Exception:
        return None


def tiff_bounds_in_epsg(tiff_path, dst_epsg):
    """Return (x_min, y_min, x_max, y_max) of the GeoTIFF in dst_epsg coords.

    Returns None if the tiff has no CRS or reprojection fails.
    """
    try:
        import rasterio
        from rasterio.warp import transform_bounds
        from rasterio.crs import CRS
    except ImportError:
        raise ImportError("rasterio is required for basemap support.")
    try:
        with rasterio.open(tiff_path) as src:
            if src.crs is None:
                return None
            dst_crs = CRS.from_epsg(dst_epsg)
            b = transform_bounds(src.crs, dst_crs, *src.bounds)
            return (b[0], b[1], b[2], b[3])
    except Exception:
        return None


def overlap_fraction(tiff_path, dxf_epsg, dxf_bbox):
    """Return the fraction [0.0, 1.0] of dxf_bbox covered by the GeoTIFF.

    Values below 0.10 indicate likely CRS mismatch or wrong UTM zone.
    """
    tiff_b = tiff_bounds_in_epsg(tiff_path, dxf_epsg)
    if tiff_b is None:
        return 0.0

    dx_min, dy_min, dx_max, dy_max = dxf_bbox
    tx_min, ty_min, tx_max, ty_max = tiff_b

    ix_min = max(tx_min, dx_min)
    iy_min = max(ty_min, dy_min)
    ix_max = min(tx_max, dx_max)
    iy_max = min(ty_max, dy_max)

    if ix_min >= ix_max or iy_min >= iy_max:
        return 0.0

    inter_area = (ix_max - ix_min) * (iy_max - iy_min)
    dxf_area   = max(1e-9, (dx_max - dx_min) * (dy_max - dy_min))
    return min(1.0, inter_area / dxf_area)


def read_basemap_window(tiff_path, dxf_epsg, world_bbox, out_w, out_h):
    """Read a clipped, resampled RGB tile from a GeoTIFF.

    Reads only pixels that fall within *world_bbox* (in dxf_epsg UTM
    coordinates), resampled to (out_w × out_h) pixels via bilinear
    interpolation.  Handles any band count and common pixel dtypes.

    Returns:
        numpy ndarray of shape (out_h, out_w, 3) dtype uint8, or
        None if the request falls entirely outside the image.

    Raises:
        ImportError  — if rasterio / numpy are not installed
        ValueError   — if the GeoTIFF has no embedded CRS
    """
    try:
        import numpy as np
        import rasterio
        from rasterio.crs import CRS
        from rasterio.warp import transform_bounds
        from rasterio.windows import from_bounds
        from rasterio.enums import Resampling
    except ImportError:
        raise ImportError(
            "rasterio and numpy are required for basemap support.  "
            "Run: pip install rasterio"
        )

    dxf_x_min, dxf_y_min, dxf_x_max, dxf_y_max = world_bbox

    with rasterio.open(tiff_path) as src:
        if src.crs is None:
            raise ValueError(
                "GeoTIFF has no embedded CRS — cannot align with the pipeline."
            )

        dst_crs = CRS.from_epsg(dxf_epsg)

        # Transform world_bbox from dxf_epsg → tiff native CRS
        bbox_native = transform_bounds(
            dst_crs, src.crs,
            dxf_x_min, dxf_y_min, dxf_x_max, dxf_y_max,
        )

        # Clip to the image footprint
        tb = src.bounds
        clipped = (
            max(bbox_native[0], tb.left),
            max(bbox_native[1], tb.bottom),
            min(bbox_native[2], tb.right),
            min(bbox_native[3], tb.top),
        )
        if clipped[0] >= clipped[2] or clipped[1] >= clipped[3]:
            return None   # request doesn't overlap the image at all

        window = from_bounds(*clipped, src.transform)

        n_bands = min(src.count, 4)
        indexes = list(range(1, n_bands + 1))
        data = src.read(
            indexes=indexes,
            out_shape=(n_bands, max(1, out_h), max(1, out_w)),
            window=window,
            resampling=Resampling.bilinear,
        )
        dtype = str(src.dtypes[0])

    return _to_rgb_uint8(data, dtype)


def _to_rgb_uint8(data, dtype):
    """Convert a (bands, H, W) array to (H, W, 3) uint8 RGB."""
    import numpy as np

    if dtype == "uint8":
        arr = data.astype(np.uint8)
    elif dtype == "uint16":
        arr = (data >> 8).astype(np.uint8)
    elif dtype in ("float32", "float64"):
        lo, hi = float(data.min()), float(data.max())
        span = hi - lo if hi > lo else 1.0
        arr = ((data - lo) / span * 255.0).astype(np.uint8)
    else:
        arr = np.clip(data, 0, 255).astype(np.uint8)

    n = arr.shape[0]
    if n == 1:
        return np.stack([arr[0], arr[0], arr[0]], axis=2)
    if n == 3:
        return np.transpose(arr, (1, 2, 0))
    # RGBA → composite onto white
    r, g, b = arr[0], arr[1], arr[2]
    a = arr[3].astype(np.float32) / 255.0

    def blend(c):
        return np.clip(c * a + 255.0 * (1.0 - a), 0, 255).astype(np.uint8)

    return np.stack([blend(r), blend(g), blend(b)], axis=2)
