"""
Report data fetcher and parser.
Pulls actual EWH / debit / rain / elevation from two Google Sheets exports.
"""
from __future__ import annotations

import datetime
import io
from dataclasses import dataclass, field

import requests
import openpyxl


# ── Data classes ──────────────────────────────────────────────────────────────

@dataclass
class DailyRain:
    date: datetime.date
    rain_hours: float
    intensity_mm: float


@dataclass
class PumpDailyActual:
    date: datetime.date
    pump_id: str
    ewh: float
    standby_hours: float
    breakdown_hours: float
    debit_actual: float
    debit_plan: float

    @property
    def pa_pct(self) -> float:
        return max(0.0, (24.0 - self.breakdown_hours) / 24.0 * 100.0)

    @property
    def ua_pct(self) -> float:
        denom = 24.0 - self.breakdown_hours
        if denom <= 0:
            return 0.0
        return max(0.0, (denom - self.standby_hours) / denom * 100.0)


@dataclass
class ReportActuals:
    rain: dict[datetime.date, DailyRain] = field(default_factory=dict)
    # sump_name -> date -> elevation
    elevations: dict[str, dict[datetime.date, float]] = field(default_factory=dict)
    # app_pump_id -> date -> PumpDailyActual
    pump_actuals: dict[str, dict[datetime.date, PumpDailyActual]] = field(default_factory=dict)


# ── Google Sheets helpers ─────────────────────────────────────────────────────

def _sheet_id(url: str) -> str:
    parts = url.split("/d/")
    if len(parts) < 2:
        raise ValueError(f"Invalid Google Sheets URL: {url}")
    return parts[1].split("/")[0]


def fetch_workbook(sheet_url: str, timeout: int = 45) -> openpyxl.Workbook:
    """Download a Google Sheet as XLSX and return an openpyxl Workbook."""
    sid = _sheet_id(sheet_url)
    export_url = f"https://docs.google.com/spreadsheets/d/{sid}/export?format=xlsx"
    resp = requests.get(export_url, timeout=timeout)
    resp.raise_for_status()
    return openpyxl.load_workbook(io.BytesIO(resp.content), data_only=True)


def _to_date(val) -> datetime.date | None:
    if isinstance(val, datetime.datetime):
        return val.date()
    if isinstance(val, datetime.date):
        return val
    return None


def _flt(val) -> float:
    try:
        return float(val) if val is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


# ── Rain parser ("1. Rain & Slippery") ───────────────────────────────────────
# Col B=date, C=rain_hours, D=rain_freq (unused), G=intensity_mm
# One row per day, site-wide.

def parse_rain(wb: openpyxl.Workbook) -> dict[datetime.date, DailyRain]:
    ws = wb["1. Rain & Slippery"]
    rain: dict[datetime.date, DailyRain] = {}
    for row in ws.iter_rows(min_row=2, values_only=True):
        d = _to_date(row[1])          # col B
        if d is None:
            continue
        rain[d] = DailyRain(
            date=d,
            rain_hours=_flt(row[2]),  # col C
            intensity_mm=_flt(row[6]),  # col G
        )
    return rain


# ── Elevation parser ("1. Raw Elevasi") ──────────────────────────────────────
# Col B=date (forward-fill within date group), C=sump_name, D=elevation.
# Multiple sump rows per date.

def parse_elevations(wb: openpyxl.Workbook) -> dict[str, dict[datetime.date, float]]:
    ws = wb["1. Raw Elevasi"]
    elevations: dict[str, dict[datetime.date, float]] = {}
    current_date: datetime.date | None = None
    for row in ws.iter_rows(min_row=2, values_only=True):
        d = _to_date(row[1])          # col B
        if d is not None:
            current_date = d
        if current_date is None:
            continue
        sump = str(row[2]).strip() if row[2] else None  # col C
        elv = row[3]                                     # col D
        if not sump or elv is None:
            continue
        try:
            elv_f = float(elv)
        except (TypeError, ValueError):
            continue
        elevations.setdefault(sump, {})[current_date] = elv_f
    return elevations


# ── EWH parser (per-pump tabs) ────────────────────────────────────────────────
# Col B=date (present on Night row, may be blank for Day row), C=Shift,
# H=EWH, I=Standby, J=Breakdown.  Aggregate Day+Night per date.

def parse_ewh_tab(
    ws: openpyxl.worksheet.worksheet.Worksheet,
) -> dict[datetime.date, dict]:
    daily: dict[datetime.date, dict] = {}
    current_date: datetime.date | None = None
    for row in ws.iter_rows(min_row=3, values_only=True):
        d = _to_date(row[1])   # col B
        if d is not None:
            current_date = d
        if current_date is None:
            continue
        entry = daily.setdefault(current_date, {"ewh": 0.0, "standby": 0.0, "breakdown": 0.0})
        entry["ewh"]       += _flt(row[7])   # col H
        entry["standby"]   += _flt(row[8])   # col I
        entry["breakdown"] += _flt(row[9])   # col J
    return daily


