"""Shift-wise Loading Point stock summary and complete bin-coloured Excel.

Additive reporting only: reads one committed Dashboard/Google snapshot, never
writes inventory, fetches Google, rebuilds dashboards, or imports app.py.
The existing WhatsApp Gateway sends the message before the Excel document.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from yard_heatmap_whatsapp_report import (
    IST, SHIFT_TIMES, ReportConfig as HeatmapConfig, ReportError,
    SnapshotUnavailable, _as_bool, _as_int, _clean, _next_shift_after,
    _now_ist, _parse_datetime, _standalone_engine, submit_to_gateway, text,
)

LOG = logging.getLogger("yard.loading_point_stock_report")
LOADING_POINTS = ("LP1", "LP2", "LP3", "LP7", "LP9", "LP11", "LP12")


@dataclass(frozen=True)
class StockReportConfig:
    gateway: HeatmapConfig
    report_dir: Path
    state_db_path: Path
    enabled: bool
    source_max_age_seconds: int
    snapshot_wait_seconds: int
    snapshot_poll_seconds: float

    @classmethod
    def from_environment(cls, app_root: str | os.PathLike[str] | None = None) -> "StockReportConfig":
        gateway = HeatmapConfig.from_environment(app_root)
        report_dir = Path(os.getenv("YARD_LOADING_POINT_REPORT_DIR") or
                          gateway.root_dir / "reports" / "loading_point_stock").resolve()
        state_db = Path(os.getenv("YARD_LOADING_POINT_STATE_DB_PATH") or
                        report_dir / "loading_point_schedule.sqlite3").resolve()
        # Permit one configured source-sync cycle plus 120s transport grace.
        # The existing PDF's freshness policy and Google refresh loop are unchanged.
        sync_seconds = max(60, _as_int(os.getenv("YARD_SHEET_SYNC_SECONDS"), 1800))
        default_max_age = max(gateway.source_max_age_seconds, sync_seconds + 120)
        return cls(
            gateway=gateway, report_dir=report_dir, state_db_path=state_db,
            enabled=_as_bool(os.getenv("YARD_LOADING_POINT_WHATSAPP_ENABLED"), gateway.whatsapp_enabled),
            source_max_age_seconds=max(30, _as_int(os.getenv("YARD_LOADING_POINT_MAX_SOURCE_AGE_SECONDS"), default_max_age)),
            snapshot_wait_seconds=max(0, _as_int(os.getenv("YARD_LOADING_POINT_SNAPSHOT_WAIT_SECONDS"), gateway.snapshot_wait_seconds)),
            snapshot_poll_seconds=gateway.snapshot_poll_seconds,
        )


@dataclass
class StockSnapshot:
    items: list[dict[str, Any]]
    source_columns: list[str]
    item_columns: list[str]
    meta: dict[str, Any]
    source: dict[str, Any]
    captured_at: datetime
    excluded: dict[str, int]


def _json_object(value: Any, label: str) -> dict[str, Any]:
    try:
        result = value if isinstance(value, dict) else json.loads(value or "{}")
    except (TypeError, ValueError) as exc:
        raise SnapshotUnavailable(f"Invalid JSON in {label}; report not sent.") from exc
    if not isinstance(result, dict):
        raise SnapshotUnavailable(f"Expected an object in {label}; report not sent.")
    return result


def _stock_group(item: dict[str, Any]) -> str:
    """Same precedence/population as Dashboard V2; never change its category."""
    if _as_int(item.get("is_ayrd")):
        return "AYRD"
    if _clean(item.get("special_category")):
        return "SPECIAL"
    if _as_int(item.get("allowed_primary_bin")) and item.get("item_type") in {"Plate", "Coil"}:
        return "NORMAL"
    return "OUT_OF_SCOPE"


def read_stock_snapshot(engine: Any, config: StockReportConfig,
                        mapper: Callable[[Any], str | None] | None = None) -> StockSnapshot:
    """Copy all published current records/raw columns in one read-only PG view."""
    if text is None:
        raise ReportError("SQLAlchemy and psycopg are required for PostgreSQL reporting.")
    if mapper is None:
        # Use only the pure confirmed-territory function; never build a vehicle
        # snapshot (that path also records journeys/alerts).
        from vehicle_sequencing import map_bin_to_loading_point
        mapper = map_bin_to_loading_point
    connection = engine.connect().execution_options(isolation_level="REPEATABLE READ")
    transaction = None
    try:
        transaction = connection.begin()
        connection.execute(text("SET TRANSACTION READ ONLY"))
        connection.execute(text("SET LOCAL statement_timeout = '30s'"))
        connection.execute(text("SET LOCAL lock_timeout = '5s'"))
        meta_row = connection.execute(text(
            "SELECT source_version,source_rows,source_imported_at,built_at,payload_json,build_error "
            "FROM dashboard_v2_meta WHERE id=1"
        )).mappings().first()
        source_row = connection.execute(text(
            "SELECT source_version,row_count,imported_at,fetched_at,last_error "
            "FROM google_sheet_sync_state WHERE id=1"
        )).mappings().first()
        if not meta_row or not source_row:
            raise SnapshotUnavailable("Dashboard/source snapshot has not been published yet.")
        meta, source = dict(meta_row), dict(source_row)
        if _clean(meta.get("build_error")) or _clean(source.get("last_error")):
            raise SnapshotUnavailable("Snapshot update failed: " +
                                      _clean(meta.get("build_error") or source.get("last_error"))[:500])
        payload = _json_object(meta.get("payload_json"), "Dashboard payload")
        quality = payload.get("quality") or {}
        if quality.get("validation_pass") is False:
            raise SnapshotUnavailable("Dashboard reports incomplete/unreconciled source data; waiting for a valid snapshot.")
        version = _as_int(source.get("source_version"))
        if not version or version != _as_int(meta.get("source_version")) or version != _as_int((payload.get("meta") or {}).get("source_version")):
            raise SnapshotUnavailable("Dashboard and Google source versions do not yet match.")
        if _parse_datetime(meta.get("built_at")) is None:
            raise SnapshotUnavailable("Dashboard build timestamp is invalid.")
        source_time = _parse_datetime(source.get("fetched_at") or source.get("imported_at"))
        if source_time is None:
            raise SnapshotUnavailable("Google source freshness timestamp is unavailable.")
        captured_at = _now_ist()
        age = (captured_at - source_time).total_seconds()
        if age < -300 or age > config.source_max_age_seconds:
            raise SnapshotUnavailable(f"Source age is {age:.0f}s; permitted maximum is {config.source_max_age_seconds}s.")

        # No LIMIT, batching cap, web API pagination, or per-row database queries.
        raw_records = connection.execute(text(
            "SELECT row_no,row_json FROM google_sheet_snapshot ORDER BY row_no"
        )).mappings().all()
        if len(raw_records) != _as_int(source.get("row_count")) or len(raw_records) != _as_int(meta.get("source_rows")):
            raise SnapshotUnavailable("Source row counts do not match the published Dashboard.")
        if not raw_records:
            raise SnapshotUnavailable("Google source snapshot has no rows.")
        result = connection.execute(text("SELECT * FROM dashboard_v2_items ORDER BY bin_code,material_key"))
        item_columns = list(result.keys())
        published_items = [dict(row) for row in result.mappings().all()]
        if "current_items" in quality and len(published_items) != _as_int(quality["current_items"]):
            raise SnapshotUnavailable("Dashboard detail row count does not reconcile with its published payload.")
        transaction.commit()
    except Exception:
        if transaction is not None:
            transaction.rollback()
        raise
    finally:
        connection.close()

    # JSON parsing/grouping/rendering/network transmission happen AFTER releasing
    # the database connection; the complete raw/current view is already copied.
    raw_by_number: dict[int, dict[str, Any]] = {}
    source_columns: list[str] = []
    seen_columns: set[str] = set()
    for record in raw_records:
        number = _as_int(record.get("row_no"))
        if number <= 0 or number in raw_by_number:
            raise SnapshotUnavailable("Source snapshot contains invalid/duplicate row numbers.")
        raw = _json_object(record.get("row_json"), f"source data row {number}")
        raw_by_number[number] = raw
        for column in raw:
            if column not in seen_columns:
                source_columns.append(column)
                seen_columns.add(column)

    items: list[dict[str, Any]] = []
    excluded: Counter[str] = Counter()
    for item in published_items:
        lp = mapper(item.get("bin_code"))
        if lp not in LOADING_POINTS:
            excluded[str(lp) if lp else "UNMAPPED"] += 1
            continue
        number = _as_int(item.get("source_row_no"))
        if number not in raw_by_number:
            raise SnapshotUnavailable(f"Current material {item.get('material_key')} has no matching source row {number}.")
        item["_source"] = raw_by_number[number]
        item["_loading_point"] = lp
        item["_stock_group"] = _stock_group(item)
        items.append(item)
    meta.pop("payload_json", None)
    return StockSnapshot(items, source_columns, item_columns, meta, source, captured_at, dict(excluded))


def wait_for_stock_snapshot(engine: Any, config: StockReportConfig) -> StockSnapshot:
    deadline = time.monotonic() + config.snapshot_wait_seconds
    while True:
        try:
            return read_stock_snapshot(engine, config)
        except Exception as exc:
            if time.monotonic() >= deadline:
                raise SnapshotUnavailable(f"Loading Point stock snapshot unavailable: {exc}") from exc
            LOG.warning("Waiting for source-consistent Loading Point stock: %s", exc)
            time.sleep(min(config.snapshot_poll_seconds, max(0.0, deadline - time.monotonic())))



# Excel output uses the application's existing openpyxl dependency.
import colorsys
import json
import math
import re
import textwrap
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path


def _stock_decimal(value):
    try:
        result = Decimal(str(value if value not in (None, "") else 0))
    except (InvalidOperation, ValueError) as exc:
        raise ReportError(f"Invalid stock quantity: {value!r}") from exc
    if not result.is_finite() or result < 0:
        raise ReportError(f"Invalid stock quantity: {value!r}")
    return result


def _bin_sort_key(value):
    return tuple((0, int(part)) if part.isdigit() else (1, part.casefold())
                 for part in re.split(r"(\d+)", str(value)))


def build_stock_summary(snapshot):
    """Reconcile every exported row; normal FG/WIP follows Dashboard categories."""
    weight_keys = ("fg_t", "wip_t", "blank_t", "other_t", "total_t")

    def empty():
        return {"row_count": 0, "bin_count": 0,
                **{key: Decimal(0) for key in weight_keys}}

    totals = empty()
    by_lp = {lp: empty() for lp in LOADING_POINTS}
    by_bin = {}
    lp_bins = defaultdict(set)
    for item in snapshot.items:
        lp = item.get("_loading_point")
        code = str(item.get("bin_code") or "")
        category = str(item.get("category") or "BLANK").upper()
        group = item.get("_stock_group", "NORMAL")
        if lp not in by_lp or not code:
            raise ReportError("An exported stock row has no valid loading point/bin.")
        if category not in {"FG", "WIP", "BLANK"}:
            raise ReportError(f"Unknown Dashboard category for bin {code}: {category}")
        if group not in {"NORMAL", "SPECIAL", "AYRD", "OUT_OF_SCOPE"}:
            raise ReportError(f"Unknown stock group for bin {code}: {group}")
        if code not in by_bin:
            by_bin[code] = {**empty(), "loading_point": lp}
        elif by_bin[code]["loading_point"] != lp:
            raise ReportError(f"Bin {code} was assigned to more than one loading point.")
        quantity = _stock_decimal(item.get("qty"))
        bucket = category.lower() + "_t" if group == "NORMAL" else "other_t"
        for rec in (totals, by_lp[lp], by_bin[code]):
            rec["row_count"] += 1
            rec[bucket] += quantity
            rec["total_t"] += quantity
        lp_bins[lp].add(code)
    totals["bin_count"] = len(by_bin)
    for lp in LOADING_POINTS:
        by_lp[lp]["bin_count"] = len(lp_bins[lp])
    for rec in by_bin.values():
        rec["bin_count"] = 1
    for rec in [totals, *by_lp.values(), *by_bin.values()]:
        if rec["total_t"] != sum((rec[k] for k in weight_keys[:-1]), Decimal(0)):
            raise ReportError("Stock category totals do not reconcile.")
        for key in weight_keys:
            rec[key] = float(rec[key].quantize(Decimal("0.001")))
    return {"totals": totals, "by_lp": by_lp, "by_bin": by_bin}


def build_whatsapp_summary(snapshot, shift):
    summary = build_stock_summary(snapshot)
    lines = ["*JINDAL STEEL — PLATE MILL YARD MANAGEMENT*",
             "*LOADING POINT STOCK — FG / WIP*",
             f"{snapshot.captured_at.strftime('%d-%m-%Y %H:%M')} IST | Shift {shift}",
             "", "*Loading point: FG | WIP (tonnes)*"]
    for lp in LOADING_POINTS:
        rec = summary["by_lp"][lp]
        lines.append(f"{lp}: {rec['fg_t']:,.3f} | {rec['wip_t']:,.3f}")
    total = summary["totals"]
    lines.extend(["", f"*Total FG: {total['fg_t']:,.3f} T*",
                  f"*Total WIP: {total['wip_t']:,.3f} T*",
                  f"Blank status: {total['blank_t']:,.3f} T"])
    if total["other_t"]:
        lines.append(f"Other stock: {total['other_t']:,.3f} T")
    lines.extend([f"All stock: {total['total_t']:,.3f} T | {total['row_count']:,} rows | {total['bin_count']} bins",
                  "FG/WIP totals follow Dashboard normal-stock rules.",
                  "Excel: separate loading-point sheets; each bin has its own colour.",
                  f"Source: {snapshot.source.get('fetched_at') or snapshot.source.get('imported_at') or '-'}",
                  f"Snapshot: {snapshot.meta.get('source_version') or snapshot.source.get('source_version') or '-'}"])
    return "\n".join(lines)


def _excel_value(value):
    """Preserve source text literally, including leading zeroes and '=' prefixes."""
    if value is None:
        return None
    if isinstance(value, (dict, list, tuple)):
        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    elif isinstance(value, Decimal):
        value = float(value)
    elif hasattr(value, "isoformat") and not isinstance(value, str):
        value = value.isoformat()
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ReportError("A non-finite number cannot be preserved in Excel.")
        # Excel only retains 15 significant digits in numeric cells.
        if isinstance(value, int) and len(str(abs(value))) > 15:
            value = str(value)
        else:
            return value
    if not isinstance(value, str):
        value = str(value)
    if len(value.encode("utf-16-le", errors="surrogatepass")) // 2 > 32767:
        raise ReportError("A cell exceeds Excel's 32,767-character limit; report was not truncated.")
    if any(not (c in "\t\n\r" or 0x20 <= ord(c) <= 0xD7FF or
                    0xE000 <= ord(c) <= 0xFFFD or 0x10000 <= ord(c) <= 0x10FFFF)
           for c in value):
        raise ReportError("A source cell contains XML-invalid characters; report was not altered.")
    return value


def _set_excel_cell(cell, value):
    value = _excel_value(value)
    cell.value = value
    if isinstance(value, str):
        cell.data_type = "s"
    return cell


def _bin_colours(codes):
    colours, used = {}, set()
    for i, code in enumerate(sorted(codes, key=_bin_sort_key)):
        candidate = i
        attempts = 0
        while True:
            if attempts < 256:
                hue = (candidate * 0.618033988749895) % 1.0
                lightness = 0.865 + (candidate % 4) * 0.012
                rgb = colorsys.hls_to_rgb(hue, lightness, 0.48 + (candidate % 3) * 0.035)
                colour = "".join(f"{round(component * 255):02X}" for component in rgb)
            else:
                # A large report must not loop forever after RGB rounding exhausts
                # the small HSL band. Enumerate a wider, still light RGB range.
                number = candidate - i - 256
                if number >= 128 ** 3:
                    raise ReportError("Too many bins for distinct readable Excel colours.")
                colour = "".join(f"{128 + (number // (128 ** power)) % 128:02X}"
                                 for power in (2, 1, 0))
            if colour not in used:
                colours[code] = colour
                used.add(colour)
                break
            candidate += 1
            attempts += 1
    return colours


def _workbook_columns(snapshot):
    preferred = ["bin_code", "category", "qty", "batch", "customer", "material_status",
                 "so_no", "so_item", "pieces", "grade", "length", "width", "thickness"]
    current = [key for key in preferred if key in snapshot.item_columns]
    current.extend(key for key in snapshot.item_columns if key not in current)
    if len(set(snapshot.source_columns)) != len(snapshot.source_columns):
        raise ReportError("Duplicate source headers cannot be exported without losing identity.")
    if any(not isinstance(key, str) for key in snapshot.source_columns + current):
        raise ReportError("Source/current column names must be text.")
    friendly = {"bin_code": "Current Bin", "qty": "Current Quantity (T)",
                "category": "Dashboard FG/WIP Category", "source_row_no": "Current Source Data Row",
                "pk_mat_batch": "Current PK Material Batch", "slocation": "Current Storage Location",
                "so_no": "Current SO Number", "so_item": "Current SO Item",
                "is_ayrd": "Current Auction Yard Flag", "allowed_primary_bin": "Current Primary Bin Flag",
                "age_days": "Current Age (Days)", "fi_status": "Current FI Status",
                "sbu_status": "Current SBU Status"}
    columns = [("report", "_loading_point", "Loading Point"),
               ("report", "_stock_group", "Stock Group")]
    columns += [("current", key, friendly.get(key, "Current " + key.replace("_", " ").title()))
                for key in current]
    # Raw headers remain verbatim; resolve collisions only in added report columns.
    used = set(snapshot.source_columns)
    unique = []
    for kind, key, heading in columns:
        base, suffix = heading, 1
        while heading in used:
            suffix += 1
            heading = f"{base} (Report {suffix})"
        used.add(heading)
        unique.append((kind, key, heading))
    unique.extend(("source", key, key) for key in snapshot.source_columns)
    if len(unique) > 16384:
        raise ReportError("Report exceeds Excel's 16,384-column limit; no columns were dropped.")
    return unique


def _row_export_values(item, columns):
    return [_excel_value(item.get("_source", {}).get(key) if kind == "source"
                         else item.get(key, "NORMAL" if key == "_stock_group" else None))
            for kind, key, _heading in columns]


def write_workbook(snapshot, path: Path, shift="TEST"):
    """Write and reopen all eight sheets, verifying every exported value and bin fill."""
    try:
        from openpyxl import Workbook, load_workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
    except ImportError as exc:
        raise ReportError("openpyxl is required for loading-point Excel reports.") from exc
    summary = build_stock_summary(snapshot)
    columns = _workbook_columns(snapshot)
    colours = _bin_colours(summary["by_bin"])
    by_lp = {lp: [] for lp in LOADING_POINTS}
    for item in snapshot.items:
        by_lp[item["_loading_point"]].append(item)
    for records in by_lp.values():
        records.sort(key=lambda item: (_bin_sort_key(item["bin_code"]),
                     str(item.get("batch") or ""), str(item.get("material_key") or "")))
    if any(len(records) + 8 > 1048576 for records in by_lp.values()):
        raise ReportError("A loading point exceeds Excel's row limit; no rows were dropped.")
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    title_fill = PatternFill("solid", fgColor="F47920")
    header_fill = PatternFill("solid", fgColor="446183")
    white = Font(name="Calibri", size=11, color="FFFFFF", bold=True)
    regular = Font(name="Calibri", size=10, color="222222")
    left_align = Alignment(horizontal="left", vertical="top", wrap_text=True, indent=1)
    right_align = Alignment(horizontal="right", vertical="top", wrap_text=True, indent=1)
    border = Border(top=Side(style="thin", color="9CA3AF"))
    source_stamp = str(snapshot.source.get("fetched_at") or snapshot.source.get("imported_at") or "Unavailable")

    def banner(sheet, title, last_col):
        end = min(last_col, 12)
        for row, value in ((1, title),
                           (2, f"Generated: {snapshot.captured_at.strftime('%d-%m-%Y %H:%M:%S')} IST | Shift {shift}"),
                           (3, f"Source checked: {source_stamp} | Version {snapshot.meta.get('source_version') or snapshot.source.get('source_version') or '-'}")):
            sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=end)
            _set_excel_cell(sheet.cell(row, 1), value)
        for cell in sheet[1][:end]:
            cell.fill = title_fill
            cell.font = white
        sheet.row_dimensions[1].height = 26
        sheet.sheet_view.showGridLines = False

    def header(sheet, row, headings):
        for col, value in enumerate(headings, 1):
            cell = _set_excel_cell(sheet.cell(row, col), value)
            cell.font, cell.fill = white, header_fill
            cell.alignment = Alignment(vertical="center", wrap_text=True)
        sheet.row_dimensions[row].height = 32

    def totals_row(sheet, row, label, rec, fill=None):
        values = [label, rec["row_count"], rec["bin_count"], rec["fg_t"], rec["wip_t"],
                  rec["blank_t"], rec["other_t"], rec["total_t"]]
        for col, value in enumerate(values, 1):
            cell = _set_excel_cell(sheet.cell(row, col), value)
            cell.font = regular
            if col >= 4:
                cell.number_format = "#,##0.000"
            if fill:
                cell.fill = fill

    banner(ws, "JINDAL STEEL — LOADING POINT STOCK", 9)
    ws.merge_cells("A4:I4")
    _set_excel_cell(ws["A4"], "All current stock in LP1, LP2, LP3, LP7, LP9, LP11 and LP12; no FI/payment/reservation filter.")
    ws.merge_cells("A5:I5")
    _set_excel_cell(ws["A5"], "FG / WIP / Blank = Dashboard normal stock. Other = special, auction-yard or out-of-scope stock.")
    header(ws, 7, ["Loading Point", "Rows", "Bins", "FG (T)", "WIP (T)", "Blank (T)", "Other (T)", "Total (T)"])
    for row, lp in enumerate(LOADING_POINTS, 8):
        totals_row(ws, row, lp, summary["by_lp"][lp])
        ws.cell(row, 1).hyperlink = f"#'{lp}'!A1"
    totals_row(ws, 15, "TOTAL", summary["totals"], PatternFill("solid", fgColor="DDEBD4"))
    for cell in ws[15][:8]:
        cell.font = Font(name="Calibri", size=11, bold=True)
    ws.merge_cells("A17:I17")
    _set_excel_cell(ws["A17"], "Reconciliation: FG + WIP + Blank + Other = Total. Every detail row appears once.")
    ws.merge_cells("A18:I18")
    _set_excel_cell(ws["A18"], "Current columns are the published stock state; source columns retain the original event-row values.")
    ws.merge_cells("A19:I19")
    _set_excel_cell(ws["A19"], "Outside requested loading points: " + ", ".join(f"{key}: {value}" for key, value in sorted(snapshot.excluded.items())))
    header(ws, 21, ["Bin", "Rows", "Bins", "FG (T)", "WIP (T)", "Blank (T)", "Other (T)", "Total (T)", "Loading Point"])
    bin_positions = {}
    for row, code in enumerate(sorted(summary["by_bin"], key=lambda b: (LOADING_POINTS.index(summary["by_bin"][b]["loading_point"]), _bin_sort_key(b))), 22):
        rec = summary["by_bin"][code]
        fill = PatternFill("solid", fgColor=colours[code])
        totals_row(ws, row, code, rec, fill)
        _set_excel_cell(ws.cell(row, 9), rec["loading_point"]).fill = fill
        bin_positions[code] = row
    ws.freeze_panes = "B8"
    for col in range(1, 10):
        ws.column_dimensions[get_column_letter(col)].width = 22 if col == 1 else 16
    for row in (4, 5, 17, 18, 19):
        ws.cell(row, 1).alignment = Alignment(wrap_text=True, vertical="center")
        ws.row_dimensions[row].height = 30

    for lp in LOADING_POINTS:
        sheet = wb.create_sheet(lp)
        sheet.sheet_properties.tabColor = "446183"
        banner(sheet, f"JINDAL STEEL — LOADING POINT {lp[2:]} STOCK", len(columns))
        rec = summary["by_lp"][lp]
        for row, value in ((4, f"Rows: {rec['row_count']:,} | Bins: {rec['bin_count']} | FG: {rec['fg_t']:,.3f} T | WIP: {rec['wip_t']:,.3f} T"),
                           (5, f"Blank: {rec['blank_t']:,.3f} T | Other: {rec['other_t']:,.3f} T | Total: {rec['total_t']:,.3f} T"),
                           (6, "One colour per bin. Original source columns are preserved after the current-stock columns."),
                           (7, "No current stock for this loading point." if not by_lp[lp] else "NORMAL FG/WIP follows Dashboard categories; other stock is shown separately in Summary.")):
            sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=min(len(columns), 12))
            _set_excel_cell(sheet.cell(row, 1), value)
        header(sheet, 8, [heading for _kind, _key, heading in columns])
        previous_bin = None
        for row, item in enumerate(by_lp[lp], 9):
            code = str(item["bin_code"])
            fill = PatternFill("solid", fgColor=colours[code])
            first = code != previous_bin
            if first:
                ws.cell(bin_positions[code], 1).hyperlink = f"#'{lp}'!A{row}"
            row_values = _row_export_values(item, columns)
            line_count = 1
            for col, value in enumerate(row_values, 1):
                cell = _set_excel_cell(sheet.cell(row, col), value)
                cell.fill, cell.font = fill, regular
                cell.alignment = right_align if isinstance(value, (int, float)) and not isinstance(value, bool) else left_align
                if first:
                    cell.border = border
                if isinstance(value, float):
                    cell.number_format = "#,##0.000"
                elif isinstance(value, int) and not isinstance(value, bool):
                    cell.number_format = "#,##0"
                if isinstance(value, str):
                    key = columns[col - 1][1].lower()
                    width = 32 if any(token in key for token in ("customer", "name", "remark", "identity", "key")) else 19
                    wrapped_lines = sum(max(1, len(textwrap.wrap(part, width=max(8, width - 3))))
                                        for part in value.split("\n"))
                    line_count = max(line_count, wrapped_lines)
            sheet.row_dimensions[row].height = min(409, max(18, line_count * 13.5 + 3))
            previous_bin = code
        for col, (_kind, key, _heading) in enumerate(columns, 1):
            sheet.column_dimensions[get_column_letter(col)].width = (32 if any(token in key.lower() for token in ("customer", "name", "remark", "identity", "key")) else 19)
        sheet.freeze_panes = "D9"
        sheet.auto_filter.ref = f"A8:{get_column_letter(len(columns))}{max(8, len(by_lp[lp]) + 8)}"
        sheet.print_title_rows = "1:8"
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.paperSize = sheet.PAPERSIZE_A3
        sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    wb.close()
    checked = load_workbook(path, read_only=True, data_only=False)
    verified_rows = 0
    try:
        if checked.sheetnames != ["Summary", *LOADING_POINTS]:
            raise ReportError("The saved workbook is missing a loading-point sheet.")
        for lp in LOADING_POINTS:
            sheet = checked[lp]
            if sheet.max_row != max(8, len(by_lp[lp]) + 8) or sheet.max_column != len(columns):
                raise ReportError(f"Excel row/column count did not reconcile for {lp}.")
            if [cell.value for cell in next(sheet.iter_rows(min_row=8, max_row=8))] != [c[2] for c in columns]:
                raise ReportError(f"Excel column headers changed for {lp}.")
            saved_rows = sheet.iter_rows(min_row=9, max_row=len(by_lp[lp]) + 8)
            for item, cells in zip(by_lp[lp], saved_rows):
                expected = _row_export_values(item, columns)
                for actual, wanted in zip(cells, expected):
                    if (actual.value if actual.value is not None else "") != (wanted if wanted is not None else ""):
                        raise ReportError(f"Excel value verification failed for {lp}, cell {actual.coordinate}.")
                    if actual.data_type == "f" or actual.fill.fgColor.rgb != "00" + colours[str(item["bin_code"])]:
                        raise ReportError(f"Excel literal-text/bin-colour verification failed at {lp}!{actual.coordinate}.")
                verified_rows += 1
        if verified_rows != len(snapshot.items):
            raise ReportError("Excel exported row count does not match the current-stock snapshot.")
    finally:
        checked.close()
    return {"rows": verified_rows, "columns_per_loading_point": len(columns),
            "source_columns": len(snapshot.source_columns), "bins": len(colours),
            "sheets": ["Summary", *LOADING_POINTS], "file_bytes": path.stat().st_size,
            "summary": summary, "verified": True}



class StockSubmissionStore:
    """Private report ledger; inventory and the PDF report ledger are untouched."""
    def __init__(self, path: Path):
        self.path = Path(path)

    @contextmanager
    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(self.path), timeout=15)
        try:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA busy_timeout=15000")
            with con:
                yield con
        finally:
            con.close()

    def ensure_schema(self) -> None:
        with self._connect() as con:
            con.execute("""CREATE TABLE IF NOT EXISTS loading_point_stock_submissions (
                job_key TEXT PRIMARY KEY, report_date TEXT NOT NULL, shift TEXT NOT NULL,
                status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                source_version TEXT, source_fetched_at TEXT, xlsx_path TEXT,
                row_count INTEGER, gateway_message_id TEXT, gateway_status TEXT,
                state_detail TEXT, gateway_response TEXT, last_error TEXT
            )""")

    def claim(self, job_key: str, report_date: str, shift: str) -> bool:
        self.ensure_schema()
        stamp = _now_ist().isoformat()
        # The unique insert is atomic across processes. An existing in-flight
        # claim is left untouched; a second process cannot resend that shift.
        with self._connect() as con:
            cursor = con.execute("""INSERT OR IGNORE INTO loading_point_stock_submissions
                (job_key,report_date,shift,status,created_at,updated_at)
                VALUES (?,?,?,'PENDING',?,?)""", (job_key, report_date, shift, stamp, stamp))
            return cursor.rowcount == 1

    def update(self, job_key: str, status: str, **fields: Any) -> None:
        allowed = {"source_version", "source_fetched_at", "xlsx_path", "row_count",
                   "gateway_message_id", "gateway_status", "state_detail",
                   "gateway_response", "last_error"}
        if set(fields) - allowed:
            raise ValueError("Unknown report ledger field")
        assignments = ["status=?", "updated_at=?"] + [key + "=?" for key in fields]
        with self._connect() as con:
            con.execute("UPDATE loading_point_stock_submissions SET " +
                        ",".join(assignments) + " WHERE job_key=?",
                        [status, _now_ist().isoformat(), *fields.values(), job_key])

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        self.ensure_schema()
        with self._connect() as con:
            rows = con.execute("SELECT * FROM loading_point_stock_submissions "
                               "ORDER BY created_at DESC LIMIT ?", (max(1, min(200, limit)),)).fetchall()
        return [dict(row) for row in rows]


def generate_excel_only(engine: Any, config: StockReportConfig, *, shift: str = "TEST",
                        output_path: Path | None = None) -> tuple[Path, StockSnapshot, dict[str, Any]]:
    snapshot = wait_for_stock_snapshot(engine, config)
    path = output_path or config.report_dir / (
        "Loading_Point_Stock_" + snapshot.captured_at.strftime("%Y%m%d_%H%M%S") +
        "_" + uuid.uuid4().hex[:8] + "_IST.xlsx")
    validation = write_workbook(snapshot, Path(path), shift)
    LOG.info("Loading Point workbook validated: rows=%s source_version=%s path=%s",
             len(snapshot.items), snapshot.meta.get("source_version"), path)
    return Path(path), snapshot, validation


def run_scheduled_shift(engine: Any, config: StockReportConfig, shift: str,
                        scheduled_for: datetime, *, job_key: str | None = None) -> dict[str, Any]:
    if not config.enabled:
        return {"ok": False, "skipped": True, "reason": "reporting_disabled"}
    shift = shift.upper()
    report_date = scheduled_for.astimezone(IST).strftime("%Y%m%d")
    job_key = job_key or f"YARD_LOADING_POINT_STOCK_{report_date}_SHIFT_{shift}"
    store = StockSubmissionStore(config.state_db_path)
    if not store.claim(job_key, report_date, shift):
        LOG.info("Loading Point report already claimed; no second submission: %s", job_key)
        return {"ok": False, "skipped": True, "job_key": job_key}
    path = config.report_dir / (job_key + ".xlsx")
    try:
        if not config.gateway.gateway_url or not config.gateway.gateway_api_key:
            raise ReportError("Use the same WHATSAPP_GATEWAY_URL and API key environment as the Dashboard PDF.")
        store.update(job_key, "GENERATING", state_detail="snapshot_read_started")
        path, snapshot, validation = generate_excel_only(engine, config, shift=shift, output_path=path)
        message = build_whatsapp_summary(snapshot, shift)
        # The Gateway supports up to 15,000 characters. Never silently truncate
        # a loading point or total from the summary.
        if len(message) > 15000:
            raise ReportError("Summary exceeds the Gateway message limit; nothing was sent.")
        store.update(job_key, "GENERATED", state_detail="excel_validated",
                     xlsx_path=str(path), row_count=len(snapshot.items),
                     source_version=str(snapshot.meta.get("source_version") or ""),
                     source_fetched_at=str(snapshot.source.get("fetched_at") or snapshot.source.get("imported_at") or ""))
    except Exception as exc:
        LOG.exception("Loading Point stock generation failed: %s", job_key)
        store.update(job_key, "FAILED", state_detail="generation_failed", last_error=str(exc)[:2000])
        return {"ok": False, "job_key": job_key, "error": str(exc)}

    store.update(job_key, "SUBMITTING", state_detail="gateway_upload_started")
    try:
        # Same existing multipart API/auth/proxy behavior as the Dashboard PDF.
        # Its sender detects .xlsx MIME. The Gateway engine sends message first,
        # then the document within this ONE idempotent job (no separate POSTs).
        result = submit_to_gateway(config.gateway, path, message, job_key)
        store.update(job_key, result.state, state_detail=result.detail,
                     gateway_message_id=result.message_id, gateway_status=result.gateway_status,
                     gateway_response=result.response_text[:4000], last_error=result.error[:2000])
    except Exception as exc:
        LOG.exception("Loading Point submission outcome uncertain: %s", job_key)
        store.update(job_key, "REVIEW_REQUIRED", state_detail="submission_uncertain", last_error=str(exc)[:2000])
        return {"ok": False, "job_key": job_key, "xlsx": str(path), "error": str(exc)}
    LOG.info("Loading Point Gateway result %s for %s; QUEUED is not delivery confirmation.", result.state, job_key)
    return {"ok": result.state == "QUEUED", "job_key": job_key, "xlsx": str(path),
            "validation": validation, "gateway": result.__dict__}


def _scheduler_worker(engine: Any, config: StockReportConfig, stop: threading.Event) -> None:
    LOG.info("Loading Point stock scheduler: 05:45, 13:45, 21:45 IST; no startup send.")
    while not stop.is_set():
        shift, scheduled_for = _next_shift_after(_now_ist())
        if stop.wait(max(0.0, (scheduled_for - _now_ist()).total_seconds())):
            return
        try:
            run_scheduled_shift(engine, config, shift, scheduled_for)
        except Exception:
            LOG.exception("Loading Point scheduler failed this shift; later shifts remain scheduled.")


_SCHEDULER_LOCK = threading.Lock()
_SCHEDULERS: dict[str, tuple[threading.Thread, threading.Event]] = {}


def start_yard_loading_point_scheduler(engine: Any, app_root: str | os.PathLike[str] | None = None) -> bool:
    config = StockReportConfig.from_environment(app_root)
    if not config.enabled:
        LOG.info("Loading Point stock WhatsApp report is disabled.")
        return False
    key = str(config.state_db_path)
    with _SCHEDULER_LOCK:
        existing = _SCHEDULERS.get(key)
        if existing and existing[0].is_alive():
            return True
        StockSubmissionStore(config.state_db_path).ensure_schema()
        stop = threading.Event()
        thread = threading.Thread(target=_scheduler_worker, args=(engine, config, stop),
                                  daemon=True, name="yard-loading-point-stock-scheduler")
        thread.start()
        _SCHEDULERS[key] = (thread, stop)
        return True


def stop_yard_loading_point_scheduler(app_root: str | os.PathLike[str] | None = None) -> bool:
    key = str(StockReportConfig.from_environment(app_root).state_db_path)
    with _SCHEDULER_LOCK:
        existing = _SCHEDULERS.get(key)
        if not existing:
            return False
        existing[1].set()
        return True


def _load_standalone_environment() -> None:
    """Read the launcher's local settings for a separately opened CMD.

    Only the standalone CLI calls this. Existing nonempty environment values
    take precedence; importing this reporter never changes the app environment.
    Values are literal data, never shell commands or Python expressions.
    """
    config_path = Path(__file__).resolve().with_name("yard_runtime.env")
    if not config_path.is_file():
        return  # Existing explicitly configured CLI usage remains supported.
    allowed_keys = {
        "DATABASE_URL", "WHATSAPP_GATEWAY_URL", "DISPATCH_WHATSAPP_GROUP_ALIAS",
        "WHATSAPP_GATEWAY_API_KEY", "YARD_HEATMAP_GATEWAY_API_KEY",
        "YARD_HEATMAP_GROUP_ALIAS", "YARD_HEATMAP_WHATSAPP_ENABLED",
    }
    settings: dict[str, str] = {}
    for number, raw_line in enumerate(config_path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or key not in allowed_keys or not value.strip():
            raise ReportError(f"Invalid setting in yard_runtime.env at line {number}; use KEY=value.")
        settings[key] = value.strip()
    for key, value in settings.items():
        if not os.environ.get(key):
            os.environ[key] = value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Loading Point stock summary and complete Excel report")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--excel-only", action="store_true", help="Generate Excel locally; never send WhatsApp.")
    mode.add_argument("--send-test", action="store_true", help="Send one real summary and Excel to the configured group.")
    mode.add_argument("--history", action="store_true", help="Show the independent report submission ledger.")
    parser.add_argument("--output", help="Optional output .xlsx path for --excel-only.")
    args = parser.parse_args(argv)
    if args.output and not args.excel_only:
        parser.error("--output requires --excel-only")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    _load_standalone_environment()
    config = StockReportConfig.from_environment()
    if args.history:
        print(json.dumps(StockSubmissionStore(config.state_db_path).recent(), indent=2, default=str))
        return 0
    engine = _standalone_engine()
    try:
        if args.excel_only:
            path, snapshot, validation = generate_excel_only(
                engine, config, output_path=Path(args.output).resolve() if args.output else None)
            print(build_whatsapp_summary(snapshot, "TEST"))
            print(json.dumps({"xlsx": str(path), "validation": validation, "whatsapp_sent": False}, indent=2, default=str))
            return 0
        now = _now_ist()
        key = f"YARD_LOADING_POINT_STOCK_TEST_{now:%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:8]}"
        result = run_scheduled_shift(engine, config, "TEST", now, job_key=key)
        print(json.dumps(result, indent=2, default=str))
        return 0 if result.get("ok") else 2
    except Exception:
        LOG.exception("Loading Point report failed")
        return 2
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
