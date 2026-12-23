from __future__ import annotations

import io
import json
import logging
import os
import re
import threading
import time
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, time as dt_time, timedelta, timezone
from typing import Any, Iterable

from flask import jsonify, render_template, request
from sqlalchemy import text

from material_business_rules import detect_special_category

LOG = logging.getLogger(__name__)

IST_TZ = timezone(timedelta(hours=5, minutes=30))
ALLOWED_BIN_FAMILIES = ("EF", "AC", "DE", "CD", "CTL", "BWP")
DISPATCH_MVT_CODES = {"601", "641"}
FG_MATERIAL_STATUSES = {
    "finished status",
    "tpi completed",
    "levelling completed",
    "offer to pfp/ssd",
    "quenching done",
}

# These are dashboard-only presentation thresholds. They are environment
# configurable so the yard can change them without editing code.
FG_WATCH_DAYS = max(1.0, float(os.getenv("DASHBOARD_FG_WATCH_DAYS", "8") or 8))
FG_AGING_DAYS = max(FG_WATCH_DAYS, float(os.getenv("DASHBOARD_FG_AGING_DAYS", "16") or 16))
FG_CRITICAL_DAYS = max(FG_AGING_DAYS, float(os.getenv("DASHBOARD_FG_CRITICAL_DAYS", "21") or 21))
WIP_WATCH_DAYS = max(1.0, float(os.getenv("DASHBOARD_WIP_WATCH_DAYS", "4") or 4))
WIP_AGING_DAYS = max(WIP_WATCH_DAYS, float(os.getenv("DASHBOARD_WIP_AGING_DAYS", "8") or 8))
WIP_CRITICAL_DAYS = max(WIP_AGING_DAYS, float(os.getenv("DASHBOARD_WIP_CRITICAL_DAYS", "31") or 31))
DASHBOARD_REBUILD_SECONDS = max(60, int(os.getenv("DASHBOARD_V2_REBUILD_SECONDS", "600") or 600))
DASHBOARD_POLL_SECONDS = max(3, int(os.getenv("DASHBOARD_V2_POLL_SECONDS", "5") or 5))

# Dashboard dispatch movement authority requested by Yard Operations.
# Each calendar date is a worksheet named DD.MM.YYYY and cell S2 is the
# worksheet's BILL total. Rows whose Column S contains BILL are used only for
# the clickable dispatch drill-down / billed-vehicle count.
VEHICLE_BILL_XLSX_URL = os.getenv(
    "DASHBOARD_VEHICLE_BILL_XLSX_URL",
    "https://docs.google.com/spreadsheets/d/e/2PACX-1vTwo16dIWqw6Z944q3tw8RxiZdQqwyDM5HQk-9x1efdScwn2w3GoOahE3ZHztG9JRp7r3S2Qleag6ED/pub?output=xlsx",
)
VEHICLE_BILL_CACHE_SECONDS = max(30, int(os.getenv("DASHBOARD_VEHICLE_BILL_CACHE_SECONDS", "60") or 60))
VEHICLE_BILL_FETCH_TIMEOUT_SECONDS = max(5, int(os.getenv("DASHBOARD_VEHICLE_BILL_FETCH_TIMEOUT_SECONDS", "30") or 30))

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False
_BUILD_LOCK = threading.Lock()
_BG_LOCK = threading.Lock()
_BG_STARTED = False
_LAST_BUILD_ERROR: str | None = None
_VEHICLE_BILL_LOCK = threading.Lock()
_VEHICLE_BILL_REFRESH_LOCK = threading.Lock()
_VEHICLE_BILL_CACHE: dict[str, Any] = {
    "daily": {},
    "rows_by_day": {},
    "last_success_at": "",
    "last_error": "",
    "last_good_monotonic": 0.0,
    "workbook_bytes": 0,
}


