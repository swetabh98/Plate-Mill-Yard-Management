from __future__ import annotations

"""Live Gate Entry Google Sheet source for Vehicle Sequencing.

This module is deliberately limited to Source A (the live vehicle/gate feed).  It
normalises drifting column names, maintains a small thread-safe in-memory cache,
and falls back to the last valid snapshot when a temporary fetch fails.  It does
not use SQLite as current truth.
"""

import csv
import io
import os
import re
import threading
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    import requests  # type: ignore
except Exception:  # pragma: no cover
    requests = None  # type: ignore

try:
    import openpyxl  # type: ignore
except Exception:  # pragma: no cover
    openpyxl = None  # type: ignore

GATE_ENTRY_CSV_URL = os.getenv(
    "VEHICLE_GATE_ENTRY_CSV_URL",
    "https://docs.google.com/spreadsheets/d/e/2PACX-1vQyldDVlGfL20FNfp1duI3lXC5nxuUjc2nn1LWR11JJk1ZC7IPFjxDuc2BoaNJJu6b2HcrvL8a2mZ82/pub?output=csv",
)
# Backward-compatible name used by older imports.
GOOGLE_SHEET_VEHICLE_CSV_URL = GATE_ENTRY_CSV_URL
ACTIVE_SOURCE_MODE = "google_sheets"