def parse_all_ewh(
    wb: openpyxl.Workbook,
    tab_names: list[str],
) -> dict[str, dict[datetime.date, dict]]:
    result: dict[str, dict[datetime.date, dict]] = {}
    for tab in tab_names:
        if tab in wb.sheetnames:
            result[tab] = parse_ewh_tab(wb[tab])
    return result


# ── Debit parser ("Database Debit") ──────────────────────────────────────────
# Pump blocks are side-by-side, 8 cols each, separated by 1 blank col.
# Within each block: col0=date, col6=debit_actual, col7=debit_plan.
# Pump ID is found by scanning early rows for text matching pump naming.

def _find_pump_blocks(ws: openpyxl.worksheet.worksheet.Worksheet) -> list[tuple[str, int]]:
    """Return list of (pump_id, start_col_0based) by scanning rows 1-5."""
    blocks: list[tuple[str, int]] = []
    for row_idx in range(1, 6):
        row_vals = [c.value for c in ws[row_idx]]
        candidates = []
        for ci, val in enumerate(row_vals):
            if val and isinstance(val, str):
                v = val.strip()
                if any(v.startswith(pfx) for pfx in ("MF", "PA", "MH", "KGS", "KGU")):
                    candidates.append((v, ci))
        if candidates:
            blocks = candidates
            break
    return blocks


def _find_data_start_row(ws, col_idx: int) -> int:
    """Find first row (1-based) where the given column contains a date."""
    for ri in range(4, 25):
        val = ws.cell(row=ri, column=col_idx + 1).value
        if _to_date(val) is not None:
            return ri
    return 5  # fallback


def parse_debit(wb: openpyxl.Workbook) -> dict[str, dict[datetime.date, dict]]:
    if "Database Debit" not in wb.sheetnames:
        return {}
    ws = wb["Database Debit"]
    blocks = _find_pump_blocks(ws)
    if not blocks:
        return {}

    result: dict[str, dict[datetime.date, dict]] = {}
    for pump_id, start_col in blocks:
        data_row = _find_data_start_row(ws, start_col)
        daily: dict[datetime.date, dict] = {}
        for row in ws.iter_rows(min_row=data_row, values_only=True):
            if start_col >= len(row):
                continue
            d = _to_date(row[start_col])
            if d is None:
                continue
            debit_act  = _flt(row[start_col + 6]) if start_col + 6 < len(row) else 0.0
            debit_plan = _flt(row[start_col + 7]) if start_col + 7 < len(row) else 0.0
            daily[d] = {"debit_actual": debit_act, "debit_plan": debit_plan}
        result[pump_id] = daily
    return result


# ── Monitoring xlsx parser ────────────────────────────────────────────────────

def _find_tab_for_month(wb: openpyxl.Workbook, year: int, month: int) -> str | None:
    """Find the tab whose name starts with MMYY (e.g. '0626' for June 2026)."""
    prefix = f"{month:02d}{str(year)[-2:]}"
    for name in wb.sheetnames:
        if name.startswith(prefix):
            return name
    return None


def _find_tanggal_rows(ws) -> list[int]:
    """Return 1-based row indices where col A == 'TANGGAL'."""
    rows = []
    for ri in range(1, ws.max_row + 1):
        if ws.cell(ri, 1).value == "TANGGAL":
            rows.append(ri)
    return rows


def _read_daily_pump_table(
    ws,
    header_row: int,
    target_pump_ids: list[str],
) -> dict[datetime.date, dict[str, float]]:
    """
    Read one daily block starting at header_row.
    col A = date, cols B+ = pump IDs (taken from header_row).
    Stops when col A is a non-date label (e.g. 'AVG MONTHLY').
    Returns {date: {pump_id: value}}.
    """
    col_map: dict[int, str] = {}
    ci = 2
    while ci <= ws.max_column:
        val = ws.cell(header_row, ci).value
        if val is None:
            ci += 1
            continue
        if not isinstance(val, str):
            break
        pid = val.strip()
        if pid in target_pump_ids:
            col_map[ci] = pid
        ci += 1

    result: dict[datetime.date, dict[str, float]] = {}
    for ri in range(header_row + 1, ws.max_row + 1):
        cell_val = ws.cell(ri, 1).value
        d = _to_date(cell_val)
        if d is None:
            if cell_val is not None:
                break
            continue
        row_vals: dict[str, float] = {}
        for col_i, pid in col_map.items():
            row_vals[pid] = _flt(ws.cell(ri, col_i).value)
        result[d] = row_vals
    return result