def register_dashboard_routes(
    app,
    engine,
    *,
    _exec=None,
    _fetchall_dicts=None,
    _fetchone_scalar=None,
    **_ignored,
):
    """Register the database-first operational dashboard.

    Design rules:
    - Stock/inventory truth continues to come from the PostgreSQL copy of
      ``google_sheet_snapshot``.
    - Added-to-yard and WIP->FG movement continue to use the prepared database
      movement history.
    - Dashboard Dispatched movement comes only from the published vehicle-status
      workbook BILL column (Column S), cached independently from stock data.
    - Vehicle Sequencing on the Dashboard consumes the already-registered live
      ``/api/vehicle_sequencing`` service; this module does not duplicate that engine.
    - Current inventory and movement history remain separate.
    """

    def _default_exec(con, sql, params=None):
        return con.execute(text(sql), params or {})

    def _default_fetchall_dicts(con, sql, params=None):
        return _default_exec(con, sql, params).mappings().all()

    def _default_fetchone_scalar(con, sql, params=None):
        return _default_exec(con, sql, params).scalar_one()

    exec_sql = _exec or _default_exec
    fetchall = _fetchall_dicts or _default_fetchall_dicts
    fetchone_scalar = _fetchone_scalar or _default_fetchone_scalar

    def _has_rule(rule: str, methods: set[str] | None = None) -> bool:
        wanted = {m.upper() for m in (methods or set())}
        for r in app.url_map.iter_rules():
            if r.rule != rule:
                continue
            if not wanted or wanted.issubset({m.upper() for m in (r.methods or set())}):
                return True
        return False

    def _safe_add_get(rule: str, endpoint_base: str):
        def deco(fn):
            if _has_rule(rule, {"GET"}):
                return fn
            endpoint = endpoint_base
            n = 2
            while endpoint in (app.view_functions or {}):
                endpoint = f"{endpoint_base}_{n}"
                n += 1
            app.add_url_rule(rule, endpoint=endpoint, view_func=fn, methods=["GET"])
            return fn
        return deco

    # ------------------------------------------------------------------
    # Normalisation helpers
    # ------------------------------------------------------------------
    def _clean(value: Any) -> str:
        if value is None:
            return ""
        return " ".join(str(value).replace("\u00a0", " ").strip().split())

    def _header_key(value: Any) -> str:
        return re.sub(r"[^a-z0-9]+", "", _clean(value).lower())

    def _row_lookup(row: dict[str, Any]) -> dict[str, Any]:
        return {_header_key(k): v for k, v in row.items()}

    def _rget(lookup: dict[str, Any], *candidates: str) -> str:
        for candidate in candidates:
            value = lookup.get(_header_key(candidate))
            if value not in (None, ""):
                return _clean(value)
        return ""

    def _to_float(value: Any) -> float:
        if value in (None, ""):
            return 0.0
        s = _clean(value).replace(",", "")
        m = re.search(r"-?\d+(?:\.\d+)?", s)
        if not m:
            return 0.0
        try:
            return float(m.group(0))
        except Exception:
            return 0.0

    def _to_int(value: Any) -> int:
        try:
            return int(round(_to_float(value)))
        except Exception:
            return 0

    def _vehicle_bill_cache_result(*, cached: bool, fetch_ok: bool, include_rows: bool = True) -> dict[str, Any]:
        daily = {k: dict(v) for k, v in (_VEHICLE_BILL_CACHE.get("daily") or {}).items()}
        rows_by_day = {
            k: [dict(row) for row in rows]
            for k, rows in (_VEHICLE_BILL_CACHE.get("rows_by_day") or {}).items()
        } if include_rows else {}
        last_success_at = _clean(_VEHICLE_BILL_CACHE.get("last_success_at"))
        last_error = _clean(_VEHICLE_BILL_CACHE.get("last_error"))
        age = None
        if last_success_at:
            age = max(0.0, time.monotonic() - float(_VEHICLE_BILL_CACHE.get("last_good_monotonic") or 0.0))
        if not daily:
            state = "ERROR"
        elif not fetch_ok:
            state = "USING_LAST_VALID_SNAPSHOT"
        elif age is not None and age > VEHICLE_BILL_CACHE_SECONDS * 3:
            state = "STALE_DATA"
        else:
            state = "LIVE"
        return {
            "daily": daily,
            "rows_by_day": rows_by_day,
            "available": bool(daily),
            "state": state,
            "cached": bool(cached),
            "fetch_ok": bool(fetch_ok),
            "last_success_at": last_success_at,
            "last_error": last_error,
            "cache_age_seconds": round(age, 1) if age is not None else None,
            "workbook_bytes": int(_VEHICLE_BILL_CACHE.get("workbook_bytes") or 0),
            "source_url": VEHICLE_BILL_XLSX_URL,
            "column": "S",
            "header": "BILL",
        }

    def _vehicle_bill_snapshot(force: bool = False, *, include_rows: bool = True) -> dict[str, Any]:
        """Download/cache the published vehicle-status workbook and read BILL.

        For every worksheet named DD.MM.YYYY whose S1 header is exactly BILL:
        - S2 is the authoritative dispatched tonnage for that date.
        - S3:S... rows containing BILL identify billed vehicles for count/drill-down.

        No MVT 601/641 fallback is used here. If a refresh fails after a previous
        successful fetch, the last successful BILL workbook remains available and is
        explicitly marked as cached/stale in the response metadata.
        """
        def _fresh_result():
            # Protect only publication/copying, never network I/O or XLSX parsing.
            with _VEHICLE_BILL_LOCK:
                age = time.monotonic() - float(_VEHICLE_BILL_CACHE.get("last_good_monotonic") or 0.0)
                if not force and _VEHICLE_BILL_CACHE.get("daily") and age < VEHICLE_BILL_CACHE_SECONDS:
                    return _vehicle_bill_cache_result(cached=True, fetch_ok=True, include_rows=include_rows)
            return None

        fresh = _fresh_result()
        if fresh is not None:
            return fresh
        with _VEHICLE_BILL_REFRESH_LOCK:
            fresh = _fresh_result()
            if fresh is not None:
                return fresh

            try:
                from openpyxl import load_workbook

                req = urllib.request.Request(
                    VEHICLE_BILL_XLSX_URL,
                    headers={
                        "User-Agent": "Mozilla/5.0 YardManagementDashboard/2.0",
                        "Cache-Control": "no-cache",
                        "Accept": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,*/*",
                    },
                )
                with urllib.request.urlopen(req, timeout=VEHICLE_BILL_FETCH_TIMEOUT_SECONDS) as response:  # nosec - published workbook
                    content = response.read()
                if not content:
                    raise ValueError("Vehicle BILL workbook download returned no data")

                workbook = load_workbook(io.BytesIO(content), data_only=True, read_only=True)
                daily: dict[str, dict[str, Any]] = {}
                rows_by_day: dict[str, list[dict[str, Any]]] = {}
                try:
                    for sheet_name in workbook.sheetnames:
                        try:
                            sheet_date = datetime.strptime(_clean(sheet_name), "%d.%m.%Y").date()
                        except Exception:
                            continue

                        ws = workbook[sheet_name]
                        # A read-only worksheet reparses its XML for each cell
                        # access. Read header, total and detail rows in one pass.
                        values_iter = ws.iter_rows(min_row=1, min_col=1, max_col=19, values_only=True)
                        header = next(values_iter, ())
                        if _clean(header[18] if len(header) > 18 else None).upper() != "BILL":
                            # Old/other-format sheets are deliberately ignored because
                            # Column S is not the requested BILL authority there.
                            continue

                        day_key = sheet_date.isoformat()
                        totals = next(values_iter, ())
                        bill_total = round(max(0.0, _to_float(totals[18] if len(totals) > 18 else None)), 3)
                        billed_rows: list[dict[str, Any]] = []
                        for values in values_iter:
                            vals = list(values)
                            bill_value = _clean(vals[18] if len(vals) > 18 else "")
                            if "BILL" not in bill_value.upper():
                                continue
                            billed_rows.append({
                                "day": day_key,
                                "sheet": sheet_name,
                                "serial_no": _clean(vals[0] if len(vals) > 0 else ""),
                                "date": _clean(vals[1] if len(vals) > 1 else "") or sheet_name,
                                "gate_entry_no": _clean(vals[2] if len(vals) > 2 else ""),
                                "vehicle_no": _clean(vals[3] if len(vals) > 3 else ""),
                                "party": _clean(vals[6] if len(vals) > 6 else ""),
                                "city": _clean(vals[7] if len(vals) > 7 else ""),
                                "pt_ct": _clean(vals[8] if len(vals) > 8 else ""),
                                "obd_qty": round(max(0.0, _to_float(vals[9] if len(vals) > 9 else 0)), 3),
                                "load_qty": round(max(0.0, _to_float(vals[10] if len(vals) > 10 else 0)), 3),
                                "bill_status": bill_value,
                            })

                        daily[day_key] = {
                            "day": day_key,
                            "sheet": sheet_name,
                            "dispatched_weight": bill_total,
                            "dispatched_count": len(billed_rows),
                        }
                        rows_by_day[day_key] = billed_rows
                finally:
                    try:
                        workbook.close()
                    except Exception:
                        pass

                if not daily:
                    raise ValueError("No DD.MM.YYYY worksheet with Column S header BILL was found")

                with _VEHICLE_BILL_LOCK:
                    _VEHICLE_BILL_CACHE.update(
                        daily=daily,
                        rows_by_day=rows_by_day,
                        last_success_at=datetime.now(IST_TZ).replace(microsecond=0).isoformat(),
                        last_error="",
                        last_good_monotonic=time.monotonic(),
                        workbook_bytes=len(content),
                    )
                    return _vehicle_bill_cache_result(cached=False, fetch_ok=True, include_rows=include_rows)
            except Exception as exc:
                LOG.warning("Dashboard vehicle BILL workbook refresh failed: %s", exc)
                with _VEHICLE_BILL_LOCK:
                    _VEHICLE_BILL_CACHE["last_error"] = str(exc)
                    return _vehicle_bill_cache_result(cached=bool(_VEHICLE_BILL_CACHE.get("daily")), fetch_ok=False, include_rows=include_rows)

    def _norm_so_item(value: Any) -> str:
        raw = _clean(value).upper()
        if not raw:
            return ""
        raw = re.sub(r"\.0+$", "", raw)
        if "|" in raw:
            raw = raw.rsplit("|", 1)[-1]
        groups = re.findall(r"\d+", raw)
        if groups:
            try:
                return str(int(groups[-1]))
            except Exception:
                return groups[-1].lstrip("0") or "0"
        return "".join(ch for ch in raw if ch.isalnum())

    def _norm_bin(value: Any) -> str:
        return re.sub(r"\s+", "", _clean(value).upper())

    def _bin_family(value: Any) -> str:
        b = _norm_bin(value)
        if not b:
            return ""
        if b.startswith("BWP"):
            return "BWP"
        if b.startswith("CTL"):
            return "CTL"
        for prefix in ("EF", "AC", "DE", "CD"):
            if b.startswith(prefix):
                return prefix
        return ""

    def _movement_code(value: Any) -> str:
        digits = re.sub(r"[^0-9]", "", _clean(value))
        return digits

    def _classify_status(value: Any) -> str:
        s = _clean(value)
        if not s:
            return "BLANK"
        return "FG" if s.lower() in FG_MATERIAL_STATUSES else "WIP"

    def _item_type(pk_mat_batch: str, material_number: str, pdtype: str) -> str:
        pk = _clean(pk_mat_batch).upper()
        mat = _clean(material_number).upper()
        pdt = _clean(pdtype).upper()
        if pk.startswith("PL") or pdt in {"PLATE", "CTL PLATE", "CTL-PLATE", "CTLPLATE"} or mat.startswith("P_"):
            return "Plate"
        if pk.startswith("CO") or "COIL" in pdt or mat.startswith("C_") or mat.startswith("CO"):
            return "Coil"
        if mat.startswith("PL"):
            return "Plate"
        return "Unknown"

    def _parse_source_dt(value: Any) -> datetime | None:
        raw = _clean(value)
        if not raw:
            return None

        try:
            serial = float(raw)
            if 20000 <= serial <= 80000:
                base = datetime(1899, 12, 30, tzinfo=IST_TZ)
                return base + timedelta(days=serial)
        except Exception:
            pass

        try:
            iso = raw.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=IST_TZ)
            return dt.astimezone(IST_TZ)
        except Exception:
            pass

        for fmt in (
            "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
            "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%d-%m-%Y",
            "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y",
            "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y",
            "%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%d-%b-%Y",
            "%d %b %Y %H:%M:%S", "%d %b %Y %H:%M", "%d %b %Y",
        ):
            try:
                return datetime.strptime(raw, fmt).replace(tzinfo=IST_TZ)
            except Exception:
                continue
        return None

    def _iso(dt: datetime | None) -> str:
        return dt.astimezone(IST_TZ).replace(microsecond=0).isoformat() if dt else ""

    def _material_key(parsed: dict[str, Any], row_no: int) -> str:
        batch = _clean(parsed.get("batch")).upper()
        pk = _clean(parsed.get("pk_mat_batch")).upper()
        material = _clean(parsed.get("material_number")).upper()
        so_no = _clean(parsed.get("so_no")).upper()
        so_item = _norm_so_item(parsed.get("so_item"))
        anchor = batch or pk or material
        if not anchor:
            return f"ROW:{row_no}"
        # Batch is not globally unique; SO/SO item/material are deliberately
        # part of the identity so one commercial row cannot overwrite another.
        return "|".join((anchor, so_no, so_item, material or pk))

    def _quick_identity(item: dict[str, Any]) -> str:
        return "|".join((
            _clean(item.get("batch") or item.get("pk_mat_batch")).upper(),
            _clean(item.get("so_no")).upper(),
            _norm_so_item(item.get("so_item")),
            _norm_bin(item.get("bin_code")),
            f"{max(0.0, float(item.get('qty') or 0.0)):.3f}",
        )).upper()

    def _normal_primary(item: dict[str, Any]) -> bool:
        return bool(
            item.get("allowed_primary_bin")
            and not item.get("special_category")
            and not item.get("is_ayrd")
            and item.get("item_type") in {"Plate", "Coil"}
        )

    def _parse_snapshot_row(row_no: int, raw: dict[str, Any]) -> dict[str, Any]:
        lu = _row_lookup(raw)
        batch = _rget(lu, "Batch", "Batch ID", "BatchID", "Batch No")
        pk = _rget(lu, "PK_Mat_batch", "PK Mat Batch", "PK_MAT_BATCH", "Material Batch")
        material = _rget(lu, "Material Number", "Material_Number", "Material No", "Material")
        pdtype = _rget(lu, "BATCH-V_PDTYPE", "V_PDTYPE", "Product Type", "Object")
        bin_code = _norm_bin(_rget(lu, "Batch Storage Bin", "Batch_Storage_Bin", "BinNo", "Storage Bin", "Current Bin", "Bin"))
        family = _bin_family(bin_code)
        slocation = _rget(lu, "SLocation", "S Location", "Storage Location", "SLOCATION")
        material_status = _rget(lu, "Material_Status", "Material Status", "MATERIAL_STATUS")
        special = detect_special_category(pk, material)
        event_raw = _rget(lu, "TimeOfEntry", "Time Of Entry", "Entry Time", "Timestamp")
        event_dt = _parse_source_dt(event_raw)
        qty = _to_float(_rget(lu, "Qty", "Qty(Wt)", "Qty Wt", "Quantity", "Weight", "V_WEIGHT"))
        so_no = _rget(lu, "SO No", "SO_No", "SO Number", "Sales Order No", "Sales Order Number")
        so_item = _rget(lu, "SO_ITEM", "SO Item", "SO Item No", "Sales Order Item")
        customer = _rget(lu, "CustomerName", "Sold to party Name", "Sold-to Party", "Sold to Party", "Customer")
        city = _rget(lu, "CustomerCity", "Sold to party City", "Ship to party City", "Shipping Destination", "Customer City", "City")
        fi_status = _rget(lu, "FI_Rel_text", "FI Rel Text", "FI Release", "FI_Rel")
        sbu_status = _rget(lu, "SBU_RelStatus", "SBU_Rel_text", "SBU Status")
        dispatch_mode = _rget(lu, "DispMode", "Disp Mode", "Dispatch Mode", "Transport Mode")
        grade = _rget(lu, "BATCH-P_EXT_GRADE", "V_INT_GRADE", "BATCH-V_INT_GRADE", "Grade")
        length = _to_float(_rget(lu, "BATCH-V_LENGTH", "V_LENGTH", "Length"))
        width = _to_float(_rget(lu, "BATCH-V_WIDTH", "V_WIDTH", "Width"))
        thickness = _to_float(_rget(lu, "BATCH-V_THICKNESS", "V_THICKNESS", "Thickness"))
        pieces = _to_int(_rget(lu, "BATCH-V_PIECES", "V_PIECES", "Pieces")) or 1
        mvt = _movement_code(_rget(lu, "MVT", "Movement Type", "Movement_Type", "MVType"))

        item = {
            "row_no": row_no,
            "batch": batch or pk or material,
            "pk_mat_batch": pk,
            "material_number": material,
            "item_type": _item_type(pk, material, pdtype),
            "qty": round(max(0.0, qty), 3),
            "pieces": pieces,
            "bin_code": bin_code,
            "bin_family": family,
            "slocation": _clean(slocation).upper(),
            "material_status": material_status,
            "category": _classify_status(material_status),
            "special_category": special,
            "is_ayrd": _clean(slocation).upper() == "AYRD",
            "allowed_primary_bin": family in ALLOWED_BIN_FAMILIES,
            "mvt": mvt,
            "event_raw": event_raw,
            "event_dt": event_dt,
            "so_no": so_no,
            "so_item": _norm_so_item(so_item),
            "customer": customer,
            "customer_city": city,
            "fi_status": fi_status,
            "sbu_status": sbu_status,
            "dispatch_mode": dispatch_mode,
            "grade": grade,
            "length": length,
            "width": width,
            "thickness": thickness,
        }
        item["material_key"] = _material_key(item, row_no)
        return item

    def _merge_event(previous: dict[str, Any] | None, event: dict[str, Any]) -> dict[str, Any]:
        """Carry only physical/commercial fields that are commonly omitted on update rows.

        Material_Status is intentionally NOT inherited because blank is a real business
        category in the Yard rules.
        """
        out = dict(event)
        if not previous:
            return out
        for key in (
            "batch", "pk_mat_batch", "material_number", "item_type", "bin_code", "bin_family",
            "slocation", "so_no", "so_item", "customer", "customer_city", "fi_status",
            "sbu_status", "dispatch_mode", "grade", "length", "width", "thickness", "pieces",
        ):
            if out.get(key) in (None, "", 0, 0.0) and previous.get(key) not in (None, ""):
                out[key] = previous.get(key)
        if float(out.get("qty") or 0.0) <= 0 and float(previous.get("qty") or 0.0) > 0:
            out["qty"] = previous.get("qty")
        out["bin_family"] = _bin_family(out.get("bin_code"))
        out["allowed_primary_bin"] = out["bin_family"] in ALLOWED_BIN_FAMILIES
        out["is_ayrd"] = _clean(out.get("slocation")).upper() == "AYRD"
        out["special_category"] = detect_special_category(out.get("pk_mat_batch"), out.get("material_number"))
        out["category"] = _classify_status(out.get("material_status"))
        return out

    # ------------------------------------------------------------------
    # Database schema
    # ------------------------------------------------------------------
    def _ensure_schema() -> None:
        global _SCHEMA_READY
        if _SCHEMA_READY:
            return
        with _SCHEMA_LOCK:
            if _SCHEMA_READY:
                return
            with engine.begin() as con:
                exec_sql(con, """
                    CREATE TABLE IF NOT EXISTS dashboard_v2_meta (
                        id INTEGER PRIMARY KEY,
                        source_version BIGINT,
                        source_rows INTEGER,
                        source_imported_at TEXT,
                        built_at TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        build_error TEXT
                    )
                """)
                exec_sql(con, """
                    CREATE TABLE IF NOT EXISTS dashboard_v2_items (
                        material_key TEXT PRIMARY KEY,
                        batch TEXT,
                        pk_mat_batch TEXT,
                        material_number TEXT,
                        item_type TEXT,
                        qty REAL NOT NULL DEFAULT 0,
                        pieces INTEGER NOT NULL DEFAULT 1,
                        bin_code TEXT,
                        bin_family TEXT,
                        slocation TEXT,
                        material_status TEXT,
                        category TEXT,
                        special_category TEXT,
                        is_ayrd INTEGER NOT NULL DEFAULT 0,
                        allowed_primary_bin INTEGER NOT NULL DEFAULT 0,
                        customer TEXT,
                        customer_city TEXT,
                        so_no TEXT,
                        so_item TEXT,
                        fi_status TEXT,
                        sbu_status TEXT,
                        dispatch_mode TEXT,
                        grade TEXT,
                        length REAL,
                        width REAL,
                        thickness REAL,
                        source_entry_at TEXT,
                        status_started_at TEXT,
                        source_row_no INTEGER,
                        age_days REAL,
                        reserved INTEGER NOT NULL DEFAULT 0,
                        quick_identity TEXT
                    )
                """)
                exec_sql(con, """
                    CREATE TABLE IF NOT EXISTS dashboard_v2_daily_flow (
                        day TEXT PRIMARY KEY,
                        added_weight REAL NOT NULL DEFAULT 0,
                        added_count INTEGER NOT NULL DEFAULT 0,
                        fg_conversion_weight REAL NOT NULL DEFAULT 0,
                        fg_conversion_count INTEGER NOT NULL DEFAULT 0,
                        dispatched_weight REAL NOT NULL DEFAULT 0,
                        dispatched_count INTEGER NOT NULL DEFAULT 0,
                        rail_dispatch_weight REAL NOT NULL DEFAULT 0,
                        truck_dispatch_weight REAL NOT NULL DEFAULT 0,
                        unknown_dispatch_weight REAL NOT NULL DEFAULT 0
                    )
                """)
                exec_sql(con, """
                    CREATE TABLE IF NOT EXISTS dashboard_v2_events (
                        event_id TEXT PRIMARY KEY,
                        event_day TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        event_at TEXT NOT NULL,
                        material_key TEXT,
                        batch TEXT,
                        so_no TEXT,
                        so_item TEXT,
                        qty REAL NOT NULL DEFAULT 0,
                        bin_code TEXT,
                        customer TEXT,
                        material_status TEXT,
                        from_category TEXT,
                        to_category TEXT,
                        mvt TEXT,
                        dispatch_mode TEXT
                    )
                """)
                for stmt in (
                    "CREATE INDEX IF NOT EXISTS idx_dash_v2_items_category ON dashboard_v2_items(category)",
                    "CREATE INDEX IF NOT EXISTS idx_dash_v2_items_bin ON dashboard_v2_items(bin_family, bin_code)",
                    "CREATE INDEX IF NOT EXISTS idx_dash_v2_items_customer ON dashboard_v2_items(customer)",
                    "CREATE INDEX IF NOT EXISTS idx_dash_v2_items_special ON dashboard_v2_items(special_category)",
                    "CREATE INDEX IF NOT EXISTS idx_dash_v2_items_age ON dashboard_v2_items(category, age_days)",
                    "CREATE INDEX IF NOT EXISTS idx_dash_v2_items_reserved ON dashboard_v2_items(reserved)",
                    "CREATE INDEX IF NOT EXISTS idx_dash_v2_events_day_type ON dashboard_v2_events(event_day,event_type)",
                ):
                    exec_sql(con, stmt)
            _SCHEMA_READY = True

    def _table_exists(con, schema: str, table: str) -> bool:
        row = exec_sql(
            con,
            """
            SELECT 1 FROM information_schema.tables
            WHERE table_schema=:schema AND table_name=:table
            LIMIT 1
            """,
            {"schema": schema, "table": table},
        ).fetchone()
        return row is not None

    def _source_state(con) -> dict[str, Any]:
        if not _table_exists(con, "public", "google_sheet_sync_state"):
            return {"source_version": 0, "row_count": 0, "imported_at": "", "fetched_at": "", "last_error": "snapshot table unavailable"}
        row = exec_sql(
            con,
            """
            SELECT source_version, row_count, imported_at, fetched_at, last_error
            FROM google_sheet_sync_state WHERE id=1
            """,
        ).mappings().first()
        if not row:
            return {"source_version": 0, "row_count": 0, "imported_at": "", "fetched_at": "", "last_error": "snapshot state unavailable"}
        return {
            "source_version": int(row.get("source_version") or 0),
            "row_count": int(row.get("row_count") or 0),
            "imported_at": _clean(row.get("imported_at")),
            "fetched_at": _clean(row.get("fetched_at")),
            "last_error": _clean(row.get("last_error")),
        }

    def _read_meta(con) -> dict[str, Any] | None:
        if not _table_exists(con, "public", "dashboard_v2_meta"):
            return None
        row = exec_sql(
            con,
            "SELECT source_version,source_rows,source_imported_at,built_at,payload_json,build_error FROM dashboard_v2_meta WHERE id=1",
        ).mappings().first()
        if not row:
            return None
        try:
            payload = json.loads(row.get("payload_json") or "{}")
        except Exception:
            payload = {}
        return {
            "source_version": int(row.get("source_version") or 0),
            "source_rows": int(row.get("source_rows") or 0),
            "source_imported_at": _clean(row.get("source_imported_at")),
            "built_at": _clean(row.get("built_at")),
            "build_error": _clean(row.get("build_error")),
            "payload": payload,
        }

    # ------------------------------------------------------------------
    # Dispatch reservation read (database only)
    # ------------------------------------------------------------------
    def _dispatch_reservation_snapshot(con, current_identities: set[str]) -> dict[str, Any]:
        result = {
            "available": False,
            "active_do_count": 0,
            "active_identities": set(),
            "identity_owners": defaultdict(set),
            "review_do_count": 0,
            "review_item_count": 0,
            "conflict_identity_count": 0,
        }
        try:
            if not _table_exists(con, "dispatch", "dispatch_created_orders"):
                return result

            orders = exec_sql(
                con,
                """
                SELECT do_key,snapshot_json,COALESCE(is_restored,0) AS is_restored
                FROM dispatch.dispatch_created_orders
                WHERE COALESCE(is_restored,0)=0
                """,
            ).mappings().all()
            result["available"] = True
            result["active_do_count"] = len(orders)

            states_by_do: dict[str, dict[str, str]] = defaultdict(dict)
            if _table_exists(con, "dispatch", "dispatch_created_order_batch_state"):
                states = exec_sql(
                    con,
                    """
                    SELECT do_key,material_identity,state
                    FROM dispatch.dispatch_created_order_batch_state
                    """,
                ).mappings().all()
                for row in states:
                    do_key = _clean(row.get("do_key"))
                    ident = _clean(row.get("material_identity")).upper()
                    if do_key and ident:
                        states_by_do[do_key][ident] = _clean(row.get("state")).upper() or "ACTIVE"

            review_dos: set[str] = set()
            review_items = 0
            for order in orders:
                do_key = _clean(order.get("do_key"))
                explicit = states_by_do.get(do_key, {})
                try:
                    lot = json.loads(order.get("snapshot_json") or "{}")
                except Exception:
                    lot = {}
                seen_in_snapshot: set[str] = set()
                for item in (lot or {}).get("items") or []:
                    ident = "|".join((
                        _clean(item.get("plate_id") or item.get("item_id") or item.get("Batch") or item.get("batch")).upper(),
                        _clean(item.get("SO_No") or item.get("so_no")).upper(),
                        _norm_so_item(item.get("SO_ITEM") or item.get("so_item")),
                        _norm_bin(item.get("bin") or item.get("Batch Storage Bin")),
                        f"{max(0.0, _to_float(item.get('weight') if item.get('weight') is not None else item.get('Qty'))):.3f}",
                    )).upper()
                    if not ident or ident.startswith("||||"):
                        continue
                    seen_in_snapshot.add(ident)
                    state = explicit.get(ident, "ACTIVE")
                    if state == "RELEASED":
                        continue
                    if state != "ACTIVE":
                        continue
                    result["active_identities"].add(ident)
                    result["identity_owners"][ident].add(do_key)
                    if ident not in current_identities:
                        review_dos.add(do_key)
                        review_items += 1

                # State rows can exist for recently created DOs even if an old snapshot
                # had an incomplete items array. Keep explicit ACTIVE state authoritative.
                for ident, state in explicit.items():
                    if state != "ACTIVE" or ident in seen_in_snapshot:
                        continue
                    result["active_identities"].add(ident)
                    result["identity_owners"][ident].add(do_key)
                    if ident not in current_identities:
                        review_dos.add(do_key)
                        review_items += 1

            result["review_do_count"] = len(review_dos)
            result["review_item_count"] = review_items
            result["conflict_identity_count"] = sum(1 for owners in result["identity_owners"].values() if len(owners) > 1)
            return result
        except Exception as exc:
            LOG.warning("Dashboard V2 dispatch reservation read failed: %s", exc)
            result["error"] = str(exc)
            return result

    def _qr_batches(con) -> set[str] | None:
        try:
            if not _table_exists(con, "public", "qr_code_batches"):
                return None
            rows = exec_sql(con, "SELECT batch FROM qr_code_batches").mappings().all()
            return {_clean(r.get("batch")).upper() for r in rows if _clean(r.get("batch"))}
        except Exception as exc:
            LOG.warning("Dashboard V2 QR read failed: %s", exc)
            return None

    # ------------------------------------------------------------------
    # Snapshot builder
    # ------------------------------------------------------------------
    def _build_snapshot_payload(con, source_state: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
        if not _table_exists(con, "public", "google_sheet_snapshot"):
            raise RuntimeError("google_sheet_snapshot table is not available")

        raw_rows = exec_sql(con, "SELECT row_no,row_json FROM google_sheet_snapshot ORDER BY row_no").mappings().all()
        if not raw_rows:
            raise RuntimeError("google_sheet_snapshot is empty; refusing to replace the last good Dashboard snapshot")

        events_by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
        parse_errors = 0
        missing_time_source_rows = 0
        invalid_weight_source_rows = 0
        for rec in raw_rows:
            try:
                raw = json.loads(rec.get("row_json") or "{}")
                if not isinstance(raw, dict):
                    parse_errors += 1
                    continue
                item = _parse_snapshot_row(int(rec.get("row_no") or 0), raw)
                if not item.get("event_dt"):
                    missing_time_source_rows += 1
                if float(item.get("qty") or 0.0) <= 0:
                    invalid_weight_source_rows += 1
                events_by_key[item["material_key"]].append(item)
            except Exception:
                parse_errors += 1

        now_ist = datetime.now(IST_TZ)
        flow_events: list[dict[str, Any]] = []
        flow: dict[str, dict[str, Any]] = defaultdict(lambda: {
            "day": "",
            "added_weight": 0.0, "added_count": 0,
            "fg_conversion_weight": 0.0, "fg_conversion_count": 0,
            "dispatched_weight": 0.0, "dispatched_count": 0,
            "rail_dispatch_weight": 0.0, "truck_dispatch_weight": 0.0, "unknown_dispatch_weight": 0.0,
        })
        current_items: list[dict[str, Any]] = []
        ambiguous_timeline_keys = 0
        impossible_dispatch_before_entry = 0
        repeated_event_rows = 0

        for material_key, events in events_by_key.items():
            if not events:
                continue
            if any(e.get("event_dt") is None for e in events):
                ambiguous_timeline_keys += 1
                ordered = sorted(events, key=lambda e: int(e.get("row_no") or 0))
            else:
                ordered = sorted(events, key=lambda e: (e["event_dt"], int(e.get("row_no") or 0)))

            # Exact duplicate rows do not represent additional physical events.
            deduped: list[dict[str, Any]] = []
            signatures: set[tuple[Any, ...]] = set()
            for e in ordered:
                sig = (
                    e.get("mvt"), _clean(e.get("event_raw")), e.get("bin_code"),
                    round(float(e.get("qty") or 0.0), 3), e.get("material_status"),
                    e.get("so_no"), e.get("so_item"), e.get("customer"),
                )
                if sig in signatures:
                    repeated_event_rows += 1
                    continue
                signatures.add(sig)
                deduped.append(e)

            state: dict[str, Any] | None = None
            yard_entry_dt: datetime | None = None
            status_started_dt: datetime | None = None
            dispatched_in_cycle = False
            earliest_101_dt: datetime | None = None

            for event in deduped:
                event_dt = event.get("event_dt")
                mvt = event.get("mvt") or ""

                if mvt == "101" and event_dt and earliest_101_dt is None:
                    earliest_101_dt = event_dt

                if mvt in DISPATCH_MVT_CODES:
                    basis = state or event
                    if event_dt and earliest_101_dt and event_dt < earliest_101_dt:
                        impossible_dispatch_before_entry += 1
                    if not dispatched_in_cycle and event_dt and _normal_primary(basis):
                        day = event_dt.astimezone(IST_TZ).date().isoformat()
                        rec = flow[day]
                        rec["day"] = day
                        w = float(event.get("qty") or basis.get("qty") or 0.0)
                        rec["dispatched_weight"] += max(0.0, w)
                        rec["dispatched_count"] += 1
                        flow_events.append({
                            "event_id": f"DISPATCH|{material_key}|{event_dt.isoformat()}|{mvt}",
                            "event_day": day, "event_type": "DISPATCH", "event_at": _iso(event_dt),
                            "material_key": material_key, "batch": basis.get("batch") or event.get("batch") or "",
                            "so_no": basis.get("so_no") or event.get("so_no") or "",
                            "so_item": basis.get("so_item") or event.get("so_item") or "",
                            "qty": round(max(0.0, w), 3), "bin_code": basis.get("bin_code") or event.get("bin_code") or "",
                            "customer": basis.get("customer") or event.get("customer") or "",
                            "material_status": basis.get("material_status") or event.get("material_status") or "",
                            "from_category": basis.get("category") or "", "to_category": "DISPATCHED",
                            "mvt": mvt, "dispatch_mode": event.get("dispatch_mode") or basis.get("dispatch_mode") or "",
                        })
                        mode = _clean(event.get("dispatch_mode") or basis.get("dispatch_mode")).upper()
                        if "RAIL" in mode or mode in {"ZRAL", "ZRLA"}:
                            rec["rail_dispatch_weight"] += max(0.0, w)
                        elif "TRUCK" in mode or "ROAD" in mode or mode in {"ZTRK", "ZTRL", "ZTLR"}:
                            rec["truck_dispatch_weight"] += max(0.0, w)
                        else:
                            rec["unknown_dispatch_weight"] += max(0.0, w)
                    dispatched_in_cycle = True
                    state = None
                    yard_entry_dt = None
                    status_started_dt = None
                    continue

                new_state = _merge_event(state, event)

                if mvt == "101" and state is None and event_dt and _normal_primary(new_state):
                    day = event_dt.astimezone(IST_TZ).date().isoformat()
                    rec = flow[day]
                    rec["day"] = day
                    rec["added_weight"] += float(new_state.get("qty") or 0.0)
                    rec["added_count"] += 1
                    flow_events.append({
                        "event_id": f"ADDED|{material_key}|{event_dt.isoformat()}|101",
                        "event_day": day, "event_type": "ADDED", "event_at": _iso(event_dt),
                        "material_key": material_key, "batch": new_state.get("batch") or "",
                        "so_no": new_state.get("so_no") or "", "so_item": new_state.get("so_item") or "",
                        "qty": round(float(new_state.get("qty") or 0.0), 3), "bin_code": new_state.get("bin_code") or "",
                        "customer": new_state.get("customer") or "", "material_status": new_state.get("material_status") or "",
                        "from_category": "", "to_category": new_state.get("category") or "",
                        "mvt": "101", "dispatch_mode": new_state.get("dispatch_mode") or "",
                    })

                if (
                    state is not None
                    and state.get("category") in {"WIP", "BLANK"}
                    and new_state.get("category") == "FG"
                    and event_dt
                    and _normal_primary(new_state)
                ):
                    day = event_dt.astimezone(IST_TZ).date().isoformat()
                    rec = flow[day]
                    rec["day"] = day
                    rec["fg_conversion_weight"] += float(new_state.get("qty") or 0.0)
                    rec["fg_conversion_count"] += 1
                    flow_events.append({
                        "event_id": f"FG_CONVERSION|{material_key}|{event_dt.isoformat()}|{event.get('mvt') or ''}",
                        "event_day": day, "event_type": "FG_CONVERSION", "event_at": _iso(event_dt),
                        "material_key": material_key, "batch": new_state.get("batch") or "",
                        "so_no": new_state.get("so_no") or "", "so_item": new_state.get("so_item") or "",
                        "qty": round(float(new_state.get("qty") or 0.0), 3), "bin_code": new_state.get("bin_code") or "",
                        "customer": new_state.get("customer") or "", "material_status": new_state.get("material_status") or "",
                        "from_category": state.get("category") or "", "to_category": "FG",
                        "mvt": event.get("mvt") or "", "dispatch_mode": new_state.get("dispatch_mode") or "",
                    })

                if state is None:
                    yard_entry_dt = event_dt
                    status_started_dt = event_dt
                else:
                    if new_state.get("category") != state.get("category"):
                        status_started_dt = event_dt

                new_state["yard_entry_dt"] = yard_entry_dt
                new_state["status_started_dt"] = status_started_dt
                state = new_state
                dispatched_in_cycle = False

            if state is not None:
                state["material_key"] = material_key
                state["source_entry_at"] = _iso(state.get("yard_entry_dt"))
                state["status_started_at"] = _iso(state.get("status_started_dt"))
                if state.get("yard_entry_dt"):
                    state["age_days"] = max(0.0, (now_ist - state["yard_entry_dt"].astimezone(IST_TZ)).total_seconds() / 86400.0)
                else:
                    state["age_days"] = None
                state["quick_identity"] = _quick_identity(state)
                current_items.append(state)

        current_identity_set = {i.get("quick_identity", "") for i in current_items if i.get("quick_identity")}
        dispatch = _dispatch_reservation_snapshot(con, current_identity_set)
        active_reservations = set(dispatch.get("active_identities") or set())
        qr_batches = _qr_batches(con)

        for item in current_items:
            item["reserved"] = bool(item.get("quick_identity") in active_reservations)

        normal = [i for i in current_items if _normal_primary(i)]
        special = [i for i in current_items if i.get("special_category") and not i.get("is_ayrd")]
        ayrd = [i for i in current_items if i.get("is_ayrd")]
        out_scope = [
            i for i in current_items
            if not i.get("is_ayrd") and not i.get("special_category") and not _normal_primary(i)
        ]
        fg = [i for i in normal if i.get("category") == "FG"]
        wip = [i for i in normal if i.get("category") == "WIP"]
        blank = [i for i in normal if i.get("category") == "BLANK"]

        def _summ(items: Iterable[dict[str, Any]]) -> dict[str, Any]:
            items = list(items)
            return {
                "count": len(items),
                "weight": round(sum(float(i.get("qty") or 0.0) for i in items), 3),
            }

        normal_summary = _summ(normal)
        plate_summary = _summ(i for i in normal if i.get("item_type") == "Plate")
        coil_summary = _summ(i for i in normal if i.get("item_type") == "Coil")
        fg_summary = _summ(fg)
        wip_summary = _summ(wip)
        blank_summary = _summ(blank)
        special_summary = _summ(special)
        ayrd_summary = _summ(ayrd)
        out_scope_summary = _summ(out_scope)

        special_breakdown: dict[str, dict[str, Any]] = {}
        for category in ("DEFECTIVE", "PLATE_DEFECTIVE", "COIL_DEFECTIVE", "P_MIX", "END_CUT"):
            special_breakdown[category] = _summ(i for i in special if i.get("special_category") == category)

        # Aging uses the actual source entry timestamp. Unknown time stays unknown.
        def _age_bucket_summary(items: list[dict[str, Any]], boundaries: tuple[float, float, float]) -> list[dict[str, Any]]:
            a, b, c = boundaries
            buckets = [
                {"label": f"0-{int(a-1)}d" if a > 1 else "<1d", "min": 0.0, "max": a},
                {"label": f"{int(a)}-{int(b-1)}d", "min": a, "max": b},
                {"label": f"{int(b)}-{int(c-1)}d", "min": b, "max": c},
                {"label": f">={int(c)}d", "min": c, "max": None},
            ]
            out = []
            for bucket in buckets:
                selected = []
                for item in items:
                    age = item.get("age_days")
                    if age is None:
                        continue
                    if age < bucket["min"]:
                        continue
                    if bucket["max"] is not None and age >= bucket["max"]:
                        continue
                    selected.append(item)
                out.append({"label": bucket["label"], **_summ(selected)})
            return out

        fg_age = _age_bucket_summary(fg, (FG_WATCH_DAYS, FG_AGING_DAYS, FG_CRITICAL_DAYS))
        wip_age = _age_bucket_summary(wip, (WIP_WATCH_DAYS, WIP_AGING_DAYS, WIP_CRITICAL_DAYS))
        critical_fg = [i for i in fg if i.get("age_days") is not None and float(i["age_days"]) >= FG_CRITICAL_DAYS]
        critical_wip = [i for i in wip if i.get("age_days") is not None and float(i["age_days"]) >= WIP_CRITICAL_DAYS]
        unknown_age = [i for i in normal if i.get("age_days") is None]

        # Bay + bin summary from one clean normal-stock population.
        bay_map: dict[str, dict[str, Any]] = {}
        bin_map: dict[str, dict[str, Any]] = {}
        for family in ALLOWED_BIN_FAMILIES:
            bay_map[family] = {
                "bay": family, "count": 0, "weight": 0.0,
                "fg_count": 0, "fg_weight": 0.0,
                "wip_count": 0, "wip_weight": 0.0,
                "blank_count": 0, "blank_weight": 0.0,
            }

        for item in normal:
            family = item.get("bin_family") or ""
            bay = bay_map.get(family)
            if bay is not None:
                bay["count"] += 1
                bay["weight"] += float(item.get("qty") or 0.0)
                cat = item.get("category")
                if cat == "FG":
                    bay["fg_count"] += 1; bay["fg_weight"] += float(item.get("qty") or 0.0)
                elif cat == "WIP":
                    bay["wip_count"] += 1; bay["wip_weight"] += float(item.get("qty") or 0.0)
                else:
                    bay["blank_count"] += 1; bay["blank_weight"] += float(item.get("qty") or 0.0)

            b = item.get("bin_code") or ""
            rec = bin_map.setdefault(b, {
                "bin": b, "bay": family, "count": 0, "weight": 0.0,
                "fg_weight": 0.0, "wip_weight": 0.0, "blank_weight": 0.0,
                "customers": set(), "max_age_days": None,
            })
            rec["count"] += 1
            rec["weight"] += float(item.get("qty") or 0.0)
            if item.get("category") == "FG": rec["fg_weight"] += float(item.get("qty") or 0.0)
            elif item.get("category") == "WIP": rec["wip_weight"] += float(item.get("qty") or 0.0)
            else: rec["blank_weight"] += float(item.get("qty") or 0.0)
            customer = _clean(item.get("customer"))
            if customer:
                rec["customers"].add(customer)
            age = item.get("age_days")
            if age is not None:
                rec["max_age_days"] = max(float(age), float(rec["max_age_days"] or 0.0))

        bins_payload: list[dict[str, Any]] = []
        mixed_bins: list[dict[str, Any]] = []
        for rec in bin_map.values():
            customers = sorted(rec.pop("customers"), key=str.lower)
            rec["customer_count"] = len(customers)
            rec["customers"] = customers
            rec["mixed"] = len(customers) > 1
            for key in ("weight", "fg_weight", "wip_weight", "blank_weight"):
                rec[key] = round(float(rec[key]), 3)
            if rec["max_age_days"] is not None:
                rec["max_age_days"] = round(float(rec["max_age_days"]), 1)
            bins_payload.append(rec)
            if rec["mixed"]:
                mixed_bins.append(rec)
        bins_payload.sort(key=lambda x: (ALLOWED_BIN_FAMILIES.index(x["bay"]) if x["bay"] in ALLOWED_BIN_FAMILIES else 99, x["bin"]))
        mixed_bins.sort(key=lambda x: (-int(x["customer_count"]), -float(x["weight"]), x["bin"]))
        mixed_bin_codes = {b["bin"] for b in mixed_bins}
        mixed_items = [i for i in normal if i.get("bin_code") in mixed_bin_codes]

        for bay in bay_map.values():
            for key in ("weight", "fg_weight", "wip_weight", "blank_weight"):
                bay[key] = round(float(bay[key]), 3)

        # Reservation / Free FG is exact-row identity based and only counts material
        # still physically present in the current database snapshot.
        reserved_fg = [i for i in fg if i.get("reserved")]
        free_fg = [i for i in fg if not i.get("reserved")]
        dispatch_summary = {
            "available": bool(dispatch.get("available")),
            "fg": fg_summary,
            "reserved_fg": _summ(reserved_fg),
            "free_fg": _summ(free_fg),
            "active_do_count": int(dispatch.get("active_do_count") or 0),
            "review_do_count": int(dispatch.get("review_do_count") or 0),
            "review_item_count": int(dispatch.get("review_item_count") or 0),
            "conflicting_reservations": int(dispatch.get("conflict_identity_count") or 0),
            "error": _clean(dispatch.get("error")),
        }

        # QR coverage is current-batch intersection, never historical QR count / current rows.
        current_batches = {_clean(i.get("batch")).upper() for i in normal if _clean(i.get("batch"))}
        if qr_batches is None:
            qr_summary = {"available": False, "current_batches": len(current_batches), "qr_batches": 0, "coverage_pct": None, "missing": None}
        else:
            covered = current_batches & qr_batches
            missing = current_batches - qr_batches
            qr_summary = {
                "available": True,
                "current_batches": len(current_batches),
                "qr_batches": len(covered),
                "coverage_pct": round((len(covered) / len(current_batches) * 100.0), 1) if current_batches else 100.0,
                "missing": len(missing),
            }

        # Customer position uses factual current stock only.
        customer_map: dict[str, dict[str, Any]] = {}
        for item in normal:
            customer = _clean(item.get("customer")) or "Unknown"
            rec = customer_map.setdefault(customer, {
                "customer": customer, "fg_weight": 0.0, "wip_weight": 0.0, "blank_weight": 0.0,
                "reserved_weight": 0.0, "free_fg_weight": 0.0, "total_weight": 0.0,
                "count": 0, "oldest_fg_age_days": None,
            })
            w = float(item.get("qty") or 0.0)
            rec["total_weight"] += w; rec["count"] += 1
            if item.get("category") == "FG":
                rec["fg_weight"] += w
                if item.get("reserved"):
                    rec["reserved_weight"] += w
                else:
                    rec["free_fg_weight"] += w
                if item.get("age_days") is not None:
                    rec["oldest_fg_age_days"] = max(float(item["age_days"]), float(rec["oldest_fg_age_days"] or 0.0))
            elif item.get("category") == "WIP":
                rec["wip_weight"] += w
            else:
                rec["blank_weight"] += w
        customers = list(customer_map.values())
        for rec in customers:
            for k in ("fg_weight", "wip_weight", "blank_weight", "reserved_weight", "free_fg_weight", "total_weight"):
                rec[k] = round(float(rec[k]), 3)
            if rec["oldest_fg_age_days"] is not None:
                rec["oldest_fg_age_days"] = round(float(rec["oldest_fg_age_days"]), 1)
        customers.sort(key=lambda x: (-float(x["fg_weight"]), -float(x["total_weight"]), x["customer"].lower()))

        # Data quality + reconciliation.
        batch_counter = Counter(_clean(i.get("batch")).upper() for i in current_items if _clean(i.get("batch")))
        repeated_batch_ids = sum(1 for _, n in batch_counter.items() if n > 1)
        unknown_customer = [i for i in normal if not _clean(i.get("customer"))]
        invalid_current_weight = [i for i in current_items if float(i.get("qty") or 0.0) <= 0]
        missing_current_time = [i for i in current_items if not i.get("source_entry_at")]
        recon_normal = normal_summary["count"] == fg_summary["count"] + wip_summary["count"] + blank_summary["count"]
        classified_total = normal_summary["count"] + special_summary["count"] + ayrd_summary["count"] + out_scope_summary["count"]
        recon_total = classified_total == len(current_items)
        validation_pass = bool(recon_normal and recon_total and parse_errors == 0)

        quality = {
            "validation_pass": validation_pass,
            "source_rows": len(raw_rows),
            "current_items": len(current_items),
            "normal_items": normal_summary["count"],
            "missing_time_current": len(missing_current_time),
            "missing_time_source_rows": missing_time_source_rows,
            "invalid_weight_current": len(invalid_current_weight),
            "invalid_weight_source_rows": invalid_weight_source_rows,
            "blank_status": blank_summary["count"],
            "unknown_customer": len(unknown_customer),
            "out_of_scope": out_scope_summary["count"],
            "repeated_batch_ids_across_identities": repeated_batch_ids,
            "ambiguous_timeline_identities": ambiguous_timeline_keys,
            "duplicate_source_events_ignored": repeated_event_rows,
            "impossible_dispatch_before_entry": impossible_dispatch_before_entry,
            "parse_errors": parse_errors,
            "reservation_conflicts": dispatch_summary["conflicting_reservations"],
            "normal_reconciliation": recon_normal,
            "total_reconciliation": recon_total,
        }

        # Needs Attention is deliberately concise and action-oriented.
        attention: list[dict[str, Any]] = []
        def add_attention(priority: int, tone: str, issue: str, impact: str, action: str, kind: str = "", value: str = ""):
            attention.append({
                "priority": priority, "tone": tone, "issue": issue, "impact": impact,
                "action": action, "kind": kind, "value": value,
            })

        if not validation_pass:
            add_attention(100, "danger", "Dashboard data reconciliation failed", "See Data Quality", "Review data quality", "out_scope", "")
        if critical_fg:
            s = _summ(critical_fg)
            add_attention(90, "danger", "Critical FG aging", f"{s['weight']:.2f} T / {s['count']} items", "View material", "critical_fg", "")
        if critical_wip:
            s = _summ(critical_wip)
            add_attention(85, "danger", "Critical WIP aging", f"{s['weight']:.2f} T / {s['count']} items", "View material", "critical_wip", "")
        if dispatch_summary["review_do_count"]:
            add_attention(80, "danger", "Created DOs require reconciliation", f"{dispatch_summary['review_do_count']} DOs / {dispatch_summary['review_item_count']} items", "Open Dispatch", "", "")
        if blank_summary["count"]:
            add_attention(70, "warn", "Blank Material Status", f"{blank_summary['weight']:.2f} T / {blank_summary['count']} items", "View items", "blank", "")
        if mixed_bins:
            mixed_sum = _summ(mixed_items)
            add_attention(65, "warn", "Mixed customer bins", f"{len(mixed_bins)} bins / {mixed_sum['weight']:.2f} T", "View mixed bins", "mixed", "")
        if out_scope_summary["count"]:
            add_attention(60, "warn", "Out-of-scope / unknown bins", f"{out_scope_summary['count']} items", "View locations", "out_scope", "")
        if unknown_customer:
            add_attention(55, "warn", "Missing customer", f"{len(unknown_customer)} items", "View items", "unknown_customer", "")
        if dispatch_summary["conflicting_reservations"]:
            add_attention(95, "danger", "Reservation conflict", f"{dispatch_summary['conflicting_reservations']} material identities", "Review Dispatch", "", "")
        attention.sort(key=lambda x: (-x["priority"], x["issue"]))

        # Previous 7 complete calendar days for projected clearance.
        today = now_ist.date()
        prev7 = [(today - timedelta(days=i)).isoformat() for i in range(1, 8)]
        prev7_dispatch = sum(float(flow.get(d, {}).get("dispatched_weight") or 0.0) for d in prev7)
        avg7_dispatch = prev7_dispatch / 7.0
        projected_clearance = (float(dispatch_summary["free_fg"]["weight"]) / avg7_dispatch) if avg7_dispatch > 0 else None

        # Human-readable pulse: facts only.
        pulse_bits = [
            f"{normal_summary['weight']:.0f} T normal yard stock",
            f"{fg_summary['weight']:.0f} T FG",
        ]
        if dispatch_summary["available"]:
            pulse_bits.append(f"{dispatch_summary['free_fg']['weight']:.0f} T free after active Created-DO reservations")
        if critical_fg:
            pulse_bits.append(f"{_summ(critical_fg)['weight']:.0f} T critically aged FG")
        if dispatch_summary["review_do_count"]:
            pulse_bits.append(f"{dispatch_summary['review_do_count']} Created DOs need review")
        if not validation_pass:
            pulse_bits.append("data reconciliation needs attention")
        pulse_text = ". ".join(pulse_bits) + "."
        if not validation_pass:
            pulse_tone, pulse_label = "danger", "DATA CHECK REQUIRED"
        elif critical_fg or critical_wip or attention:
            pulse_tone, pulse_label = "warn", "ATTENTION"
        else:
            pulse_tone, pulse_label = "ok", "HEALTHY"

        payload = {
            "meta": {
                "source_version": int(source_state.get("source_version") or 0),
                "source_rows": int(source_state.get("row_count") or len(raw_rows)),
                "source_imported_at": source_state.get("imported_at") or "",
                "source_fetched_at": source_state.get("fetched_at") or "",
                "source_error": source_state.get("last_error") or "",
                "built_at": _iso(now_ist),
                "allowed_bays": list(ALLOWED_BIN_FAMILIES),
                "vehicle_sequencing": "Live via /api/vehicle_sequencing",
            },
            "pulse": {"tone": pulse_tone, "label": pulse_label, "text": pulse_text},
            "stock": {
                "normal": normal_summary,
                "fg": fg_summary,
                "wip": wip_summary,
                "blank": blank_summary,
                "special": special_summary,
                "ayrd": ayrd_summary,
                "out_of_scope": out_scope_summary,
                "plates": plate_summary,
                "coils": coil_summary,
                "special_breakdown": special_breakdown,
                "qr": qr_summary,
            },
            "aging": {
                "fg": fg_age,
                "wip": wip_age,
                "critical_fg": _summ(critical_fg),
                "critical_wip": _summ(critical_wip),
                "unknown_age": _summ(unknown_age),
                "thresholds": {
                    "fg": {"watch": FG_WATCH_DAYS, "aging": FG_AGING_DAYS, "critical": FG_CRITICAL_DAYS},
                    "wip": {"watch": WIP_WATCH_DAYS, "aging": WIP_AGING_DAYS, "critical": WIP_CRITICAL_DAYS},
                },
            },
            "bays": [bay_map[b] for b in ALLOWED_BIN_FAMILIES],
            "bins": bins_payload,
            "mixed_lots": {
                "bins": len(mixed_bins),
                "items": len(mixed_items),
                "weight": round(sum(float(i.get("qty") or 0.0) for i in mixed_items), 3),
                "top": mixed_bins[:8],
            },
            "dispatch": {
                **dispatch_summary,
                "projected_clearance_days": round(projected_clearance, 1) if projected_clearance is not None else None,
                "avg_dispatch_7d": round(avg7_dispatch, 3),
            },
            "customers": customers[:25],
            "customer_names": [c["customer"] for c in customers if c["customer"] != "Unknown"],
            "attention": attention[:12],
            "quality": quality,
            "vehicle": {"status": "Live via /api/vehicle_sequencing"},
        }

        # Convert current state into DB rows used by drilldowns. Precedence is
        # AYRD -> SPECIAL -> normal/out-of-scope; no record is duplicated.
        db_items: list[dict[str, Any]] = []
        for item in current_items:
            db_items.append({
                "material_key": item.get("material_key") or "",
                "batch": item.get("batch") or "",
                "pk_mat_batch": item.get("pk_mat_batch") or "",
                "material_number": item.get("material_number") or "",
                "item_type": item.get("item_type") or "Unknown",
                "qty": round(float(item.get("qty") or 0.0), 3),
                "pieces": int(item.get("pieces") or 1),
                "bin_code": item.get("bin_code") or "",
                "bin_family": item.get("bin_family") or "",
                "slocation": item.get("slocation") or "",
                "material_status": item.get("material_status") or "",
                "category": item.get("category") or "BLANK",
                "special_category": item.get("special_category") or "",
                "is_ayrd": 1 if item.get("is_ayrd") else 0,
                "allowed_primary_bin": 1 if item.get("allowed_primary_bin") else 0,
                "customer": item.get("customer") or "",
                "customer_city": item.get("customer_city") or "",
                "so_no": item.get("so_no") or "",
                "so_item": item.get("so_item") or "",
                "fi_status": item.get("fi_status") or "",
                "sbu_status": item.get("sbu_status") or "",
                "dispatch_mode": item.get("dispatch_mode") or "",
                "grade": item.get("grade") or "",
                "length": float(item.get("length") or 0.0),
                "width": float(item.get("width") or 0.0),
                "thickness": float(item.get("thickness") or 0.0),
                "source_entry_at": item.get("source_entry_at") or "",
                "status_started_at": item.get("status_started_at") or "",
                "source_row_no": int(item.get("row_no") or 0),
                "age_days": None if item.get("age_days") is None else round(float(item["age_days"]), 4),
                "reserved": 1 if item.get("reserved") else 0,
                "quick_identity": item.get("quick_identity") or "",
            })

        # Normalise flow records for bulk insert.
        flow_rows: dict[str, dict[str, Any]] = {}
        for day, rec in flow.items():
            flow_rows[day] = {
                "day": day,
                "added_weight": round(float(rec["added_weight"]), 3),
                "added_count": int(rec["added_count"]),
                "fg_conversion_weight": round(float(rec["fg_conversion_weight"]), 3),
                "fg_conversion_count": int(rec["fg_conversion_count"]),
                "dispatched_weight": round(float(rec["dispatched_weight"]), 3),
                "dispatched_count": int(rec["dispatched_count"]),
                "rail_dispatch_weight": round(float(rec["rail_dispatch_weight"]), 3),
                "truck_dispatch_weight": round(float(rec["truck_dispatch_weight"]), 3),
                "unknown_dispatch_weight": round(float(rec["unknown_dispatch_weight"]), 3),
            }

        return payload, db_items, flow_rows, flow_events

    def _refresh_dashboard_snapshot(force: bool = False) -> dict[str, Any]:
        global _LAST_BUILD_ERROR
        _ensure_schema()
        if not _BUILD_LOCK.acquire(blocking=False):
            return {"ok": True, "busy": True}
        try:
            with engine.connect() as con:
                source = _source_state(con)
                meta = _read_meta(con)
            source_version = int(source.get("source_version") or 0)
            meta_version = int((meta or {}).get("source_version") or 0)
            built_at = _parse_source_dt((meta or {}).get("built_at")) if meta else None
            age_s = (datetime.now(IST_TZ) - built_at).total_seconds() if built_at else None
            if not force and meta and source_version == meta_version and age_s is not None and age_s < DASHBOARD_REBUILD_SECONDS:
                return {"ok": True, "unchanged": True, "source_version": source_version}

            started = time.perf_counter()
            # Read source version before and after the build. PostgreSQL READ COMMITTED
            # can advance between statements; if the source changed mid-build, retry once
            # instead of publishing a mixed-version Dashboard snapshot.
            payload = None; db_items = []; flow_rows = {}; flow_events = []
            source = {}
            for _attempt in range(2):
                with engine.connect() as con:
                    source_before = _source_state(con)
                    payload, db_items, flow_rows, flow_events = _build_snapshot_payload(con, source_before)
                    source_after = _source_state(con)
                if int(source_before.get("source_version") or 0) == int(source_after.get("source_version") or 0):
                    source = source_after
                    break
                source = source_after
            if payload is None or int(source.get("source_version") or 0) != int((payload.get("meta") or {}).get("source_version") or 0):
                raise RuntimeError("Google snapshot changed while Dashboard V2 was building; retry on next cycle")

            now_iso = datetime.now(IST_TZ).replace(microsecond=0).isoformat()
            with engine.begin() as con:
                exec_sql(con, "DELETE FROM dashboard_v2_items")
                if db_items:
                    exec_sql(con, """
                        INSERT INTO dashboard_v2_items(
                            material_key,batch,pk_mat_batch,material_number,item_type,qty,pieces,
                            bin_code,bin_family,slocation,material_status,category,special_category,
                            is_ayrd,allowed_primary_bin,customer,customer_city,so_no,so_item,fi_status,
                            sbu_status,dispatch_mode,grade,length,width,thickness,source_entry_at,
                            status_started_at,source_row_no,age_days,reserved,quick_identity
                        ) VALUES (
                            :material_key,:batch,:pk_mat_batch,:material_number,:item_type,:qty,:pieces,
                            :bin_code,:bin_family,:slocation,:material_status,:category,:special_category,
                            :is_ayrd,:allowed_primary_bin,:customer,:customer_city,:so_no,:so_item,:fi_status,
                            :sbu_status,:dispatch_mode,:grade,:length,:width,:thickness,:source_entry_at,
                            :status_started_at,:source_row_no,:age_days,:reserved,:quick_identity
                        )
                    """, db_items)

                exec_sql(con, "DELETE FROM dashboard_v2_daily_flow")
                if flow_rows:
                    exec_sql(con, """
                        INSERT INTO dashboard_v2_daily_flow(
                            day,added_weight,added_count,fg_conversion_weight,fg_conversion_count,
                            dispatched_weight,dispatched_count,rail_dispatch_weight,truck_dispatch_weight,
                            unknown_dispatch_weight
                        ) VALUES (
                            :day,:added_weight,:added_count,:fg_conversion_weight,:fg_conversion_count,
                            :dispatched_weight,:dispatched_count,:rail_dispatch_weight,:truck_dispatch_weight,
                            :unknown_dispatch_weight
                        )
                    """, list(flow_rows.values()))

                exec_sql(con, "DELETE FROM dashboard_v2_events")
                if flow_events:
                    exec_sql(con, """
                        INSERT INTO dashboard_v2_events(
                            event_id,event_day,event_type,event_at,material_key,batch,so_no,so_item,qty,
                            bin_code,customer,material_status,from_category,to_category,mvt,dispatch_mode
                        ) VALUES (
                            :event_id,:event_day,:event_type,:event_at,:material_key,:batch,:so_no,:so_item,:qty,
                            :bin_code,:customer,:material_status,:from_category,:to_category,:mvt,:dispatch_mode
                        ) ON CONFLICT(event_id) DO NOTHING
                    """, flow_events)

                exec_sql(con, """
                    INSERT INTO dashboard_v2_meta(id,source_version,source_rows,source_imported_at,built_at,payload_json,build_error)
                    VALUES(1,:source_version,:source_rows,:source_imported_at,:built_at,:payload_json,NULL)
                    ON CONFLICT(id) DO UPDATE SET
                        source_version=excluded.source_version,
                        source_rows=excluded.source_rows,
                        source_imported_at=excluded.source_imported_at,
                        built_at=excluded.built_at,
                        payload_json=excluded.payload_json,
                        build_error=NULL
                """, {
                    "source_version": int(source.get("source_version") or 0),
                    "source_rows": int(source.get("row_count") or len(db_items)),
                    "source_imported_at": source.get("imported_at") or "",
                    "built_at": now_iso,
                    "payload_json": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                })
            _LAST_BUILD_ERROR = None
            LOG.info(
                "Dashboard V2 snapshot rebuilt source_version=%s source_rows=%s current_items=%s in %.3fs",
                source.get("source_version"), source.get("row_count"), len(db_items), time.perf_counter() - started,
            )
            return {"ok": True, "source_version": source.get("source_version"), "items": len(db_items)}
        except Exception as exc:
            _LAST_BUILD_ERROR = str(exc)
            LOG.exception("Dashboard V2 snapshot rebuild failed")
            try:
                with engine.begin() as con:
                    if _table_exists(con, "public", "dashboard_v2_meta"):
                        exec_sql(con, "UPDATE dashboard_v2_meta SET build_error=:e WHERE id=1", {"e": str(exc)[:1000]})
            except Exception:
                pass
            return {"ok": False, "error": str(exc)}
        finally:
            _BUILD_LOCK.release()

    def _period_bounds(period: str, selected_date: str) -> tuple[date, date]:
        now_date = datetime.now(IST_TZ).date()
        try:
            base = date.fromisoformat(selected_date) if selected_date else now_date
        except Exception:
            base = now_date
        p = (period or "today").strip().lower()
        if p == "yesterday":
            d = base - timedelta(days=1)
            return d, d
        if p == "7d":
            return base - timedelta(days=6), base
        if p == "mtd":
            return base.replace(day=1), base
        return base, base

    def _flow_payload(period: str, selected_date: str) -> dict[str, Any]:
        start, end = _period_bounds(period, selected_date)
        with engine.connect() as con:
            rows = exec_sql(
                con,
                """
                SELECT day,added_weight,added_count,fg_conversion_weight,fg_conversion_count
                FROM dashboard_v2_daily_flow
                WHERE day>=:start AND day<=:end
                ORDER BY day
                """,
                {"start": start.isoformat(), "end": end.isoformat()},
            ).mappings().all()
        db_by_day = {str(r.get("day")): dict(r) for r in rows}

        # IMPORTANT: Dashboard Dispatched is sourced ONLY from the published
        # vehicle-status workbook: date worksheet -> Column S (BILL) -> S2 total.
        bill_snapshot = _vehicle_bill_snapshot(force=False, include_rows=False)
        bill_daily = bill_snapshot.get("daily") or {}

        recs: list[dict[str, Any]] = []
        missing_dates: list[str] = []
        cursor = start
        while cursor <= end:
            day_key = cursor.isoformat()
            base = db_by_day.get(day_key) or {}
            bill = bill_daily.get(day_key)
            if bill is None:
                missing_dates.append(day_key)
                dispatched_weight = 0.0
                dispatched_count = 0
            else:
                dispatched_weight = float(bill.get("dispatched_weight") or 0.0)
                dispatched_count = int(bill.get("dispatched_count") or 0)
            recs.append({
                "day": day_key,
                "added_weight": round(float(base.get("added_weight") or 0.0), 3),
                "added_count": int(base.get("added_count") or 0),
                "fg_conversion_weight": round(float(base.get("fg_conversion_weight") or 0.0), 3),
                "fg_conversion_count": int(base.get("fg_conversion_count") or 0),
                "dispatched_weight": round(max(0.0, dispatched_weight), 3),
                "dispatched_count": max(0, dispatched_count),
            })
            cursor += timedelta(days=1)

        totals = {
            "added_weight": round(sum(float(r.get("added_weight") or 0.0) for r in recs), 3),
            "added_count": sum(int(r.get("added_count") or 0) for r in recs),
            "fg_conversion_weight": round(sum(float(r.get("fg_conversion_weight") or 0.0) for r in recs), 3),
            "fg_conversion_count": sum(int(r.get("fg_conversion_count") or 0) for r in recs),
            "dispatched_weight": round(sum(float(r.get("dispatched_weight") or 0.0) for r in recs), 3),
            "dispatched_count": sum(int(r.get("dispatched_count") or 0) for r in recs),
        }
        totals["net_change"] = round(totals["added_weight"] - totals["dispatched_weight"], 3)
        return {
            "period": period or "today",
            "start": start.isoformat(),
            "end": end.isoformat(),
            "totals": totals,
            "trend": recs,
            "dispatch_source": {
                "available": bool(bill_snapshot.get("available")),
                "state": bill_snapshot.get("state") or "ERROR",
                "cached": bool(bill_snapshot.get("cached")),
                "fetch_ok": bool(bill_snapshot.get("fetch_ok")),
                "last_success_at": bill_snapshot.get("last_success_at") or "",
                "cache_age_seconds": bill_snapshot.get("cache_age_seconds"),
                "last_error": bill_snapshot.get("last_error") or "",
                "source_url": VEHICLE_BILL_XLSX_URL,
                "column": "S",
                "header": "BILL",
                "sheet_count": len(bill_daily),
                "period_complete": not missing_dates,
                "missing_dates": missing_dates,
            },
        }

    def _snapshot_status(meta: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(IST_TZ)
        # fetched_at advances even when the source content is unchanged, so it is
        # the correct freshness clock. imported_at is only the last changed import.
        source_dt = _parse_source_dt(source.get("fetched_at") or source.get("imported_at"))
        age_seconds = None
        if source_dt:
            age_seconds = max(0, int((now - source_dt.astimezone(IST_TZ)).total_seconds()))
        source_version = int(source.get("source_version") or 0)
        built_version = int(meta.get("source_version") or 0)
        cache_lag = source_version != built_version
        if source.get("last_error"):
            state = "danger"
            label = "SOURCE ERROR"
        elif cache_lag:
            state = "warn"
            label = "DASHBOARD UPDATING"
        elif age_seconds is None:
            state = "warn"
            label = "FRESHNESS UNKNOWN"
        elif age_seconds > 900:
            state = "danger"
            label = "DATA STALE"
        elif age_seconds > 300:
            state = "warn"
            label = "DATA AGING"
        else:
            state = "ok"
            label = "DATA CURRENT"
        return {
            "state": state,
            "label": label,
            "age_seconds": age_seconds,
            "source_version": source_version,
            "dashboard_version": built_version,
            "cache_lag": cache_lag,
        }

    def _read_dashboard_payload(period: str, selected_date: str) -> dict[str, Any] | None:
        _ensure_schema()
        with engine.connect() as con:
            meta = _read_meta(con)
            source = _source_state(con)
            if not meta:
                return None
        payload = dict(meta.get("payload") or {})
        payload["flow"] = _flow_payload(period, selected_date)

        payload.setdefault("meta", {})
        payload["meta"]["runtime_source_version"] = int(source.get("source_version") or 0)
        payload["meta"]["runtime_source_rows"] = int(source.get("row_count") or 0)
        payload["meta"]["runtime_imported_at"] = source.get("imported_at") or ""
        payload["meta"]["runtime_fetched_at"] = source.get("fetched_at") or ""
        payload["meta"]["runtime_source_error"] = source.get("last_error") or ""
        payload["meta"]["build_error"] = meta.get("build_error") or _LAST_BUILD_ERROR or ""
        payload["meta"]["freshness"] = _snapshot_status(meta, source)
        return payload

    # ------------------------------------------------------------------
    # Background refresh: DB watcher only; no external fetch.
    # ------------------------------------------------------------------
    def _background_loop() -> None:
        time.sleep(2)
        while True:
            try:
                _refresh_dashboard_snapshot(force=False)
            except Exception:
                LOG.exception("Dashboard V2 background refresh failed")
            time.sleep(DASHBOARD_POLL_SECONDS)

    def _vehicle_bill_background_loop() -> None:
        while True:
            try:
                _vehicle_bill_snapshot(force=True, include_rows=False)
            except Exception:
                LOG.exception("Dashboard vehicle BILL background refresh failed")
            # Prefetch inside the existing freshness window. A cold/expired
            # foreground read still performs the original synchronous refresh.
            time.sleep(max(1.0, VEHICLE_BILL_CACHE_SECONDS * 0.75))

    def _start_background_once() -> None:
        global _BG_STARTED
        with _BG_LOCK:
            if _BG_STARTED:
                return
            _BG_STARTED = True
            threading.Thread(target=_background_loop, name="dashboard_v2_db_refresh", daemon=True).start()
            threading.Thread(target=_vehicle_bill_background_loop, name="dashboard_vehicle_bill_refresh", daemon=True).start()

    # ------------------------------------------------------------------
    # Routes
    # ------------------------------------------------------------------
    @_safe_add_get("/dashboard", "dashboard")
    def dashboard():
        return render_template("dashboard.html")

    @_safe_add_get("/api/dashboard/v2", "api_dashboard_v2")
    def api_dashboard_v2():
        period = (request.args.get("period") or "today").strip().lower()
        if period not in {"today", "yesterday", "7d", "mtd"}:
            period = "today"
        selected_date = (request.args.get("date") or "").strip()
        payload = _read_dashboard_payload(period, selected_date)
        if payload is None:
            # First run only. Subsequent requests read prepared PostgreSQL rows.
            built = _refresh_dashboard_snapshot(force=True)
            payload = _read_dashboard_payload(period, selected_date)
            if payload is None:
                return jsonify({"ok": False, "error": built.get("error") or "Dashboard snapshot is not available yet"}), 503
        payload["ok"] = True
        return jsonify(payload)

    @_safe_add_get("/api/dashboard/v2/drilldown", "api_dashboard_v2_drilldown")
    def api_dashboard_v2_drilldown():
        _ensure_schema()
        kind = (request.args.get("kind") or "").strip().lower()
        value = (request.args.get("value") or "").strip()
        try:
            limit = max(1, min(2000, int(request.args.get("limit") or 500)))
        except Exception:
            limit = 500

        clauses = []
        params: dict[str, Any] = {"limit": limit}
        title = "Inventory"

        normal_clause = "allowed_primary_bin=1 AND COALESCE(special_category,'')='' AND COALESCE(is_ayrd,0)=0"
        if kind == "flow_dispatch":
            period = (request.args.get("period") or "today").strip().lower()
            selected_date = (request.args.get("date") or "").strip()
            start_d, end_d = _period_bounds(period, selected_date)
            bill_snapshot = _vehicle_bill_snapshot(force=False)
            rows_by_day = bill_snapshot.get("rows_by_day") or {}
            daily = bill_snapshot.get("daily") or {}
            dispatch_rows: list[dict[str, Any]] = []
            dispatch_weight = 0.0
            cursor = start_d
            while cursor <= end_d:
                day_key = cursor.isoformat()
                dispatch_rows.extend(dict(r) for r in (rows_by_day.get(day_key) or []))
                dispatch_weight += float((daily.get(day_key) or {}).get("dispatched_weight") or 0.0)
                cursor += timedelta(days=1)
            dispatch_rows.sort(key=lambda r: (r.get("day") or "", r.get("serial_no") or ""), reverse=True)
            total = len(dispatch_rows)
            return jsonify({
                "ok": True,
                "title": "Dispatched / Billed Vehicles",
                "vehicle_bill_mode": True,
                "event_mode": False,
                "rows": [],
                "bill_rows": dispatch_rows[:limit],
                "total": total,
                "dispatch_weight": round(dispatch_weight, 3),
                "dispatch_source": {
                    "available": bool(bill_snapshot.get("available")),
                    "state": bill_snapshot.get("state") or "ERROR",
                    "last_success_at": bill_snapshot.get("last_success_at") or "",
                    "last_error": bill_snapshot.get("last_error") or "",
                    "column": "S",
                    "header": "BILL",
                    "source_url": VEHICLE_BILL_XLSX_URL,
                },
            })
        if kind in {"flow_added", "flow_conversion"}:
            event_type = {"flow_added": "ADDED", "flow_conversion": "FG_CONVERSION"}[kind]
            event_title = {"flow_added": "Added Material", "flow_conversion": "WIP to FG Conversions"}[kind]
            period = (request.args.get("period") or "today").strip().lower()
            selected_date = (request.args.get("date") or "").strip()
            start_d, end_d = _period_bounds(period, selected_date)
            with engine.connect() as con:
                total = exec_sql(con, "SELECT COUNT(*) FROM dashboard_v2_events WHERE event_type=:etype AND event_day>=:start AND event_day<=:end", {"etype": event_type, "start": start_d.isoformat(), "end": end_d.isoformat()}).scalar() or 0
                rows = exec_sql(con, """
                    SELECT batch,so_no,so_item,qty,bin_code,customer,material_status,from_category,to_category,mvt,dispatch_mode,event_at
                    FROM dashboard_v2_events
                    WHERE event_type=:etype AND event_day>=:start AND event_day<=:end
                    ORDER BY event_at DESC, qty DESC
                    LIMIT :limit
                """, {"etype": event_type, "start": start_d.isoformat(), "end": end_d.isoformat(), "limit": limit}).mappings().all()
            return jsonify({"ok": True, "title": event_title, "event_rows": [dict(r) for r in rows], "rows": [], "total": int(total), "event_mode": True})
        if kind == "normal":
            clauses.append(normal_clause); title = "Normal Yard Stock"
        elif kind == "fg":
            clauses.extend([normal_clause, "category='FG'"]); title = "Finished Goods"
        elif kind == "wip":
            clauses.extend([normal_clause, "category='WIP'"]); title = "Work In Progress"
        elif kind == "blank":
            clauses.extend([normal_clause, "category='BLANK'"]); title = "Blank Material Status"
        elif kind == "special":
            clauses.extend(["COALESCE(special_category,'')<>''", "COALESCE(is_ayrd,0)=0"]); title = "Special Stock"
        elif kind == "ayrd":
            clauses.append("COALESCE(is_ayrd,0)=1"); title = "Auction Yard Stock"
        elif kind == "out_scope":
            clauses.extend(["(COALESCE(allowed_primary_bin,0)=0 OR COALESCE(item_type,'Unknown') NOT IN ('Plate','Coil'))", "COALESCE(special_category,'')=''", "COALESCE(is_ayrd,0)=0"]); title = "Out-of-Scope / Unknown Bin"
        elif kind == "critical_fg":
            clauses.extend([normal_clause, "category='FG'", "age_days>=:age"]); params["age"] = FG_CRITICAL_DAYS; title = f"Critical FG Aging ({FG_CRITICAL_DAYS:g}+ days)"
        elif kind == "critical_wip":
            clauses.extend([normal_clause, "category='WIP'", "age_days>=:age"]); params["age"] = WIP_CRITICAL_DAYS; title = f"Critical WIP Aging ({WIP_CRITICAL_DAYS:g}+ days)"
        elif kind == "reserved":
            clauses.extend([normal_clause, "category='FG'", "reserved=1"]); title = "Reserved FG"
        elif kind == "free_fg":
            clauses.extend([normal_clause, "category='FG'", "reserved=0"]); title = "Free FG"
        elif kind == "bin":
            clauses.append("bin_code=:value"); params["value"] = _norm_bin(value); title = f"Bin {params['value']}"
        elif kind == "bay":
            clauses.extend([normal_clause, "bin_family=:value"]); params["value"] = value.upper(); title = f"Bay {params['value']}"
        elif kind == "customer":
            clauses.extend([normal_clause, "customer=:value"]); params["value"] = value; title = value or "Customer"
        elif kind == "unknown_customer":
            clauses.extend([normal_clause, "COALESCE(TRIM(customer),'')=''"]); title = "Missing Customer"
        elif kind == "mixed":
            # All mixed bins live in the prepared payload; query those exact bins.
            with engine.connect() as con:
                meta = _read_meta(con) or {}
            all_bins = [b.get("bin") for b in (meta.get("payload") or {}).get("bins", []) if b.get("mixed")]
            if not all_bins:
                return jsonify({"ok": True, "title": "Mixed Customer Bins", "rows": [], "total": 0})
            placeholders = []
            for idx, b in enumerate(all_bins):
                key = f"b{idx}"
                placeholders.append(f":{key}")
                params[key] = b
            clauses.extend([normal_clause, f"bin_code IN ({','.join(placeholders)})"])
            title = "Mixed Customer Bins"
        else:
            return jsonify({"ok": False, "error": "Unknown drilldown"}), 400

        where = " AND ".join(f"({c})" for c in clauses) if clauses else "1=1"
        with engine.connect() as con:
            total = exec_sql(con, f"SELECT COUNT(*) FROM dashboard_v2_items WHERE {where}", params).scalar() or 0
            rows = exec_sql(
                con,
                f"""
                SELECT batch,pk_mat_batch,material_number,item_type,qty,pieces,bin_code,bin_family,
                       material_status,category,special_category,slocation,customer,customer_city,
                       so_no,so_item,fi_status,sbu_status,dispatch_mode,grade,length,width,thickness,
                       source_entry_at,status_started_at,age_days,reserved
                FROM dashboard_v2_items
                WHERE {where}
                ORDER BY COALESCE(age_days,-1) DESC, qty DESC, bin_code, batch
                LIMIT :limit
                """,
                params,
            ).mappings().all()
        return jsonify({"ok": True, "title": title, "rows": [dict(r) for r in rows], "total": int(total)})

    def prewarm_dashboard_v2():
        return _refresh_dashboard_snapshot(force=True)

    _ensure_schema()
    _start_background_once()

    # Keep the old keys so app.py does not need any change. Both now prewarm the
    # same database-first Dashboard V2; old dashboard_mvt_* tables are not used.
    return {
        "prewarm_dashboard_mvt": prewarm_dashboard_v2,
        "prewarm_dispatch_analytics": lambda: {"ok": True, "message": "Dashboard V2 uses prepared database summaries"},
        "prewarm_dashboard_v2": prewarm_dashboard_v2,
    }