GATE_CACHE_TTL_SECONDS = max(1, int(os.getenv("VEHICLE_GATE_CACHE_SECONDS", "15")))
GATE_FETCH_TIMEOUT_SECONDS = max(3, int(os.getenv("VEHICLE_GATE_FETCH_TIMEOUT_SECONDS", "25")))
GATE_STALE_AFTER_SECONDS = max(
    GATE_CACHE_TTL_SECONDS,
    int(os.getenv("VEHICLE_GATE_STALE_AFTER_SECONDS", "45")),
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso_utc(dt: Optional[datetime] = None) -> str:
    return (dt or _utcnow()).replace(microsecond=0).isoformat()


def _norm_header(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").strip().lower())


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return " ".join(str(value).replace("\xa0", " ").strip().split())


def _parse_number(value: Any) -> Optional[float]:
    text = _clean_text(value)
    if not text:
        return None
    text = text.replace(",", "")
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if not match:
        return None
    try:
        return float(match.group(0))
    except Exception:
        return None


def _weight_to_tons(value: Any) -> Optional[float]:
    """Normalise common Gate-sheet weight formats to metric tons for display.

    The current Vehicle Gate Entry sheet mixes values such as ``18.9`` (tons) and
    ``15,460.00`` (kg).  This conversion is display/context only; it is NEVER used
    as the delivery-required quantity for material readiness.
    """
    number = _parse_number(value)
    if number is None:
        return None
    magnitude = abs(number)
    tons = number / 1000.0 if magnitude >= 500.0 else number
    return round(tons, 3)


# Canonical field -> acceptable header spellings.  Matching is performed after
# punctuation/case/whitespace removal, so aliases can remain human-readable here.
COLUMN_ALIASES: Dict[str, Tuple[str, ...]] = {
    # Identity / journey fields.  Extra aliases below mirror the current production
    # "Vehicle Gate Entry" sheet as well as the original prompt schema.
    "loading_flag": ("Loading Flag", "Load Flag", "LoadingFlag"),
    "transport_type": ("TRANSPORT TY", "Transport Type", "Transport Ty", "TransportType"),
    "gate_entry_date": ("Gate Entry date", "Gate Entry Date", "GateEntryDate", "Entry Date", "Gate Entry Dt"),
    "gate_entry_time": ("Gate Entry Time", "GateEntryTime", "Entry Time", "Gate In Time"),
    "gate_entry_no": ("Gate Entry No", "Gate Entry Number", "GateEntryNo", "Gate Entry", "Gate Entry N", "Gate Entry #"),
    "vehicle_no": ("Vehicle No", "Vehicle Number", "VehicleNo", "Truck No", "Truck Number"),
    "vehicle_status": ("Vehicle Status", "VehicleStatus", "Veh Status", "Vehicle Stat", "Status Vehicle"),
    "sold_to_party": ("Sold to Party", "Sold To Party", "Party", "Customer", "Customer Name"),
    "ship_to_party_name": ("Ship to Party Name", "Ship To Party Name", "Ship-to Party Name", "Ship To Party"),
    "ship_to_city": ("Ship to City", "Ship To City", "City", "Customer City"),
    "plant": ("Plant", "Plant Code"),

    # Delivery / sales-order linkage.  The live sheet has drifted between these
    # labels, therefore matching must not depend on one exact spelling.
    "del_qty": (
        "Del. Qty", "Del Qty", "Delivery Qty", "Delivery Quantity", "Del.Qty",
        "Del Qty (MT)", "Delivery Qty (MT)", "Delivery Weight", "Delivery Wt",
        "Delivery Weight MT", "Delivery Net Weight", "Del Wt", "Del Weight",
        "Dlv Qty", "Dlv. Qty", "DLV Qty", "Dly Qty", "Dispatch Qty",
        "Despatch Qty", "Dispatch Quantity", "Despatch Quantity", "DO Qty",
        "DO Quantity", "OBD Qty", "OBD Quantity", "OBDQty",
        "Load Qty", "Loading Qty", "Qty (MT)", "Qty MT",
        "Quantity (MT)", "Quantity MT",
    ),
    "delivery_no": (
        "Delivery No", "Delivery Number", "Delivery", "DeliveryNo", "Delivery No.",
        "Outbound Delivery", "Outbound Delivery No", "Delivery Document",
        "Delivery Document No", "Delivery Doc No", "Delivery Doc. No.",
        "Dlv No", "Dlv. No.", "DLV No", "DO No", "DO Number",
        "Delivery Order", "Delivery Order No", "OBD No", "Outbound Delivery Document",
    ),
    "so_no": (
        "So Number", "SO Number", "SO No", "SO No.", "SO", "Sales Order",
        "Sales Order No", "Sales Order No.", "Sales Order Number", "S.O. No",
        "S/O No", "S O No", "Sale Order", "Sale Order No", "Sale Ord No",
        "Sales Doc", "Sales Doc No", "Sales Document", "Sales Document No",
        "SO Doc", "SO Document", "Order No", "Order Number",
    ),
    "so_item": (
        "SO Item", "SO_ITEM", "So Item", "SO Item No", "SO Item No.",
        "Sales Order Item", "Sales Order Item No", "Item No", "Item Number",
        "SO / Item", "SO/Item", "SO-Item", "SO Pos", "SO Position",
        "Sales Doc Item", "Sales Document Item", "Sales Order Pos", "POSNR",
    ),
    "material_number": (
        "Material Number", "Material No", "Material No.", "Material",
        "MaterialNumber", "Material Code", "Mat No", "Mat. No.", "MATNR",
        "Mat Code", "Material Code No",
    ),

    # Weighbridge / timestamps.  WB and Tare weights are operational context;
    # they must not be substituted for missing delivery quantity.
    "wb_weight": ("WB Wt", "WB Weight", "WBWt", "Weighbridge Wt", "Weighbridge Weight", "Net Wt", "Net Weight"),
    "tare_weight": ("Tare Weight", "Tare Wt", "Tare Weight Kg", "TareWeight"),
    "tare_date": ("Tare wt Date", "Tare Wt Date", "Tare Date", "Tare Weight Date"),
    "tare_time": ("Tare Wt Time", "Tare wt Time", "Tare Time", "Tare Weight Time"),
    "gross_date": ("Gross Wt Date", "Gross wt Date", "Gross Date", "Gross Weight Date"),
    "gross_time": ("Gross Wt Time", "Gross wt Time", "Gross Time", "Gross Weight Time"),
    "pgi_date": ("PGI Date", "Pgi Date"),
    "pgi_time": ("PGI Time", "Pgi Time"),
    "pgi_status": ("PGI Status", "Pgi Status"),
    "tc_time": ("TC Time", "T C Time", "TC_Time"),
    "invoice_time": ("Invoice Time", "Invoice_Time", "InvoiceTime"),
    "gate_out_date": ("Gate Out Date", "GateOut Date", "Gateout Date"),
    "gate_out_time": ("Gate Out Time", "GateOut Time", "Gateout Time"),
    "transporter_code": ("Transporter Code", "Transporter", "TransporterCode"),
    "driver_mobile": ("Driver Mobile", "Driver Mobile No", "Driver Mobil", "Driver Phone", "Mobile No"),
}


_ALIAS_TO_FIELD: Dict[str, str] = {}
for _field, _aliases in COLUMN_ALIASES.items():
    for _alias in _aliases:
        _ALIAS_TO_FIELD[_norm_header(_alias)] = _field

_REQUIRED_ID_FIELDS = {"gate_entry_no", "vehicle_no"}


def _guess_field_for_header(raw: Any) -> Optional[str]:
    """Recover common Gate-report header drift without depending on exact labels.

    The production Gate report is an operational extract and its column captions can
    change independently of this application (for example ``Dlv Qty``, ``Sales Doc``
    or ``POSNR``).  These rules intentionally remain field-specific so a weight,
    phone number or Gate Entry number cannot be silently mistaken for SO/quantity.
    """
    h = _norm_header(raw)
    if not h:
        return None

    # Delivery requirement.  Never infer this from WB/Tare/Gross weight.
    if h in {"qty", "quantity", "qtymt", "quantitymt"}:
        return "del_qty"
    if h.startswith((
        "deliveryqty", "deliveryquantity", "delqty", "dlvqty", "dlyqty",
        "dispatchqty", "despatchqty", "dispatchquantity", "despatchquantity",
        "doqty", "obdqty", "obdquantity", "loadqty", "loadingqty",
    )):
        return "del_qty"

    if h.startswith((
        "deliveryno", "deliverynumber", "deliverydocno", "deliverydocumentno",
        "outbounddeliveryno", "outbounddeliverydocument", "dlvno", "dono",
        "deliveryorderno", "obdno",
    )):
        return "delivery_no"

    # SO Item must be checked before SO No because captions such as
    # ``Sales Document Item`` contain the SO/document text as well.
    if h in {"item", "itemno", "itemnumber", "posnr", "sopos", "soposition"}:
        return "so_item"
    if (
        h.startswith(("soitem", "salesorderitem", "salesdocitem", "salesdocumentitem"))
        or (h.startswith("so") and any(token in h for token in ("item", "pos", "position")))
        or (h.startswith(("salesorder", "salesdoc", "salesdocument")) and any(token in h for token in ("item", "pos", "position")))
    ):
        return "so_item"

    if h in {"so", "sono", "sonumber", "salesorder", "salesdoc", "salesdocument", "orderno", "ordernumber"}:
        return "so_no"
    if (
        h.startswith(("salesorderno", "salesordernumber", "saleorderno", "saleordernumber",
                      "salesdocno", "salesdocumentno", "sonumber", "sodoc", "sodocument"))
        and not any(token in h for token in ("item", "pos", "position"))
    ):
        return "so_no"

    if h in {"matnr", "matno", "matnumber", "matcode", "materialcode"}:
        return "material_number"
    if h.startswith(("materialno", "materialnumber", "materialcode", "matnr")):
        return "material_number"

    if h.startswith(("wbwt", "wbweight", "weighbridgewt", "weighbridgeweight")):
        return "wb_weight"
    if h.startswith(("tareweight", "tarewt")) and not any(token in h for token in ("date", "time")):
        return "tare_weight"
    if h.startswith("vehiclestat"):
        return "vehicle_status"
    if h.startswith("vehicle") and "no" in h and "status" not in h:
        return "vehicle_no"
    if h.startswith("gateentry") and any(token in h for token in ("no", "number")):
        return "gate_entry_no"
    return None


def build_header_map(headers: Iterable[Any]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for idx, raw in enumerate(headers):
        canonical = _ALIAS_TO_FIELD.get(_norm_header(raw)) or _guess_field_for_header(raw)
        if canonical and canonical not in out:
            out[canonical] = idx
    return out


def _detect_header_row(rows: List[List[str]], max_scan: int = 8) -> Tuple[int, Dict[str, int], List[str]]:
    best_idx = 0
    best_map: Dict[str, int] = {}
    best_row: List[str] = rows[0] if rows else []
    best_score = -1
    for idx, row in enumerate(rows[:max_scan]):
        header_map = build_header_map(row)
        score = len(header_map) + (8 if _REQUIRED_ID_FIELDS & set(header_map) else 0)
        if score > best_score:
            best_idx, best_map, best_row, best_score = idx, header_map, row, score
        if {"vehicle_no", "gate_entry_no"}.issubset(header_map):
            return idx, header_map, row
    return best_idx, best_map, best_row


def normalize_gate_rows(rows: List[List[Any]], header_map: Dict[str, int], start_row_no: int = 2) -> Tuple[List[Dict[str, Any]], int]:
    normalised: List[Dict[str, Any]] = []
    skipped = 0

    def get_cell(row: List[Any], field: str) -> Any:
        idx = header_map.get(field)
        return row[idx] if idx is not None and idx < len(row) else None

    seen_fingerprints: set[Tuple[Any, ...]] = set()
    for offset, row in enumerate(rows):
        row_no = start_row_no + offset
        if row is None or not any(_clean_text(v) for v in row):
            skipped += 1
            continue

        item: Dict[str, Any] = {field: _clean_text(get_cell(row, field)) for field in COLUMN_ALIASES}
        item["del_qty_raw"] = item.get("del_qty") or ""
        item["del_qty"] = _parse_number(get_cell(row, "del_qty"))
        item["wb_weight_raw"] = item.get("wb_weight") or ""
        item["tare_weight_raw"] = item.get("tare_weight") or ""
        item["wb_weight"] = _parse_number(get_cell(row, "wb_weight"))
        item["tare_weight"] = _parse_number(get_cell(row, "tare_weight"))
        item["wb_weight_tons"] = _weight_to_tons(get_cell(row, "wb_weight"))
        item["tare_weight_tons"] = _weight_to_tons(get_cell(row, "tare_weight"))
        item["source_row_no"] = row_no

        # Ignore subtotal/banner rows lacking both physical-vehicle identifiers.
        if not item["vehicle_no"] and not item["gate_entry_no"]:
            skipped += 1
            continue

        fingerprint = (
            item["gate_entry_no"], item["vehicle_no"], item["delivery_no"], item["so_no"],
            item["so_item"], item["del_qty"], item["material_number"], item["vehicle_status"],
            item["wb_weight"], item["tare_weight"], item["tare_date"], item["tare_time"],
            item["gross_date"], item["gross_time"], item["pgi_date"], item["pgi_time"],
            item["gate_out_date"], item["gate_out_time"],
        )
        if fingerprint in seen_fingerprints:
            skipped += 1
            continue
        seen_fingerprints.add(fingerprint)
        normalised.append(item)

    return normalised, skipped


def _download_text(url: str, timeout: int) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 YardManagementVehicleSequencing/2.0",
        "Cache-Control": "no-cache",
        "Accept": "text/csv,text/plain,*/*",
    }
    if requests is not None:
        response = requests.get(url, headers=headers, timeout=timeout)
        response.raise_for_status()
        return response.content.decode(response.encoding or "utf-8-sig", errors="replace")

    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as response:  # nosec - published CSV endpoint
        return response.read().decode("utf-8-sig", errors="replace")


@dataclass
class SourceFetchResult:
    rows: List[Dict[str, Any]]
    rows_received: int
    rows_valid: int
    rows_skipped: int
    header_row_index: int
    detected_headers: List[str]
    matched_fields: List[str]
    field_header_map: Dict[str, str]
    unmapped_headers: List[str]


class GoogleSheetsVehicleSource:
    """Source abstraction for the authoritative live Gate Entry published CSV."""

    def __init__(self, url: str = GATE_ENTRY_CSV_URL, timeout: int = GATE_FETCH_TIMEOUT_SECONDS):
        self.url = url
        self.timeout = timeout

    def fetch(self) -> SourceFetchResult:
        text_data = _download_text(self.url, self.timeout)
        raw_rows = list(csv.reader(io.StringIO(text_data)))
        if not raw_rows:
            raise ValueError("Gate Entry CSV returned no rows")

        header_idx, header_map, header_row = _detect_header_row(raw_rows)
        if "vehicle_no" not in header_map and "gate_entry_no" not in header_map:
            raise ValueError(
                "Gate Entry CSV header was not recognised. Detected headers: "
                + ", ".join(_clean_text(x) for x in header_row[:40])
            )

        data_rows = raw_rows[header_idx + 1 :]
        rows, skipped = normalize_gate_rows(data_rows, header_map, start_row_no=header_idx + 2)
        return SourceFetchResult(
            rows=rows,
            rows_received=len(data_rows),
            rows_valid=len(rows),
            rows_skipped=skipped,
            header_row_index=header_idx,
            detected_headers=[_clean_text(x) for x in header_row],
            matched_fields=sorted(header_map),
            field_header_map={
                field: _clean_text(header_row[idx])
                for field, idx in sorted(header_map.items())
                if 0 <= idx < len(header_row)
            },
            unmapped_headers=[
                _clean_text(value) for idx, value in enumerate(header_row)
                if _clean_text(value) and idx not in set(header_map.values())
            ],
        )

    # Compatibility with the older source abstraction.
    def fetch_sheets(self) -> Dict[str, Any]:
        result = self.fetch()
        today = _utcnow().date().isoformat()
        return {
            "sheets": [{"sheet_name": "Live_Gate_Entry", "sheet_date": today, "rows": result.rows, "skipped": result.rows_skipped}],
            "sheets_parsed": 1,
            "sheets_skipped": 0,
            "rows_parsed": result.rows_valid,
            "rows_skipped": result.rows_skipped,
            "debug": {
                "header_row_index": result.header_row_index,
                "detected_headers": result.detected_headers,
                "matched_fields": result.matched_fields,
                "field_header_map": result.field_header_map,
                "unmapped_headers": result.unmapped_headers,
            },
        }


class ExcelVehicleSource:
    """Read an Excel file with the same gate-entry columns (legacy diagnostic use only).

    Excel is never allowed to override the published Google Sheet as current truth;
    this class remains solely so older tooling importing it does not break.
    """

    def __init__(self, file_path: str):
        self.file_path = file_path

    def fetch_sheets(self) -> Dict[str, Any]:
        if openpyxl is None:
            raise RuntimeError("openpyxl is not installed")
        workbook = openpyxl.load_workbook(self.file_path, read_only=True, data_only=True)
        try:
            all_rows: List[Dict[str, Any]] = []
            skipped = 0
            for sheet_name in workbook.sheetnames:
                ws = workbook[sheet_name]
                values = [list(r) for r in ws.iter_rows(values_only=True)]
                if not values:
                    continue
                header_idx, header_map, _ = _detect_header_row(values)  # type: ignore[arg-type]
                if "vehicle_no" not in header_map and "gate_entry_no" not in header_map:
                    continue
                parsed, skipped_here = normalize_gate_rows(values[header_idx + 1 :], header_map, header_idx + 2)
                all_rows.extend(parsed)
                skipped += skipped_here
            return {
                "sheets": [{"sheet_name": "Legacy_Excel", "sheet_date": _utcnow().date().isoformat(), "rows": all_rows, "skipped": skipped}],
                "sheets_parsed": 1 if all_rows else 0,
                "sheets_skipped": 0,
                "rows_parsed": len(all_rows),
                "rows_skipped": skipped,
            }
        finally:
            workbook.close()


_cache_lock = threading.Lock()
_cache: Dict[str, Any] = {
    "rows": [],
    "has_valid_snapshot": False,
    "last_attempt_at": None,
    "last_success_at": None,
    "last_error": None,
    "last_debug": {},
    "last_good_monotonic": 0.0,
}


def fetch_gate_snapshot(force: bool = False) -> Dict[str, Any]:
    """Return a normalised live gate snapshot with health/freshness metadata.

    The cache-hit decision is made while holding ``_cache_lock`` but the cached
    snapshot is copied only after the lock is released. ``_snapshot_from_cache``
    acquires the same lock, so calling it from inside the lock deadlocks the API.
    """
    now_mono = time.monotonic()
    with _cache_lock:
        age = now_mono - float(_cache.get("last_good_monotonic") or 0.0)
        use_cached_snapshot = bool(
            not force
            and _cache.get("has_valid_snapshot")
            and age < GATE_CACHE_TTL_SECONDS
        )

    if use_cached_snapshot:
        return _snapshot_from_cache(fetch_attempted=False, fetch_ok=True)

    attempt_at = _iso_utc()
    try:
        result = GoogleSheetsVehicleSource().fetch()
        success_at = _iso_utc()
        with _cache_lock:
            _cache.update(
                rows=result.rows,
                has_valid_snapshot=True,
                last_attempt_at=attempt_at,
                last_success_at=success_at,
                last_error=None,
                last_good_monotonic=time.monotonic(),
                last_debug={
                    "gate_rows_received": result.rows_received,
                    "gate_rows_valid": result.rows_valid,
                    "gate_rows_skipped": result.rows_skipped,
                    "header_row_index": result.header_row_index,
                    "detected_headers": result.detected_headers,
                    "matched_fields": result.matched_fields,
                    "field_header_map": result.field_header_map,
                    "unmapped_headers": result.unmapped_headers,
                },
            )
        return _snapshot_from_cache(fetch_attempted=True, fetch_ok=True)
    except Exception as exc:
        with _cache_lock:
            _cache["last_attempt_at"] = attempt_at
            _cache["last_error"] = str(exc)
            has_cache = bool(_cache.get("has_valid_snapshot"))
        return _snapshot_from_cache(fetch_attempted=True, fetch_ok=False, no_cache=not has_cache)


def _snapshot_from_cache(fetch_attempted: bool, fetch_ok: bool, no_cache: bool = False) -> Dict[str, Any]:
    with _cache_lock:
        rows = [dict(r) for r in (_cache.get("rows") or [])]
        last_success_at = _cache.get("last_success_at")
        last_attempt_at = _cache.get("last_attempt_at")
        last_error = _cache.get("last_error")
        debug = dict(_cache.get("last_debug") or {})
        has_valid_snapshot = bool(_cache.get("has_valid_snapshot"))
        age_seconds = max(0.0, time.monotonic() - float(_cache.get("last_good_monotonic") or 0.0)) if last_success_at else None

    if no_cache:
        state = "ERROR"
    elif not fetch_ok:
        state = "USING_LAST_VALID_SNAPSHOT"
    elif age_seconds is not None and age_seconds > GATE_STALE_AFTER_SECONDS:
        state = "STALE_DATA"
    else:
        state = "LIVE"

    return {
        "rows": rows,
        "ok": has_valid_snapshot and not no_cache,
        "fetch_ok": fetch_ok,
        "fetch_attempted": fetch_attempted,
        "using_cached_snapshot": has_valid_snapshot and not fetch_ok,
        "state": state,
        "last_attempt_at": last_attempt_at,
        "last_success_at": last_success_at,
        "cache_age_seconds": round(age_seconds, 1) if age_seconds is not None else None,
        "error": last_error,
        "rows_parsed": len(rows),
        "debug": debug,
        "source_url": GATE_ENTRY_CSV_URL,
        "source_name": "Live Vehicle Gate Entry",
    }


def get_active_source_label() -> str:
    return "Live Vehicle Gate Entry Google Sheet"


def fetch_live_google_sheet_rows(force: bool = False) -> Dict[str, Any]:
    """Backward-compatible wrapper used by older callers."""
    snap = fetch_gate_snapshot(force=force)
    return {
        "rows": snap["rows"],
        "sheet_date": _utcnow().date().isoformat(),
        "fetched_at_utc": snap.get("last_success_at") or snap.get("last_attempt_at"),
        "ok": snap["ok"],
        "error": snap.get("error"),
        "rows_parsed": len(snap["rows"]),
        "rows_skipped": (snap.get("debug") or {}).get("gate_rows_skipped", 0),
        "debug": snap.get("debug"),
        "source_health": {k: snap.get(k) for k in ("state", "last_attempt_at", "last_success_at", "cache_age_seconds", "error")},
    }


class VehicleDataRepository:
    """Compatibility facade; live truth always comes directly from Source A."""

    def __init__(self, *args: Any, **kwargs: Any):
        del args, kwargs

    def get_status(self) -> Dict[str, Any]:
        snap = fetch_gate_snapshot()
        return {
            "source_mode": "google_sheets",
            "source_label": get_active_source_label(),
            "has_data": bool(snap["rows"]),
            "source_file_name": "Published Gate Entry CSV",
            "imported_at_utc": snap.get("last_success_at"),
            "sheets_parsed": 1 if snap["rows"] else 0,
            "rows_parsed": len(snap["rows"]),
            "status": snap.get("state"),
            "error": snap.get("error"),
            "source_health": snap,
        }

    def import_google_sheet(self) -> Dict[str, Any]:
        snap = fetch_gate_snapshot(force=True)
        if not snap["ok"]:
            raise RuntimeError(snap.get("error") or "Gate Entry refresh failed")
        return {"source_file_name": "Published Gate Entry CSV", "rows_parsed": len(snap["rows"]), "sheets_parsed": 1, "imported_at_utc": snap.get("last_success_at")}

    def reimport_last(self) -> Dict[str, Any]:
        return self.import_google_sheet()

    def list_sheet_dates(self) -> List[str]:
        return []

    def get_rows_for_date(self, sheet_date: str) -> List[Dict[str, Any]]:
        del sheet_date
        return fetch_gate_snapshot().get("rows") or []


def get_live_vehicle_snapshot(repo: Optional[VehicleDataRepository] = None, sheet_date: Optional[str] = None, sla_minutes: int = 120) -> Dict[str, Any]:
    """Legacy-shaped lightweight snapshot; new sequencing logic lives in vehicle_sequencing.py."""
    del repo, sheet_date, sla_minutes
    snap = fetch_gate_snapshot()
    return {
        "sheet_date": _utcnow().date().isoformat(),
        "vehicles": snap.get("rows") or [],
        "kpis": {"in_plant": len(snap.get("rows") or [])},
        "exceptions": [],
        "sla_board": [],
        "detained_board": [],
        "live_fetch_ok": snap.get("ok", False),
        "source_health": snap,
        "error": snap.get("error"),
    }