def parse_monitoring_xlsx(
    xlsx_path: str,
    pump_ids: list[str],
    date_start: datetime.date,
    date_end: datetime.date,
    on_progress=None,
) -> dict[str, dict[datetime.date, "PumpDailyActual"]]:
    """
    Parse the Monitoring PA/UA xlsx (3 stacked tables per tab).
    Table 1 = daily EWH, Table 2 = daily Breakdown, Table 3 = HDPE BD (ignored).
    Tab naming: MMYY prefix (e.g. '0626(BD Inc HDPE)' matches month=6, year=2026).
    Returns {pump_id: {date: PumpDailyActual}} with debit_actual=0 (filled later).
    """
    def _prog(msg: str):
        if on_progress:
            on_progress(msg)

    months_needed: set[tuple[int, int]] = set()
    d = date_start
    while d <= date_end:
        months_needed.add((d.year, d.month))
        d = (d.replace(day=1) + datetime.timedelta(days=32)).replace(day=1)

    wb = openpyxl.load_workbook(xlsx_path, data_only=True)

    all_ewh: dict[str, dict[datetime.date, float]] = {p: {} for p in pump_ids}
    all_bd:  dict[str, dict[datetime.date, float]] = {p: {} for p in pump_ids}

    for (year, month) in sorted(months_needed):
        tab = _find_tab_for_month(wb, year, month)
        if tab is None:
            _prog(f"⚠ No tab found for {month:02d}/{year} in xlsx.")
            continue
        _prog(f"Reading tab '{tab}'…")
        ws = wb[tab]
        tanggal_rows = _find_tanggal_rows(ws)

        if len(tanggal_rows) >= 1:
            for d, vals in _read_daily_pump_table(ws, tanggal_rows[0], pump_ids).items():
                if date_start <= d <= date_end:
                    for pid, v in vals.items():
                        all_ewh[pid][d] = v

        if len(tanggal_rows) >= 2:
            for d, vals in _read_daily_pump_table(ws, tanggal_rows[1], pump_ids).items():
                if date_start <= d <= date_end:
                    for pid, v in vals.items():
                        all_bd[pid][d] = v

    result: dict[str, dict[datetime.date, PumpDailyActual]] = {}
    for pid in pump_ids:
        daily: dict[datetime.date, PumpDailyActual] = {}
        for d in set(all_ewh.get(pid, {})) | set(all_bd.get(pid, {})):
            ewh = all_ewh.get(pid, {}).get(d, 0.0)
            bd  = all_bd.get(pid, {}).get(d, 0.0)
            stb = max(0.0, 24.0 - ewh - bd)
            daily[d] = PumpDailyActual(
                date=d, pump_id=pid,
                ewh=ewh, standby_hours=stb, breakdown_hours=bd,
                debit_actual=0.0, debit_plan=0.0,
            )
        result[pid] = daily
    return result


# ── Main assembler ────────────────────────────────────────────────────────────

def _open_workbook(local_path: "str | None", sheet_url: str,
                   label: str, on_progress) -> openpyxl.Workbook:
    """Load from local file when provided, else download from Google Sheets URL."""
    if local_path:
        if on_progress:
            on_progress(f"Reading {label} from local file…")
        return openpyxl.load_workbook(local_path, data_only=True)
    if on_progress:
        on_progress(f"Downloading {label} sheet…")
    return fetch_workbook(sheet_url)


def load_report_actuals(
    xlsx_path: str,
    debit_sheet_url: str,
    rain_elv_sheet_url: str,
    pump_ids: list[str],
    date_start: datetime.date,
    date_end: datetime.date,
    on_progress=None,
    debit_xlsx_path: "str | None" = None,
    rain_xlsx_path: "str | None" = None,
) -> ReportActuals:
    def _prog(msg: str):
        if on_progress:
            on_progress(msg)

    _prog("Parsing monitoring xlsx (EWH + BD)…")
    pump_actuals = parse_monitoring_xlsx(
        xlsx_path, pump_ids, date_start, date_end, on_progress=on_progress)

    if debit_xlsx_path or debit_sheet_url:
        try:
            wb_debit = _open_workbook(debit_xlsx_path, debit_sheet_url,
                                      "Debit", on_progress)
            _prog("Parsing debit data…")
            debit_by_block = parse_debit(wb_debit)
            for pid in pump_ids:
                for d, rec in debit_by_block.get(pid, {}).items():
                    if pid in pump_actuals and d in pump_actuals[pid]:
                        pump_actuals[pid][d].debit_actual = rec["debit_actual"]
                        pump_actuals[pid][d].debit_plan   = rec["debit_plan"]
        except Exception as exc:
            _prog(f"⚠ Debit error: {exc}")

    wb_rain = _open_workbook(rain_xlsx_path, rain_elv_sheet_url,
                             "Rain & Elevation", on_progress)

    _prog("Parsing rainfall…")
    rain = parse_rain(wb_rain)

    _prog("Parsing elevations…")
    elevations = parse_elevations(wb_rain)

    _prog("Done.")
    return ReportActuals(rain=rain, elevations=elevations, pump_actuals=pump_actuals)
